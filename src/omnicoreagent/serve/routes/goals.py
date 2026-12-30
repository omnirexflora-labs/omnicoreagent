"""Goals over HTTP: the same ``manager.goals`` your Python code uses."""

from fastapi import APIRouter, HTTPException, Request

from omnicoreagent.background import (
    AgentNotFoundError,
    Goal,
    GoalAlreadyExistsError,
    GoalClosedError,
    GoalNotDeletedError,
    GoalNotFoundError,
    GoalStatus,
    NotYourGoalError,
    SentMessage,
)

from ..models import (
    GoalActRequest,
    GoalChangeRequest,
    GoalCreateRequest,
    GoalRejectRequest,
    GoalResponse,
    GoalSettleRequest,
    GoalStopRequest,
    GoalsResponse,
    HttpErrorResponse,
    MessageRequest,
)
from ..identity import acting_as, asker, is_theirs, name_of
from omnicoreagent.background.goal_models import DEVELOPER
from .sessions import _WHOSE_ERRORS, whose_things
from ..state import get_config
from .background import _require_background_manager

_HTTP_ERROR = {"model": HttpErrorResponse}
_STATUS = (
    (NotYourGoalError, 403),
    (GoalNotFoundError, 404),
    (AgentNotFoundError, 404),
    (LookupError, 404),
    (GoalAlreadyExistsError, 409),
    (GoalClosedError, 409),
    (GoalNotDeletedError, 409),
    (ValueError, 422),
)
_REFUSED = tuple(kind for kind, _ in _STATUS)


