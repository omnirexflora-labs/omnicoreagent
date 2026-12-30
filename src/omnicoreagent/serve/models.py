"""
OmniServe Request/Response Models.

Pydantic models for API request/response schemas.
"""

from datetime import datetime
from typing import Literal, Any, Optional
from pydantic import BaseModel, ConfigDict, Field, model_serializer

from omnicoreagent.background import (
    BackgroundAgentSpec,
    BackgroundRun,
    BackgroundScheduleState,
    BackgroundTaskSpec,
    GoalMessage,
    GoalNote,
    GoalResult,
    GoalStatus,
    OverlapPolicy,
    RetryPolicy,
    ScheduleSpec,
    SessionPolicy,
    WorkspacePolicy,
)


# =============================================================================
# Request Models
# =============================================================================


class RunRequest(BaseModel):
    """Request model for agent run endpoint."""

    query: str = Field(..., description="The query/prompt for the agent")
    session_id: Optional[str] = Field(
        None, description="Optional session ID for conversation continuity"
    )


class BackgroundAgentRegistrationRequest(BaseModel):
    """Register the served agent or an agent spec for background work."""

    agent_id: str | None = Field(
        default=None,
        description="Agent id. Defaults to OmniServe background_agent_id.",
    )
    replace: bool = Field(default=False, description="Replace an existing agent spec")
    spec: BackgroundAgentSpec | None = Field(
        default=None,
        description="Optional agent spec. Omit to register the served agent.",
    )


class BackgroundTaskCreateRequest(BaseModel):
    """Create a background task."""

    task_id: str = Field(..., description="Stable task identifier")
    agent_id: str | None = Field(
        default=None,
        description="Agent id. Defaults to OmniServe background_agent_id.",
    )
    query: str = Field(..., description="Instruction executed for each run")
    schedule: ScheduleSpec = Field(..., description="Manual, once, interval, or cron")
    enabled: bool = Field(default=True, description="Whether the scheduler may run it")
    timeout_seconds: int | None = Field(default=None, description="Per-run timeout")
    retry_policy: RetryPolicy = Field(default_factory=RetryPolicy)
    overlap_policy: OverlapPolicy = Field(default=OverlapPolicy.SKIP_IF_RUNNING)
    session_policy: SessionPolicy = Field(default_factory=SessionPolicy)
    workspace_policy: WorkspacePolicy = Field(default_factory=WorkspacePolicy)
    metadata: dict[str, Any] = Field(default_factory=dict)
    remember_between_runs: bool | None = Field(
        default=None,
        description=(
            "Tell each run why it woke and how the last one ended, and do not repeat "
            "blindly a tool call that an earlier run lost"
        ),
    )
    pause_after_failures: int | None = Field(
        default=None, ge=1, description="Pause the schedule once this many runs in a row have failed"
    )
    replace: bool = Field(default=False, description="Replace an existing task")


class BackgroundTaskPatchRequest(BaseModel):
    """Patch mutable fields on a background task."""

    query: str | None = None
    schedule: ScheduleSpec | None = None
    enabled: bool | None = None
    timeout_seconds: int | None = None
    retry_policy: RetryPolicy | None = None
    overlap_policy: OverlapPolicy | None = None
    session_policy: SessionPolicy | None = None
    workspace_policy: WorkspacePolicy | None = None
    metadata: dict[str, Any] | None = None


class GoalCreateRequest(BaseModel):
    """Set a goal for the served agent."""

    goal_id: str | None = Field(default=None, description="Made for you when left out")
    agent_id: str | None = Field(
        default=None, description="Agent id. Defaults to OmniServe background_agent_id."
    )
    outcome: str = Field(..., description="What is true once the goal is met")
    results: list[str | dict[str, Any]] | None = Field(
        default=None,
        description=(
            "What proves it: sentences, or objects with text, id, target and check. "
            "Without any, the outcome is the only result"
        ),
    )
    created_by: str | None = Field(
        default=None,
        description=(
            "Who set it, and accepts or rejects what no check decides. Taken as given, "
            "unless the server knows who is asking (`identify=`)"
        ),
    )
    ends_at: str | None = Field(
        default=None, description="When it ends, met or not: an ISO time, or a day (its end, UTC)"
    )
    check_every: str | int = Field(
        default="1d", description="How often the agent wakes: '30m', '6h', '1d', or seconds"
    )
    shortest_gap: str | int = Field(
        default="5m", description="The soonest that the agent can ask to be woken in between"
    )
    budget: list[dict[str, Any]] | None = Field(
        default=None, description="Budget limits that all of the goal's runs spend together"
    )
    timeout_seconds: int | None = Field(default=None, description="Per-run timeout")
    pause_after_failures: int | None = Field(
        default=3, ge=1, description="Stop once this many runs in a row have failed; null never stops"
    )


