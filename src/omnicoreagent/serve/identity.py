"""Who is asking, and what is theirs.

``OmniServe(agent, identify=...)`` takes one function of yours that reads a
request and says who sent it. Until then a server knew one shared token, and
took every name in a request as given: whoever held the token could read any
session by its ID and approve as anybody (0.8.2, 2026-12-29).

With it, a person reaches their own sessions, runs and goals, and nothing else.
The rules are one table of what is open to them, so a route added later is
closed until somebody decides whose it is.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from inspect import isawaitable
from typing import Any

from fastapi import HTTPException, Request

from omnicoreagent.core.sessions import NotYourSessionError, check_user_id, user_mark

from .state import get_agent, get_background_manager, get_config


@dataclass(frozen=True)
class Identity:
    """Who sent a request, as your ``identify`` function found out.

    A person reaches their own sessions, runs and goals.

    Attributes:
        user_id: your app's ID for the person.
        can_approve: may decide approvals and grant budgets. Off, because the
            person a customer agent talks to is rarely who should approve its
            refunds.
        can_set_goals: may set and change goals over HTTP, where nothing but
            their budget limits what they spend.
        staff: reaches everybody's, and the traces, metrics and background
            tasks of the server.
    """

    user_id: str
    can_approve: bool = False
    can_set_goals: bool = False
    staff: bool = False

    def __post_init__(self) -> None:
        check_user_id(self.user_id)


Identify = Callable[[Request], "Identity | str | None | Awaitable[Identity | str | None]"]


def asker(request: Request) -> Identity | None:
    """Who sent this request. None on a server that doesn't ask."""
    return getattr(request.state, "identity", None)


def name_of(request: Request, given: str | None) -> str | None:
    """The name to record: who it is when the server knows, else as given."""
    identity = asker(request)
    return identity.user_id if identity else given


def acting_as(request: Request, given: str | None) -> str | None:
    """Whose word this is on a goal. Staff speak for the app, as None does."""
    identity = asker(request)
    if identity is None:
        return given
    return None if identity.staff else identity.user_id


async def who_is_asking(request: Request) -> None:
    """Every route's first dependency: 401 for nobody, and 403 or 404 for
    what isn't theirs, before the route does anything."""
    identify = getattr(request.app.state, "identify", None)
    path = _template(request)
    if identify is None or path in _OPEN_TO_ALL:
        return
    found = identify(request)
    if isawaitable(found):
        found = await found
    if found is None:
        raise HTTPException(status_code=401, detail="Sign in first")
    identity = found if isinstance(found, Identity) else Identity(found)
    request.state.identity = identity

    if (request.method, path) in _DECISIONS and not identity.can_approve:
        raise HTTPException(
            status_code=403,
            detail=(
                f"{identity.user_id} may not decide this. Your app's identify function says "
                "who may: return Identity(user_id, can_approve=True)"
            ),
        )
    if identity.staff:
        return
    rule = _THEIRS.get((request.method, path))
    if rule is None:
        raise HTTPException(
            status_code=403,
            detail=(
                "This is for staff. Your app's identify function says who is: "
                "return Identity(user_id, staff=True)"
            ),
        )
    await rule(request, identity)


def _template(request: Request) -> str:
    path = request.scope["route"].path
    prefix = (get_config(request).api_prefix or "").strip("/")
    return path.removeprefix(f"/{prefix}") if prefix else path


# --- whose is it ------------------------------------------------------------
#
# What belongs to somebody else answers as if it did not exist.


async def _anyone(request: Request, identity: Identity) -> None:
    """The route itself keeps to what is theirs."""


async def _their_session(request: Request, identity: Identity) -> None:
    session_id = request.path_params["session_id"]
    if not await _owns_session(request, identity, session_id):
        raise HTTPException(status_code=404, detail=f"No session {session_id}")


async def _their_run(request: Request, identity: Identity) -> None:
    run_id = request.path_params["run_id"]
    record = await get_agent(request).get_run(run_id)
    if record is not None:
        user_id = record.get("user_id")
        if user_id == identity.user_id:
            return
        # Your own code ran it, in a session of theirs.
        if user_id is None and await _owns_session(request, identity, record.get("session_id")):
            return
    raise HTTPException(status_code=404, detail=f"No run {run_id}")


async def _their_goal(request: Request, identity: Identity) -> None:
    from omnicoreagent.background import GoalNotFoundError

    goal_id = request.path_params["goal_id"]
    manager = get_background_manager(request)
    if manager is None:
        return  # the route says so itself
    try:
        goal = await manager.goals.get(goal_id)
    except GoalNotFoundError:
        goal = None
    if goal is None or not is_theirs(goal, identity):
        raise HTTPException(status_code=404, detail=f"No goal {goal_id}")


