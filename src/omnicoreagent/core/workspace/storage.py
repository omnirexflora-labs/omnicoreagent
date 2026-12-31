import hashlib
import logging
import shutil
import tempfile
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Protocol
from uuid import uuid4

from filelock import FileLock

from omnicoreagent._optional import load_optional
from omnicoreagent.core.workspace.config import (
    WorkspaceConfig,
    resolve_workspace_config,
)
from omnicoreagent.core.workspace.paths import normalize_workspace_path

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkspaceFile:
    path: str
    name: str
    modified_at: datetime
    is_dir: bool = False


class WorkspaceStorage(Protocol):
    def ensure_root(self) -> None: ...

    def read_text(self, path: str | Path, *, strip_prefixes: Iterable[str] = ()) -> str:
        ...

    def exists(self, path: str | Path, *, strip_prefixes: Iterable[str] = ()) -> bool:
        ...

    def location(self, path: str | Path, *, strip_prefixes: Iterable[str] = ()) -> str:
        ...

    def list_files(
        self,
        path: str | Path | None = None,
        *,
        strip_prefixes: Iterable[str] = (),
    ) -> list[WorkspaceFile]: ...

    def write_text(
        self,
        path: str | Path,
        content: str,
        *,
        strip_prefixes: Iterable[str] = (),
        atomic: bool = True,
    ) -> Any: ...

    def append_text(
        self,
        path: str | Path,
        content: str,
        *,
        strip_prefixes: Iterable[str] = (),
    ) -> Any: ...

    def delete(self, path: str | Path, *, strip_prefixes: Iterable[str] = ()) -> str:
        ...

    def rename(
        self,
        old_path: str | Path,
        new_path: str | Path,
        *,
        strip_prefixes: Iterable[str] = (),
    ) -> Any: ...

    def clear(self) -> None: ...