class GoalChangeRequest(BaseModel):
    """Change a goal. Only the fields sent change."""

    outcome: str | None = None
    results: list[str | dict[str, Any]] | None = None
    ends_at: str | None = None
    check_every: str | int | None = None
    shortest_gap: str | int | None = None
    budget: list[dict[str, Any]] | None = None
    by: str | None = Field(default=None, description="Who is changing it")


class GoalActRequest(BaseModel):
    by: str | None = Field(
        default=None, description="Who is asking. Left out, your app itself is"
    )


class GoalRejectRequest(GoalActRequest):
    note: str = Field(..., min_length=1, description="Why. The agent works from it")


class GoalSettleRequest(GoalActRequest):
    call_id: str = Field(..., min_length=1, description="The `tool_call_id` of a call in the goal's `lost`")
    happened: bool = Field(..., description="Whether it took effect")


class GoalStopRequest(GoalActRequest):
    reason: str | None = Field(default=None, description="Kept on the goal")


class MessageRequest(BaseModel):
    text: str = Field(..., min_length=1, description="What the agent is told")
    sender: str | None = Field(
        default=None, description="Who says it, shown to the agent. With `identify=`, who is asking"
    )
    message_id: str | None = Field(
        default=None, description="An id of yours: the same one sent again arrives once"
    )


class AgentStopRequest(BaseModel):
    reason: str | None = Field(default=None, description="Kept on the stop")


class AgentStopResponse(BaseModel):
    status: str = "stopped"
    lost: list[dict[str, Any]] = Field(
        description="Tool calls that were cut off: nobody knows whether they happened"
    )


class GoalResponse(BaseModel):
    """A goal as it stands."""

    goal_id: str
    agent_id: str
    outcome: str
    status: GoalStatus
    reason: str | None
    done: list[str] = Field(description="Ids of the results that are met")
    left: list[str] = Field(description="Ids of the results that are not, claimed ones included")
    results: list[GoalResult]
    created_by: str
    created_by_type: str
    answers_to: str | None
    parent_goal_id: str | None
    ends_at: datetime | None
    check_every_seconds: int
    shortest_gap_seconds: int
    timeout_seconds: int | None
    pause_after_failures: int | None
    next_wakeup: datetime | None = Field(description="The wake-up that the agent asked for")
    wakeup_reason: str | None
    budget: list[dict[str, Any]]
    notes: list[GoalNote]
    told: list[GoalMessage] = Field(description="What people told the agent, as it read it")
    lost: list[dict[str, Any]] = Field(
        description=(
            "Tool calls that were cut off: nobody knows whether they happened. "
            "With `happened`: a check found that this one did"
        )
    )
    changes: list[dict[str, Any]]
    created_at: datetime
    updated_at: datetime
    closed_at: datetime | None
    version: int


class GoalsResponse(BaseModel):
    goals: list[GoalResponse]
    total: int


class BackgroundTaskRunRequest(BaseModel):
    """Queue a manual run, optionally waiting for terminal state."""

    query: str | None = Field(
        default=None,
        description="Optional one-off query override for this run",
    )
    wait: bool = Field(
        default=False,
        description="Wait for the run to reach a terminal status before returning",
    )


# =============================================================================
# Response Models
# =============================================================================


class RunResponse(BaseModel):
    """Response model for synchronous agent run."""

    status: str = Field(
        "success",
        description=(
            "Runtime outcome: success, error, cancelled, awaiting_approval, or "
            "awaiting_budget"
        ),
    )
    termination_reason: Optional[str] = Field(
        None, description="Why execution terminated"
    )
    guardrail_result: Optional[dict[str, Any]] = None
    response: Optional[str] = Field(
        None, description="Agent's response (none while the run awaits approval)"
    )
    approvals: Optional[list[dict[str, Any]]] = Field(
        None, description="Approvals a paused run is waiting for"
    )
    budget_request: Optional[dict[str, Any]] = Field(
        None, description="The budget a waiting run ran out of, and what it needs"
    )
    side_effects: Optional[list[dict[str, Any]]] = Field(
        None,
        description=(
            "When the run ended in error: the calls it already made that may have "
            "changed something (tool name, call id, outcome success or unknown). "
            "Resume the run; a new run can repeat them."
        ),
    )
    session_id: str = Field(..., description="Session ID for this conversation")
    agent_name: str = Field(..., description="Name of the agent")
    metric: Optional[dict[str, Any]] = Field(
        None, description="Optional metrics for this run"
    )
    trace_id: Optional[str] = Field(None, description="Telemetry trace ID for this run")
    run_id: Optional[str] = Field(None, description="Runtime run ID for this run")

    @model_serializer(mode="wrap")
    def _omit_empty_side_effects(self, handler):
        # Most runs have none; the key appears only when there is something
        # to say, so existing clients see the same shape as before.
        data = handler(self)
        if data.get("side_effects") is None:
            data.pop("side_effects", None)
        return data