def create_goals_router() -> APIRouter:
    """Create the goal endpoints."""
    router = APIRouter(prefix="/goals", tags=["Goals"])

    @router.post(
        "",
        response_model=GoalResponse,
        summary="Set a goal",
        responses={404: _HTTP_ERROR, 409: _HTTP_ERROR, 503: _HTTP_ERROR},
    )
    async def create_goal(request: Request, body: GoalCreateRequest) -> GoalResponse:
        goals = _goals(request)
        given = body.model_dump(exclude_none=True)
        # Null means something here: never stop for failures.
        given["pause_after_failures"] = body.pause_after_failures
        served = get_config(request).background_agent_id
        given.setdefault("agent_id", served)
        identity = asker(request)
        if identity is not None:
            given["created_by"] = identity.user_id
            if identity.user_id in {DEVELOPER, given["agent_id"]}:
                # Their goal would read as your code's, or the agent's.
                raise HTTPException(status_code=403, detail=f"{identity.user_id} can't set goals by that name")
            if not identity.staff and given["agent_id"] != served:
                raise HTTPException(status_code=403, detail="Only staff may name another agent")
        return await _answer(goals.create(given.pop("goal_id", None), **given))

    @router.get("", response_model=GoalsResponse, summary="List goals")
    async def list_goals(
        request: Request, agent_id: str | None = None, status: GoalStatus | None = None
    ) -> GoalsResponse:
        found = await _goals(request).list(agent_id=agent_id, status=status)
        identity = asker(request)
        if identity is not None:
            found = [goal for goal in found if is_theirs(goal, identity)]
        return GoalsResponse(goals=[_response(goal) for goal in found], total=len(found))

    @router.get(
        "/{goal_id}",
        response_model=GoalResponse,
        summary="See what is done and what is left",
        responses={404: _HTTP_ERROR, 503: _HTTP_ERROR},
    )
    async def get_goal(request: Request, goal_id: str) -> GoalResponse:
        return await _answer(_goals(request).get(goal_id))

    @router.patch(
        "/{goal_id}",
        response_model=GoalResponse,
        summary="Change a goal",
        responses={403: _HTTP_ERROR, 404: _HTTP_ERROR, 409: _HTTP_ERROR, 503: _HTTP_ERROR},
    )
    async def change_goal(request: Request, goal_id: str, body: GoalChangeRequest) -> GoalResponse:
        # Only what was sent: "ends_at": null takes the end date away, and
        # leaving it out keeps the one there is.
        given = body.model_dump(exclude_unset=True)
        given["by"] = acting_as(request, body.by)
        return await _answer(_goals(request).change(goal_id, **given))

    @router.post(
        "/{goal_id}/accept",
        response_model=GoalResponse,
        summary="Accept every result the agent has claimed",
        responses={403: _HTTP_ERROR, 404: _HTTP_ERROR, 409: _HTTP_ERROR, 503: _HTTP_ERROR},
    )
    async def accept_goal(
        request: Request, goal_id: str, body: GoalActRequest | None = None
    ) -> GoalResponse:
        return await _answer(_goals(request).accept(goal_id, by=acting_as(request, body.by if body else None)))

    @router.post(
        "/{goal_id}/results/{result_id}/accept",
        response_model=GoalResponse,
        summary="Accept one result",
        responses={403: _HTTP_ERROR, 404: _HTTP_ERROR, 409: _HTTP_ERROR, 503: _HTTP_ERROR},
    )
    async def accept_result(
        request: Request, goal_id: str, result_id: str, body: GoalActRequest | None = None
    ) -> GoalResponse:
        by = acting_as(request, body.by if body else None)
        return await _answer(_goals(request).accept(goal_id, result_id, by=by))

    @router.post(
        "/{goal_id}/results/{result_id}/reject",
        response_model=GoalResponse,
        summary="Send one result back, with the reason",
        responses={403: _HTTP_ERROR, 404: _HTTP_ERROR, 409: _HTTP_ERROR, 503: _HTTP_ERROR},
    )
    async def reject_result(
        request: Request, goal_id: str, result_id: str, body: GoalRejectRequest
    ) -> GoalResponse:
        return await _answer(_goals(request).reject(goal_id, result_id, body.note, by=acting_as(request, body.by)))

    @router.post(
        "/{goal_id}/lost",
        response_model=GoalResponse,
        summary="Say what came of a call that was cut off",
        description="It did not happen: the agent may make it. It did: it is not made again.",
        responses={403: _HTTP_ERROR, 404: _HTTP_ERROR, 503: _HTTP_ERROR},
    )
    async def settle_lost_call(request: Request, goal_id: str, body: GoalSettleRequest) -> GoalResponse:
        by = acting_as(request, body.by)
        return await _answer(_goals(request).settle_call(goal_id, body.call_id, happened=body.happened, by=by))

    @router.post(
        "/{goal_id}/messages",
        response_model=SentMessage,
        summary="Send a message to whoever works on the goal",
        responses={404: _HTTP_ERROR, 409: _HTTP_ERROR, 503: _HTTP_ERROR},
    )
    async def send_goal_message(
        request: Request, goal_id: str, body: MessageRequest
    ) -> SentMessage:
        manager = _require_background_manager(request)
        try:
            return await manager.send_message(
                goal_id=goal_id, **{**body.model_dump(), "sender": name_of(request, body.sender)}
            )
        except _REFUSED as exc:
            raise _http_error(exc) from exc

    @router.post(
        "/{goal_id}/stop",
        response_model=GoalResponse,
        summary="Stop a goal and every goal under it",
        responses={403: _HTTP_ERROR, 404: _HTTP_ERROR, 409: _HTTP_ERROR, 503: _HTTP_ERROR},
    )
    async def stop_goal(
        request: Request, goal_id: str, body: GoalStopRequest | None = None
    ) -> GoalResponse:
        body = body or GoalStopRequest()
        return await _answer(_goals(request).stop(goal_id, by=acting_as(request, body.by), reason=body.reason))

    @router.post(
        "/{goal_id}/resume",
        response_model=GoalResponse,
        summary="Let a stopped goal go on",
        responses={403: _HTTP_ERROR, 404: _HTTP_ERROR, 409: _HTTP_ERROR, 503: _HTTP_ERROR},
    )
    async def resume_goal(
        request: Request, goal_id: str, body: GoalActRequest | None = None
    ) -> GoalResponse:
        return await _answer(_goals(request).resume(goal_id, by=acting_as(request, body.by if body else None)))

    @router.delete(
        "",
        summary="Delete all of a person's goals",
        description="Every goal they set or judge, with its runs, messages and conversation, for good.",
        responses={**_WHOSE_ERRORS, 409: _HTTP_ERROR, 503: _HTTP_ERROR},
    )
    async def delete_goals(request: Request, user_id: str | None = None) -> dict:
        whose = whose_things(request, user_id)
        try:
            return {"status": "deleted", "user_id": whose, "count": await _goals(request).delete_all(whose)}
        except GoalNotDeletedError as exc:
            raise _http_error(exc) from exc

    @router.delete(
        "/{goal_id}",
        summary="Delete a goal and every goal under it",
        description="Its record, runs, messages and conversation, for good. An open one is stopped first.",
        responses={403: _HTTP_ERROR, 404: _HTTP_ERROR, 409: _HTTP_ERROR, 503: _HTTP_ERROR},
    )
    async def delete_goal(request: Request, goal_id: str) -> dict:
        try:
            await _goals(request).delete(goal_id, by=acting_as(request, None))
        except _REFUSED as exc:
            raise _http_error(exc) from exc
        return {"status": "deleted", "goal_id": goal_id}

    return router


def _goals(request: Request):
    return _require_background_manager(request).goals


async def _answer(doing) -> GoalResponse:
    try:
        return _response(await doing)
    except _REFUSED as exc:
        raise _http_error(exc) from exc


def _http_error(exc: Exception) -> HTTPException:
    status = next(code for kind, code in _STATUS if isinstance(exc, kind))
    return HTTPException(status_code=status, detail=str(exc))


def _response(goal: Goal) -> GoalResponse:
    return GoalResponse(
        **goal.model_dump(exclude={"wake_soon", "settled_calls", "forgotten"}),
        done=[item.id for item in goal.done],
        left=[item.id for item in goal.left],
    )
