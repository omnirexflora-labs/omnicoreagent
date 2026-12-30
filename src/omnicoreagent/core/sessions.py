"""Who a session belongs to, and one run at a time in it."""

from __future__ import annotations

import hashlib

from collections.abc import Iterator
from contextlib import contextmanager

from omnicoreagent.core.runs import RunTakenError


class SessionBusyError(RuntimeError):
    """A message was refused because its session already has a run in progress.

    Nothing of the refused message is kept: no run record, no history, and
    nothing of it reaches the run in progress. ``run_id`` is that run, for
    ``agent.steer(run_id, message)``; None when it is not known.
    """

    def __init__(self, session_id: str, run_id: str | None = None):
        self.session_id = session_id
        self.run_id = run_id
        busy = f"run {run_id} is" if run_id else "a run is"
        steer = f"steer({run_id!r}, message)" if run_id else "steer(run_id, message)"
        super().__init__(
            f"Session {session_id} is busy: {busy} still in progress, and this message was "
            f"not saved. To give it to that run, call {steer}. To start a new run, "
            "wait for that one to end, or use another session_id."
        )


class NotYourSessionError(PermissionError):
    """A user asked for a session that belongs to somebody else. Nothing ran and
    nothing was saved. It doesn't say whose it is."""

    def __init__(self, session_id: str, user_id: str):
        self.session_id = session_id
        self.user_id = user_id
        super().__init__(f"Session {session_id} does not belong to {user_id}")


def check_user_id(user_id: str) -> str:
    if not isinstance(user_id, str) or not user_id.strip():
        raise ValueError("user_id must be a non-empty string")
    return user_id


class SessionsInUse:
    """The sessions one agent is running in now, each with its run.

    ``hold`` checks and takes the session with no await in between, so of two
    messages that arrive together exactly one gets it. Before this the check
    came after the second run had emptied the session's working messages and
    saved its own: the run in progress went on without the results of the
    tools it had called, and answered the refused message as well (found
    2026-12-29, building a persistent agent on 0.8.2).
    """

    def __init__(self) -> None:
        self._runs: dict[str, str] = {}

    def run_in(self, session_id: str) -> str | None:
        return self._runs.get(session_id)

    @contextmanager
    def hold(self, session_id: str, run_id: str) -> Iterator[None]:
        holder = self._runs.get(session_id)
        if holder == run_id:
            # The same run started twice is not a second message.
            raise RunTakenError(f"Run {run_id} is already running")
        if holder is not None:
            raise SessionBusyError(session_id, holder)
        self._runs[session_id] = run_id
        try:
            yield
        finally:
            self.release(session_id, run_id)

    def release(self, session_id: str, run_id: str) -> None:
        """Free the session, unless another run has it by now."""
        if self._runs.get(session_id) == run_id:
            del self._runs[session_id]


def user_mark(session_id: str, user_id: str) -> str:
    """Tells whether a session's trace is a user's, and doesn't name them in it.
    Whoever has the trace and a list of your users can still work it out."""
    return hashlib.sha256(f"{session_id}\n{user_id}".encode()).hexdigest()[:16]