class ApprovalDecisionRequest(BaseModel):
    """A person's decision on an approval a run is waiting for."""

    decision: Literal["approve", "deny"]
    approver: Optional[str] = Field(
        None,
        min_length=1,
        description="Who decided. Required, unless the server knows who is asking (`identify=`)",
    )
    note: Optional[str] = Field(None, description="Reason; a denial's note reaches the model")
    arguments: Optional[dict[str, Any]] = Field(
        None, description="Approve this edited call instead of the one asked for"
    )


class BudgetDecisionRequest(BaseModel):
    """A person's decision on the budget a waiting run ran out of."""

    decision: Literal["grant", "deny"]
    approver: Optional[str] = Field(
        None,
        min_length=1,
        description="Who decided. Required, unless the server knows who is asking (`identify=`)",
    )
    amount: Optional[float] = Field(
        None,
        gt=0,
        description="How much to add; the run's shortfall when left out",
    )
    note: Optional[str] = Field(None, description="Why")


class OutcomeRequest(BaseModel):
    """What a run turned out to be worth, reported after it ended."""

    source: str = Field(..., min_length=1, description="Who reports it (github, reviewer, an evaluator)")
    reward: Optional[float] = Field(None, description="The number a trainer or evaluator uses")
    label: Optional[str] = Field(None, description="What the outcome is called (merged, accepted)")
    detail: Optional[dict] = Field(None, description="Anything else worth keeping")


class SteerRequest(BaseModel):
    """A message for a run, delivered at its next step boundary."""

    message: str = Field(..., min_length=1, description="The message for the run")
    sender: Optional[str] = Field(None, description="Who sent it (recorded). With `identify=`, who is asking")


class HealthResponse(BaseModel):
    """Response model for health check endpoint."""

    status: str = Field(..., description="Health status ('healthy' or 'unhealthy')")
    agent_name: str = Field(..., description="Name of the agent")
    uptime: float = Field(..., description="Server uptime in seconds")
    version: str = Field(default="0+unknown", description="OmniCoreAgent version")


class ReadinessResponse(BaseModel):
    """Response model for readiness check endpoint."""

    ready: bool = Field(..., description="Whether the agent is ready")
    agent_name: str = Field(..., description="Name of the agent")
    initialized: bool = Field(..., description="Whether the agent is initialized")
    mcp_connected: bool = Field(
        ...,
        description=(
            "Whether MCP readiness is satisfied. True when no MCP servers are "
            "configured, or when every configured MCP server has a connected session."
        ),
    )
    mcp_servers: dict[str, dict[str, Any]] = Field(
        default_factory=dict,
        description=(
            "Each configured MCP server's status (connected, disconnected, failed, "
            "not_connected) and its last error, so a partial failure is visible."
        ),
    )


class ToolInfo(BaseModel):
    """Information about an available tool."""

    name: str = Field(..., description="Tool name")
    description: str = Field(..., description="Tool description")
    model_config = ConfigDict(populate_by_name=True)

    input_schema: dict[str, Any] = Field(
        default_factory=dict, alias="inputSchema", description="Tool input schema"
    )
    type: str = Field(..., description="Tool type ('mcp' or 'local')")


class ToolsResponse(BaseModel):
    """Response model for tools listing endpoint."""

    tools: list[ToolInfo] = Field(..., description="List of available tools")
    total: int = Field(..., description="Total number of tools")


class MetricsResponse(BaseModel):
    """Response model for metrics endpoint."""

    total_requests: int = Field(0, description="Total number of requests")
    total_request_tokens: int = Field(0, description="Total request tokens used")
    total_response_tokens: int = Field(0, description="Total response tokens used")
    total_tokens: int = Field(0, description="Total tokens used")
    total_time: float = Field(0, description="Total processing time in seconds")
    average_time: float = Field(0, description="Average time per request")