class LocalWorkspaceStorage:
    """Safe local storage rooted inside one workspace namespace."""

    LOCK_STRIPES = 256

    def __init__(self, root: str | Path):
        from omnicoreagent.core.workspace.paths import register_workspace_root

        register_workspace_root(root)
        self.root = Path(root).resolve()
        self._locks: Path | None = None
        self.ensure_root()

    def ensure_root(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)

    def resolve(
        self,
        path: str | Path | None = None,
        *,
        strip_prefixes: Iterable[str] = (),
    ) -> Path:
        self.ensure_root()
        if path is None or str(path).strip() == "":
            return self.root

        relative_path = normalize_workspace_path(path, strip_prefixes=strip_prefixes)
        lexical = self.root / relative_path
        candidate = lexical.resolve()
        try:
            candidate.relative_to(self.root)
        except ValueError:
            raise ValueError(
                f"Invalid path '{path}' resolved outside workspace namespace.\n"
                f"Path traversal detected.\nAll paths must stay inside: {self.root}"
            )
        if candidate != lexical:
            # A link inside the root: the policy decides on the path as named,
            # so `pub -> secret` let a read of pub/key past a rule on
            # secret/* (the rc7 security review). The sandbox bridge skips
            # links for the same reason.
            raise ValueError(
                f"Invalid path '{path}': it goes through a link. "
                "Use the path the file is stored at."
            )
        return candidate

    def _lock_directory(self) -> Path:
        """Where locks live: outside the namespace, and writable.

        Beside the root, so a lock is never listed as workspace content. When
        that cannot be created — a root at the top of a filesystem, a
        read-only mount, a directory owned by someone else — it goes under the
        system temp directory instead, at a path derived from the root, so
        every process using that root still locks against the same place.
        """
        if self._locks is not None:
            return self._locks
        beside = self.root.parent / f".{self.root.name}.locks"
        try:
            beside.mkdir(parents=True, exist_ok=True)
            self._locks = beside
            return beside
        except OSError as exc:
            key = hashlib.sha256(str(self.root).encode("utf-8")).hexdigest()[:32]
            fallback = Path(tempfile.gettempdir()) / "omnicoreagent-locks" / key
            fallback.mkdir(parents=True, exist_ok=True)
            logger.info(
                "Workspace storage cannot keep its locks beside %s (%s); "
                "using %s instead",
                self.root,
                exc,
                fallback,
            )
            self._locks = fallback
            return fallback

    def _lock(self, resolved: Path) -> FileLock:
        """A lock for one path, kept outside the namespace so it is never listed.

        A path maps to one of ``LOCK_STRIPES`` lock files, not to a lock file of
        its own. A file per path left a lock behind for every body ever written
        and nothing removed it: in the support desk's soak (2026-10-08) the trace
        archive made two files per trace, and the kernel's cache of their inodes
        and names was what still grew, about 2 MiB a minute, once the Python heap
        had stopped. Two paths that share a stripe wait for each other, which
        costs a moment on a write that takes a few milliseconds.
        """
        key = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()
        stripe = int(key[:8], 16) % self.LOCK_STRIPES
        return FileLock(self._lock_directory() / f"stripe-{stripe:03d}.lock")

    @contextmanager
    def _hold(self, *paths: Path):
        """The locks of several paths, taken in one fixed order.

        Two paths on one stripe would otherwise be asked for twice, and a lock
        asked for twice by the same thread waits for itself. A fixed order also
        keeps two renames in opposite directions from waiting on each other.
        """
        locks = {str(lock.lock_file): lock for lock in map(self._lock, paths)}
        with ExitStack() as held:
            for name in sorted(locks):
                held.enter_context(locks[name])
            yield

    @staticmethod
    def _replace(resolved: Path, content: str) -> None:
        """Write through a uniquely named temp file, then rename over the target."""
        tmp_path = resolved.with_name(f".{resolved.name}.{uuid4().hex}.tmp")
        try:
            tmp_path.write_text(content, encoding="utf-8")
            tmp_path.replace(resolved)
        except BaseException:
            # Only a write that failed has a temp file to remove. Looking for
            # the name after a rename that worked made the kernel remember a
            # name that does not exist, and every temp name is new: one such
            # entry for each body written, kept until memory is short.
            tmp_path.unlink(missing_ok=True)
            raise

    def describe_root(self) -> str:
        contents = self.list_files()
        if not contents:
            return "(empty)"
        return "\n".join(
            f"{item.name}/" if item.is_dir else item.name for item in contents
        )

    def read_text(self, path: str | Path, *, strip_prefixes: Iterable[str] = ()) -> str:
        resolved = self.resolve(path, strip_prefixes=strip_prefixes)
        with self._lock(resolved):
            return resolved.read_text(encoding="utf-8")

    def exists(self, path: str | Path, *, strip_prefixes: Iterable[str] = ()) -> bool:
        return self.resolve(path, strip_prefixes=strip_prefixes).exists()

    def location(self, path: str | Path, *, strip_prefixes: Iterable[str] = ()) -> str:
        return str(self.resolve(path, strip_prefixes=strip_prefixes))

    def list_files(
        self,
        path: str | Path | None = None,
        *,
        strip_prefixes: Iterable[str] = (),
    ) -> list[WorkspaceFile]:
        target = self.resolve(path, strip_prefixes=strip_prefixes)
        if not target.exists() or not target.is_dir():
            return []

        files = []
        for child in target.iterdir():
            if child.is_symlink():
                # Not the workspace's: a path through it is refused, and one
                # link made every listing fail (the rc7 gate, B7-4).
                continue
            try:
                modified = child.stat().st_mtime
            except FileNotFoundError:
                continue  # removed, or renamed after a write, since it was listed
            files.append(
                WorkspaceFile(
                    path=str(child.relative_to(self.root)),
                    name=child.name,
                    # UTC, as every other store's: naive local time was read
                    # as UTC by payload retention, hours off on a non-UTC host.
                    modified_at=datetime.fromtimestamp(modified, tz=timezone.utc),
                    is_dir=child.is_dir(),
                )
            )
        return files

    def write_text(
        self,
        path: str | Path,
        content: str,
        *,
        strip_prefixes: Iterable[str] = (),
        atomic: bool = True,
    ) -> Path:
        resolved = self.resolve(path, strip_prefixes=strip_prefixes)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        if not atomic:
            resolved.write_text(content, encoding="utf-8")
            return resolved

        with self._lock(resolved):
            self._replace(resolved, content)
        return resolved

    def append_text(
        self,
        path: str | Path,
        content: str,
        *,
        strip_prefixes: Iterable[str] = (),
    ) -> Path:
        resolved = self.resolve(path, strip_prefixes=strip_prefixes)
        resolved.parent.mkdir(parents=True, exist_ok=True)
        with self._lock(resolved):
            if resolved.exists():
                existing = resolved.read_text(encoding="utf-8")
                content = existing.rstrip("\n") + "\n" + content
            self._replace(resolved, content)
        return resolved

    def delete(self, path: str | Path, *, strip_prefixes: Iterable[str] = ()) -> str:
        resolved = self.resolve(path, strip_prefixes=strip_prefixes)
        with self._lock(resolved):
            if resolved.is_file():
                resolved.unlink()
                return f"File deleted: {resolved}"
            if resolved.is_dir():
                shutil.rmtree(resolved)
                return f"Directory deleted: {resolved}"
            return f"Path not found: {path}"

    def rename(
        self,
        old_path: str | Path,
        new_path: str | Path,
        *,
        strip_prefixes: Iterable[str] = (),
    ) -> tuple[Path, Path]:
        old_resolved = self.resolve(old_path, strip_prefixes=strip_prefixes)
        new_resolved = self.resolve(new_path, strip_prefixes=strip_prefixes)
        if not old_resolved.exists():
            raise FileNotFoundError(str(old_path))

        if old_resolved == new_resolved:
            return old_resolved, new_resolved
        new_resolved.parent.mkdir(parents=True, exist_ok=True)
        with self._hold(old_resolved, new_resolved):
            old_resolved.rename(new_resolved)
        return old_resolved, new_resolved

    def clear(self) -> None:
        self.ensure_root()
        with self._lock(self.root):
            for item in list(self.root.iterdir()):
                if item.is_symlink():
                    item.unlink()  # the link, never what it points to
                elif item.is_file():
                    item.unlink()
                elif item.is_dir():
                    shutil.rmtree(item)


