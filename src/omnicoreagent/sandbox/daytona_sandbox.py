"""Daytona sandbox backend (hosted, Daytona SDK v2).

Each session is one ephemeral Daytona sandbox: the manifest's image,
environment, CPU, and memory, with all network blocked unless the manifest
allows it. Commands run through the v2 ``sandbox.exec`` API (returning
separate ``stdout`` and ``stderr`` with exact exit codes); files move through
``sandbox.fs`` and must stay inside the working directory.

Requires the optional extra ``pip install "omnicoreagent[daytona]"`` and
``DAYTONA_API_KEY``.
"""

from __future__ import annotations

import posixpath
import shlex
from typing import Any
from uuid import uuid4

from omnicoreagent.sandbox.base import SandboxRuntime
from omnicoreagent.sandbox.contract import ENFORCES
from omnicoreagent.sandbox.errors import SandboxUnsupportedError
from omnicoreagent.sandbox.network_check import (
    CHECK_TIMEOUT_SECONDS,
    NETWORK_CHECK_COMMAND,
    isolation_verdict,
    refuse_open_sandbox,
)
from omnicoreagent.sandbox.models import (
    NetworkPolicy,
    SandboxExecRequest,
    SandboxExecResult,
    SandboxManifest,
    SandboxNetworkDefault,
    SandboxSession,
    SandboxSnapshot,
)

DEFAULT_IMAGE = "python:3.12-slim"
DEFAULT_MAX_OUTPUT_BYTES = 1_000_000


class DaytonaSandboxRuntime(SandboxRuntime):
    enforces = ENFORCES["daytona"]  # sandbox/contract.py

    provider = "daytona"
    supports_required_sandbox = True
    supports_execution = True

    def __init__(self, *, options: dict[str, Any] | None = None, telemetry_recorder=None):
        options = dict(options or {})
        self.image = options.pop("image", DEFAULT_IMAGE)
        self.api_key = options.pop("api_key", None)
        self.target = options.pop("target", None)
        self.organization_id = options.pop("organization_id", None)
        self.project_id = options.pop("project_id", None)
        self.region = options.pop("region", None)
        self.max_output_bytes = int(options.pop("max_output_bytes", DEFAULT_MAX_OUTPUT_BYTES))
        self.verify_network_isolation = bool(options.pop("verify_network_isolation", True))
        if options:
            raise ValueError(f"Unknown daytona sandbox option(s): {', '.join(sorted(options))}")
        self.telemetry_recorder = telemetry_recorder
        self._client: Any = None
        self._sessions: dict[str, SandboxSession] = {}
        self._sandboxes: dict[str, Any] = {}

    async def create(self, manifest: SandboxManifest) -> SandboxSession:
        daytona, v2 = _daytona()
        manifest.provider = self.provider
        session_id = manifest.sandbox_id or f"sandbox_{uuid4().hex}"
        client = await self._daytona_client(daytona)
        kwargs: dict[str, Any] = {
            "env": dict(manifest.environment.plain),
            # Ephemeral: the sandbox is deleted when the session ends.
            "persistent": False,
            "network_policy": _network_policy(manifest.network_policy),
        }
        if self.region:
            kwargs["region"] = self.region
        resources = _resources(v2, manifest)
        if resources is not None:
            kwargs["resources"] = resources
        sandbox = await client.v2.create(manifest.image or self.image, **kwargs)
        await sandbox.fs.mkdir(manifest.working_dir, mode="0755")
        isolation = await self._check_isolation(client, sandbox, manifest)
        session = SandboxSession(
            session_id=session_id,
            provider=self.provider,
            manifest=manifest,
            metadata={
                "sandbox_id": getattr(sandbox, "id", None),
                "network_isolation": isolation,
            },
        )
        self._sessions[session_id] = session
        self._sandboxes[session_id] = sandbox
        return session

    async def terminate(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)
        sandbox = self._sandboxes.pop(session_id, None)
        if sandbox is not None and self._client is not None:
            await self._client.v2.delete(sandbox)
        await self._close_client_if_idle()

    async def execute(self, session_id: str, request: SandboxExecRequest) -> SandboxExecResult:
        sandbox = self._sandbox(session_id)
        session = self._sessions[session_id]
        command = shlex.join(request.command)
        if request.stdin:
            path = posixpath.join(session.manifest.working_dir, f".stdin_{uuid4().hex}")
            await self.write_file(session_id, path, request.stdin.encode())
            command = f"{command} < {shlex.quote(path)}"
        timed_out = False
        try:
            response = await sandbox.exec(
                command,
                cwd=request.cwd or session.manifest.working_dir,
                env={str(key): str(value) for key, value in (request.environment or {}).items()},
                execution_timeout=(
                    float(request.timeout_seconds) if request.timeout_seconds else None
                ),
            )
            exit_code = response.exit_code if response.exit_code is not None else 1
            raw_stdout = response.stdout or ""
            raw_stderr = response.stderr or ""
        except Exception as exc:
            if "timeout" not in type(exc).__name__.lower():
                raise
            timed_out, exit_code, raw_stdout, raw_stderr = True, 124, "", str(exc)
        stdout, stdout_truncated = self._bounded(raw_stdout)
        stderr, stderr_truncated = self._bounded(raw_stderr)
        return SandboxExecResult(
            exit_code=exit_code,
            stdout=stdout,
            stderr=stderr,
            timed_out=timed_out,
            metadata={
                "stdout_truncated": stdout_truncated,
                "stderr_truncated": stderr_truncated,
            },
        )

    async def write_file(self, session_id: str, path: str, content: bytes) -> None:
        sandbox = self._sandbox(session_id)
        resolved = self._inside_workdir(session_id, path)
        directory = posixpath.dirname(resolved)
        if directory:
            await sandbox.fs.mkdir(directory, mode="0755")
        await sandbox.fs.write_bytes(resolved, content)

    async def read_file(self, session_id: str, path: str) -> bytes:
        sandbox = self._sandbox(session_id)
        data = await sandbox.fs.read_bytes(self._inside_workdir(session_id, path))
        return data if isinstance(data, bytes) else bytes(data or b"")

    async def set_network_policy(self, session_id: str, policy: NetworkPolicy) -> None:
        raise SandboxUnsupportedError(
            "Daytona fixes a sandbox's network when it is created; set the network "
            "policy in the manifest before the session starts"
        )

    async def snapshot(self, session_id: str) -> SandboxSnapshot | None:
        sandbox = self._sandbox(session_id)
        create = getattr(sandbox, "create_snapshot", None)
        if create is None:
            return None
        snapshot = await create(f"snapshot-{uuid4().hex[:12]}")
        return SandboxSnapshot(
            snapshot_id=getattr(snapshot, "id", str(snapshot)),
            session_id=session_id,
            metadata={"provider": self.provider},
        )

    async def _daytona_client(self, daytona: Any):
        if self._client is None:
            settings = {
                key: value
                for key, value in (
                    ("api_key", self.api_key),
                    ("target", self.target),
                    ("organization_id", self.organization_id),
                    ("project_id", self.project_id),
                )
                if value
            }
            self._client = daytona.AsyncDaytona(
                daytona.DaytonaConfig(**settings) if settings else None
            )
        return self._client

    async def _check_isolation(
        self, client: Any, sandbox: Any, manifest: SandboxManifest
    ) -> str:
        """Refuse a sandbox that was asked to have no network and still has one."""
        if not _restricts_traffic(manifest.network_policy):
            return "not required"
        if not self.verify_network_isolation:
            return "unchecked"
        response = await sandbox.exec(
            NETWORK_CHECK_COMMAND, execution_timeout=float(CHECK_TIMEOUT_SECONDS)
        )
        verdict = isolation_verdict(
            response.exit_code if response.exit_code is not None else 1
        )
        if verdict != "isolated":
            await client.v2.delete(sandbox)
            await self._close_client_if_idle()
        refuse_open_sandbox(self.provider, verdict)
        return "checked"

    async def _close_client_if_idle(self) -> None:
        """The client holds an HTTP session; with no sandbox left to talk to, it
        is closed rather than left open for the life of the process."""
        if self._sandboxes or self._client is None:
            return
        close = getattr(self._client, "close", None)
        if close is not None:
            await close()
        self._client = None

    def _sandbox(self, session_id: str):
        sandbox = self._sandboxes.get(session_id)
        if sandbox is None:
            raise SandboxUnsupportedError(f"Sandbox session {session_id} is not open")
        return sandbox

    def _inside_workdir(self, session_id: str, path: str) -> str:
        workdir = self._sessions[session_id].manifest.working_dir
        resolved = posixpath.normpath(posixpath.join(workdir, path))
        if resolved != workdir and not resolved.startswith(workdir.rstrip("/") + "/"):
            raise PermissionError(f"Path {path} is outside the sandbox working directory")
        return resolved

    def _bounded(self, data: Any) -> tuple[str, bool]:
        text = data if isinstance(data, str) else (data or b"").decode(errors="replace")
        encoded = text.encode("utf-8", errors="replace")
        if len(encoded) <= self.max_output_bytes:
            return text, False
        return encoded[: self.max_output_bytes].decode(errors="ignore"), True


