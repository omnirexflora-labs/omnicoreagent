"""Typed errors for durable background execution."""


class BackgroundAgentError(Exception):
    """Base error for background execution."""


class AgentAlreadyRegisteredError(BackgroundAgentError):
    """Raised when registering an existing agent without replacement."""


class AgentNotFoundError(BackgroundAgentError):
    """Raised when an agent cannot be found."""


class TaskAlreadyRegisteredError(BackgroundAgentError):
    """Raised when registering an existing task without replacement."""


class TaskNotFoundError(BackgroundAgentError):
    """Raised when a task cannot be found or cannot be run."""


class RunNotFoundError(BackgroundAgentError):
    """Raised when a run cannot be found."""


class InvalidScheduleError(BackgroundAgentError, ValueError):
    """Raised when schedule configuration is invalid."""


class InvalidTaskStoreError(BackgroundAgentError):
    """Raised when task-store configuration is invalid."""


class TaskStoreError(BackgroundAgentError):
    """Raised when task-store operations fail."""


class AgentStoppedError(BackgroundAgentError):
    """Raised when starting background work of an agent that was stopped."""


class GoalNotFoundError(BackgroundAgentError):
    """Raised when a goal cannot be found."""


class GoalAlreadyExistsError(BackgroundAgentError):
    """Raised when a goal with the same id exists."""


class GoalClosedError(BackgroundAgentError):
    """Raised when changing a goal that is over."""


class GoalNotDeletedError(BackgroundAgentError):
    """A goal, or some of a person's, could not be deleted. Nothing is lost by
    asking again; ``left`` names the ones that are still there."""

    def __init__(self, message: str, left: list[str] | None = None, deleted: int = 0) -> None:
        super().__init__(message)
        self.left = left or []
        self.deleted = deleted


class NotYourGoalError(BackgroundAgentError, PermissionError):
    """Raised when someone acts on a goal that answers to someone else."""


class GoalConflictError(TaskStoreError):
    """Raised when a goal changed since it was read, so a save would undo it."""


class LessonNotFoundError(BackgroundAgentError):
    """Raised when an agent has no such lesson."""


class LessonRefusedError(BackgroundAgentError, ValueError):
    """A lesson that may not be kept as it is written; the message says why."""


class LessonStateError(BackgroundAgentError):
    """Raised when a lesson is past what is asked of it: one that was undone
    can't be approved."""


class LessonConflictError(TaskStoreError):
    """Raised when an agent's lessons changed since they were read, so a save
    would undo it."""


class TaskBusyError(TaskStoreError):
    """Another server has had hold of the task for too long. Try again."""


class RunCancellationRequestedError(TaskStoreError):
    """Raised when a cancellation request wins a non-terminal transition race."""


class RunLeaseError(BackgroundAgentError):
    """Raised when a run lease cannot be acquired or verified."""


class RunCancelledError(BackgroundAgentError):
    """Raised when a run is cancelled."""


class RunTimeoutError(BackgroundAgentError):
    """Raised when a run times out."""


class RunExecutionError(BackgroundAgentError):
    """Raised when a run execution fails."""