class S3WorkspaceStorage:
    """S3-compatible workspace storage rooted at a key prefix."""

    def __init__(
        self,
        *,
        bucket_name: str,
        prefix: str = "workspace/",
        region: str | None = None,
        aws_access_key_id: str | None = None,
        aws_secret_access_key: str | None = None,
        endpoint_url: str | None = None,
        enable_encryption: bool = True,
        client: Any = None,
    ):
        self.bucket = bucket_name
        self.prefix = prefix.strip("/")
        self.prefix = f"{self.prefix}/" if self.prefix else ""
        self.enable_encryption = enable_encryption

        if client is not None:
            self.s3 = client
            return

        boto3 = load_optional("S3 workspace storage", "s3", lambda: __import__("boto3"))
        Config = load_optional(
            "S3 workspace storage",
            "s3",
            lambda: __import__("botocore.config", fromlist=["Config"]).Config,
        )
        client_params = {
            "service_name": "s3",
            "config": Config(region_name=region),
        }
        if endpoint_url:
            client_params["endpoint_url"] = endpoint_url
        if aws_access_key_id and aws_secret_access_key:
            client_params["aws_access_key_id"] = aws_access_key_id
            client_params["aws_secret_access_key"] = aws_secret_access_key
        self.s3 = boto3.client(**client_params)

    def ensure_root(self) -> None:
        return None

    def _normalize_key(
        self,
        path: str | Path | None = None,
        *,
        strip_prefixes: Iterable[str] = (),
    ) -> str:
        if path is None or str(path).strip() == "":
            return self.prefix

        relative_path = normalize_workspace_path(path, strip_prefixes=strip_prefixes)
        return f"{self.prefix}{relative_path}" if relative_path else self.prefix

    def _put_params(self) -> dict[str, Any]:
        if not self.enable_encryption:
            return {}
        return {"ServerSideEncryption": "AES256"}

    def read_text(self, path: str | Path, *, strip_prefixes: Iterable[str] = ()) -> str:
        key = self._normalize_key(path, strip_prefixes=strip_prefixes)
        response = self.s3.get_object(Bucket=self.bucket, Key=key)
        return response["Body"].read().decode("utf-8")

    def exists(self, path: str | Path, *, strip_prefixes: Iterable[str] = ()) -> bool:
        key = self._normalize_key(path, strip_prefixes=strip_prefixes)
        try:
            self.s3.head_object(Bucket=self.bucket, Key=key)
            return True
        except Exception:
            return False

    def location(self, path: str | Path, *, strip_prefixes: Iterable[str] = ()) -> str:
        key = self._normalize_key(path, strip_prefixes=strip_prefixes)
        return f"s3://{self.bucket}/{key}"

    def list_files(
        self,
        path: str | Path | None = None,
        *,
        strip_prefixes: Iterable[str] = (),
    ) -> list[WorkspaceFile]:
        prefix = self._normalize_key(path, strip_prefixes=strip_prefixes)
        if prefix and not prefix.endswith("/"):
            prefix += "/"
        files = []
        for response in self._list_objects(prefix=prefix, delimiter="/"):
            for item in response.get("CommonPrefixes", []):
                key = item["Prefix"]
                name = key[len(prefix) :].rstrip("/")
                if not name:
                    continue
                files.append(
                    WorkspaceFile(
                        path=key[len(self.prefix) :].rstrip("/"),
                        name=name,
                        modified_at=datetime.fromtimestamp(0, tz=timezone.utc),
                        is_dir=True,
                    )
                )
            for item in response.get("Contents", []):
                key = item["Key"]
                if key == prefix or key.endswith("/"):
                    continue
                name = key[len(prefix) :]
                if "/" in name:
                    continue
                files.append(
                    WorkspaceFile(
                        path=key[len(self.prefix) :],
                        name=name,
                        modified_at=item["LastModified"],
                    )
                )
        return files

    def _list_objects(self, *, prefix: str, delimiter: str | None = None):
        params = {
            "Bucket": self.bucket,
            "Prefix": prefix,
        }
        if delimiter is not None:
            params["Delimiter"] = delimiter

        while True:
            response = self.s3.list_objects_v2(**params)
            yield response
            if not response.get("IsTruncated"):
                break
            token = response.get("NextContinuationToken")
            if not token:
                break
            params["ContinuationToken"] = token

    def write_text(
        self,
        path: str | Path,
        content: str,
        *,
        strip_prefixes: Iterable[str] = (),
        atomic: bool = True,
    ) -> str:
        key = self._normalize_key(path, strip_prefixes=strip_prefixes)
        self.s3.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=content.encode("utf-8"),
            **self._put_params(),
        )
        return key

    def append_text(
        self,
        path: str | Path,
        content: str,
        *,
        strip_prefixes: Iterable[str] = (),
    ) -> str:
        if self.exists(path, strip_prefixes=strip_prefixes):
            content = (
                self.read_text(path, strip_prefixes=strip_prefixes).rstrip("\n")
                + "\n"
                + content
            )
        return self.write_text(path, content, strip_prefixes=strip_prefixes)

    def delete(self, path: str | Path, *, strip_prefixes: Iterable[str] = ()) -> str:
        key = self._normalize_key(path, strip_prefixes=strip_prefixes)
        if self.exists(path, strip_prefixes=strip_prefixes):
            self.s3.delete_object(Bucket=self.bucket, Key=key)
            return f"File deleted: s3://{self.bucket}/{key}"

        prefix = key if key.endswith("/") else f"{key}/"
        objects = [
            {"Key": item["Key"]}
            for response in self._list_objects(prefix=prefix)
            for item in response.get("Contents", [])
        ]
        if objects:
            self._delete_object_keys([item["Key"] for item in objects])
            return f"Directory deleted: s3://{self.bucket}/{prefix}"

        self.s3.delete_object(Bucket=self.bucket, Key=key)
        return f"File deleted: s3://{self.bucket}/{key}"

    def rename(
        self,
        old_path: str | Path,
        new_path: str | Path,
        *,
        strip_prefixes: Iterable[str] = (),
    ) -> tuple[str, str]:
        old_key = self._normalize_key(old_path, strip_prefixes=strip_prefixes)
        new_key = self._normalize_key(new_path, strip_prefixes=strip_prefixes)

        if self.exists(old_path, strip_prefixes=strip_prefixes):
            self.s3.copy_object(
                Bucket=self.bucket,
                CopySource={"Bucket": self.bucket, "Key": old_key},
                Key=new_key,
                **self._put_params(),
            )
            self.s3.delete_object(Bucket=self.bucket, Key=old_key)
            return old_key, new_key

        old_prefix = old_key if old_key.endswith("/") else f"{old_key}/"
        new_prefix = new_key if new_key.endswith("/") else f"{new_key}/"
        objects = [
            item["Key"]
            for response in self._list_objects(prefix=old_prefix)
            for item in response.get("Contents", [])
        ]
        if not objects:
            raise FileNotFoundError(str(old_path))

        for source_key in objects:
            suffix = source_key[len(old_prefix) :]
            self.s3.copy_object(
                Bucket=self.bucket,
                CopySource={"Bucket": self.bucket, "Key": source_key},
                Key=f"{new_prefix}{suffix}",
                **self._put_params(),
            )
        self._delete_object_keys(objects)
        return old_key, new_key

    def clear(self) -> None:
        objects = [
            {"Key": item["Key"]}
            for response in self._list_objects(prefix=self.prefix)
            for item in response.get("Contents", [])
        ]
        if objects:
            self._delete_object_keys([item["Key"] for item in objects])

    def _delete_object_keys(self, keys: list[str]) -> None:
        for index in range(0, len(keys), 1000):
            batch = [{"Key": key} for key in keys[index : index + 1000]]
            if batch:
                self.s3.delete_objects(Bucket=self.bucket, Delete={"Objects": batch})