class SessionHistoryResponse(BaseModel):
    """Response model for session history endpoint."""

    session_id: str = Field(..., description="Session ID")
    messages: list[dict[str, Any]] = Field(..., description="Message history")
    count: int = Field(..., description="Number of messages")


class SessionsResponse(BaseModel):
    """A user's sessions."""

    user_id: str = Field(..., description="Whose they are")
    sessions: list[dict[str, Any]] = Field(
        ..., description="Each with session_id, user_id, created_at and last_active_at"
    )
    count: int = Field(..., description="Number of sessions returned")


class EventsResponse(BaseModel):
    """Response model for telemetry events endpoint."""

    session_id: str = Field(..., description="Session ID")
    events: list[dict[str, Any]] = Field(..., description="Telemetry events list")
    count: int = Field(..., description="Number of telemetry events")


class TraceResponse(BaseModel):
    """Response model for session telemetry trace summary endpoint."""

    session_id: str = Field(..., description="Session ID")
    summary: dict[str, Any] = Field(..., description="Telemetry trace summary")
    steps: list[dict[str, Any]] = Field(..., description="Ordered telemetry events")


class TelemetryEventsResponse(BaseModel):
    """Response model for filtered telemetry events."""

    filters: dict[str, Any] = Field(default_factory=dict)
    events: list[dict[str, Any]] = Field(..., description="Telemetry events list")
    count: int = Field(..., description="Number of telemetry events")


class TelemetryTraceDetailResponse(BaseModel):
    """Response model for one telemetry trace."""

    filters: dict[str, Any] = Field(default_factory=dict)
    summary: dict[str, Any] = Field(..., description="Telemetry trace summary")
    trace: dict[str, Any] = Field(..., description="Full telemetry trace")


class TelemetryTraceListResponse(BaseModel):
    """Response model for filtered telemetry traces."""

    filters: dict[str, Any] = Field(default_factory=dict)
    traces: list[dict[str, Any]] = Field(..., description="Telemetry traces")
    count: int = Field(..., description="Number of telemetry traces")


class BackgroundStatusResponse(BaseModel):
    """Simple status response for background control endpoints."""

    status: str = Field(..., description="Operation status")


class BackgroundManagerStatusResponse(BaseModel):
    """Inspectable background manager state."""

    running: bool
    initialized: bool
    worker_id: str
    lease_seconds: float
    agents: int
    tasks: int
    runs: int
    active_runs: int
    status_counts: dict[str, int]


class BackgroundTaskStatusResponse(BaseModel):
    """Inspectable status for one background task."""

    task_id: str
    agent_id: str
    enabled: bool
    schedule: ScheduleSpec
    schedule_state: BackgroundScheduleState | None
    runs: int
    active_runs: int
    status_counts: dict[str, int]
    latest_run: BackgroundRun | None


class BackgroundAgentsResponse(BaseModel):
    """Response model for background agent listing."""

    agents: list[BackgroundAgentSpec]
    total: int


class BackgroundTasksResponse(BaseModel):
    """Response model for background task listing."""

    tasks: list[BackgroundTaskSpec]
    total: int


class BackgroundRunsResponse(BaseModel):
    """Response model for background run listing."""

    runs: list[BackgroundRun]
    total: int


class BackgroundRunEventsResponse(BaseModel):
    """Response model for background run event replay."""

    run_id: str
    events: list[dict[str, Any]]
    count: int


class BackgroundRunWorkspaceResponse(BaseModel):
    """Response model for background run workspace inspection."""

    run_id: str
    task_id: str
    agent_id: str
    workspace_path: str
    files: list[dict[str, Any]]


class HttpErrorResponse(BaseModel):
    """Response shape produced by FastAPI HTTPException."""

    detail: Any = Field(..., description="Error detail")


class BackgroundRunTimeoutDetail(BaseModel):
    """Detail payload for a background run wait timeout."""

    message: str = Field(..., description="Timeout message")
    run_id: str = Field(..., description="Run that can be inspected later")
    task_id: str = Field(..., description="Task that created the run")
    status: str = Field(..., description="Latest run status")
    wait_timeout_seconds: float | None = Field(
        None, description="Background run wait budget applied to the request"
    )
    request_timeout_seconds: float | None = Field(
        None, description="Outer HTTP request timeout"
    )


class BackgroundRunTimeoutResponse(BaseModel):
    """HTTPException response for background run wait timeout."""

    detail: BackgroundRunTimeoutDetail


class ErrorResponse(BaseModel):
    """Standard error response model."""

    error: str = Field(..., description="Error type")
    message: str = Field(..., description="Error message")
    detail: Optional[str] = Field(None, description="Additional error details")