async def _may_set_goals(request: Request, identity: Identity) -> None:
    if not identity.can_set_goals:
        raise HTTPException(
            status_code=403,
            detail=(
                f"{identity.user_id} may not set goals. Your app's identify function says "
                "who may: return Identity(user_id, can_set_goals=True)"
            ),
        )
    if "goal_id" in request.path_params:
        await _their_goal(request, identity)


def is_theirs(goal: Any, identity: Identity) -> bool:
    from omnicoreagent.background.goal_models import DEVELOPER

    if identity.staff:
        return True
    # Those fields also name your code and agents, and a person can be called
    # the same.
    if identity.user_id in {DEVELOPER, goal.agent_id}:
        return False
    return identity.user_id in {goal.created_by, goal.judge}


async def _owns_session(request: Request, identity: Identity, session_id: str | None) -> bool:
    session = await get_agent(request).get_session(session_id) if session_id else None
    return session is not None and session["user_id"] == identity.user_id


async def claim_for(request: Request, session_id: str) -> None:
    """Give a session to who is asking, before anything runs in it.

    A session that is nobody's but isn't new is refused: its ID would
    otherwise be all it takes to read what your own code, a goal or somebody
    since deleted left there.
    """
    identity = asker(request)
    if identity is None:
        return
    agent = get_agent(request)
    if not identity.staff and await agent.get_session(session_id) is None:
        if session_id.startswith(_RUNTIME_SESSIONS) or await _is_used(
            agent, session_id, identity.user_id
        ):
            raise NotYourSessionError(session_id, identity.user_id)
    await agent.claim_session(session_id, identity.user_id)


async def _is_used(agent: Any, session_id: str, user_id: str) -> bool:
    """Whether something of somebody else's is left under a session's ID."""
    if await agent.get_session_history(session_id) or await agent.list_runs(
        session_id=session_id, limit=1
    ):
        return True
    # Traces outlive a deletion, and by default a restart too, which the memory
    # store doesn't: people were locked out of their own conversations. The
    # traces say whose it was (2026-12-29). One that names them is enough, since
    # your own code may have run in it naming nobody, unless one names somebody
    # else: an ID that two people had is neither's.
    traces = await agent.list_telemetry_traces(session_id=session_id)
    marks = {((trace.get("metadata") or {}).get("extra") or {}).get("user_mark") for trace in traces}
    return bool(traces) and marks - {None} != {user_mark(session_id, user_id)}


_RUNTIME_SESSIONS = ("goal:", "background:")
_OPEN_TO_ALL = {"/health", "/ready"}
_DECISIONS = {
    ("POST", "/runs/{run_id}/approvals/{approval_id}"),
    ("POST", "/runs/{run_id}/budget"),
    # It takes back a no, or has the call made again.
    ("POST", "/goals/{goal_id}/lost"),
}
_THEIRS: dict[tuple[str, str], Callable[[Request, Identity], Awaitable[None]]] = {
    ("POST", "/run"): _anyone,
    ("POST", "/run/sync"): _anyone,
    ("GET", "/sessions"): _anyone,
    ("DELETE", "/sessions"): _anyone,
    ("GET", "/sessions/{session_id}/history"): _their_session,
    ("DELETE", "/sessions/{session_id}"): _their_session,
    ("GET", "/events/{session_id}"): _their_session,
    ("GET", "/events/{session_id}/list"): _their_session,
    ("GET", "/events/{session_id}/trace"): _their_session,
    ("GET", "/runs"): _anyone,
    ("GET", "/runs/{run_id}"): _their_run,
    ("GET", "/runs/{run_id}/trajectory"): _their_run,
    ("GET", "/runs/{run_id}/budget"): _their_run,
    ("POST", "/runs/{run_id}/budget"): _their_run,
    ("POST", "/runs/{run_id}/approvals/{approval_id}"): _their_run,
    ("POST", "/runs/{run_id}/steer"): _their_run,
    ("POST", "/runs/{run_id}/interrupt"): _their_run,
    ("POST", "/runs/{run_id}/resume"): _their_run,
    ("GET", "/goals"): _anyone,
    ("DELETE", "/goals"): _anyone,
    ("DELETE", "/goals/{goal_id}"): _their_goal,
    ("POST", "/goals/{goal_id}/lost"): _their_goal,
    ("POST", "/goals"): _may_set_goals,
    ("PATCH", "/goals/{goal_id}"): _may_set_goals,
    ("GET", "/goals/{goal_id}"): _their_goal,
    ("POST", "/goals/{goal_id}/accept"): _their_goal,
    ("POST", "/goals/{goal_id}/results/{result_id}/accept"): _their_goal,
    ("POST", "/goals/{goal_id}/results/{result_id}/reject"): _their_goal,
    ("POST", "/goals/{goal_id}/messages"): _their_goal,
    ("POST", "/goals/{goal_id}/stop"): _their_goal,
    ("POST", "/goals/{goal_id}/resume"): _their_goal,
}