class R2WorkspaceStorage(S3WorkspaceStorage):
    def __init__(
        self,
        *,
        bucket_name: str,
        account_id: str,
        access_key_id: str,
        secret_access_key: str,
        prefix: str = "workspace/",
        client: Any = None,
    ):
        endpoint_url = f"https://{account_id}.r2.cloudflarestorage.com"
        super().__init__(
            bucket_name=bucket_name,
            prefix=prefix,
            region="auto",
            aws_access_key_id=access_key_id,
            aws_secret_access_key=secret_access_key,
            endpoint_url=endpoint_url,
            enable_encryption=False,
            client=client,
        )


def create_workspace_storage(
    *,
    workspace_backend: str | None = None,
    namespace: str | None = None,
    workspace_dir: str | Path | None = None,
    config: WorkspaceConfig | dict | None = None,
) -> WorkspaceStorage:
    workspace_config = resolve_workspace_config(config)
    workspace_config = workspace_config.with_overrides(
        workspace_backend=workspace_backend,
        workspace_dir=workspace_dir,
    )
    workspace_backend = workspace_config.workspace_backend
    namespace = (namespace or "").strip("/")

    if workspace_backend == "local":
        root = workspace_config.local_namespace_path(namespace)
        return LocalWorkspaceStorage(root)

    if workspace_backend == "s3":
        bucket_name = workspace_config.s3_bucket
        if not bucket_name:
            raise ValueError("S3 workspace backend requires AWS_S3_BUCKET")
        prefix = workspace_config.namespace_prefix(namespace)
        return S3WorkspaceStorage(
            bucket_name=bucket_name,
            prefix=prefix,
            region=workspace_config.aws_region,
            aws_access_key_id=workspace_config.aws_access_key_id,
            aws_secret_access_key=workspace_config.aws_secret_access_key,
            endpoint_url=workspace_config.aws_endpoint_url,
        )

    if workspace_backend == "r2":
        required_fields = {
            "R2_BUCKET_NAME": workspace_config.r2_bucket_name,
            "R2_ACCOUNT_ID": workspace_config.r2_account_id,
            "R2_ACCESS_KEY_ID": workspace_config.r2_access_key_id,
            "R2_SECRET_ACCESS_KEY": workspace_config.r2_secret_access_key,
        }
        missing = [name for name, value in required_fields.items() if not value]
        if missing:
            raise ValueError(
                f"R2 workspace backend requires environment variables: {', '.join(missing)}"
            )
        prefix = workspace_config.namespace_prefix(namespace)
        return R2WorkspaceStorage(
            bucket_name=workspace_config.r2_bucket_name,
            account_id=workspace_config.r2_account_id,
            access_key_id=workspace_config.r2_access_key_id,
            secret_access_key=workspace_config.r2_secret_access_key,
            prefix=prefix,
        )

    raise ValueError("workspace_backend must be one of: local, s3, r2")