def _daytona():
    from omnicoreagent._optional import load_optional

    def _load():
        import daytona
        import daytona.v2 as v2

        return daytona, v2

    return load_optional("the Daytona sandbox", "daytona", _load)


def _restricts_traffic(policy: NetworkPolicy) -> bool:
    """Whether the manifest asks for anything less than the open internet."""
    default = getattr(policy.default, "value", policy.default)
    return bool(policy.allowed_hosts) or default != SandboxNetworkDefault.ALLOW.value


def _network_policy(policy: NetworkPolicy) -> dict[str, Any]:
    """Network off or on. Daytona's contract here enforces block-all vs allow."""
    default = getattr(policy.default, "value", policy.default)
    if policy.allowed_hosts:
        raise SandboxUnsupportedError(
            "The daytona sandbox does not enforce a network host allowlist "
            "(allowed_hosts): use network default 'deny' or 'allow', or a "
            "provider that enforces one (modal, http)"
        )
    if default == SandboxNetworkDefault.ALLOW.value:
        return {"block_all": False}
    return {"block_all": True}


def _resources(v2: Any, manifest: SandboxManifest) -> Any:
    resources = manifest.resources
    settings: dict[str, Any] = {}
    if resources.cpu:
        settings["cpu"] = float(resources.cpu)
    if resources.memory:
        settings["memory"] = float(_gigabytes(resources.memory))
    return v2.Resources(**settings) if settings else None


def _gigabytes(size: str) -> int:
    text = str(size).strip().lower().rstrip("b")
    units = {"k": 1 / (1024 * 1024), "m": 1 / 1024, "g": 1}
    if text and text[-1] in units:
        return max(1, int(float(text[:-1]) * units[text[-1]]))
    return max(1, int(int(text) / (1024**3)))
