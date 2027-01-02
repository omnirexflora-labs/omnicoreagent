import json
import uuid
from datetime import datetime, timezone


def normalize_content(content: object) -> str:
    """Ensure memory content is stored as a string."""
    if isinstance(content, str):
        return content
    try:
        return json.dumps(content, ensure_ascii=False)
    except Exception:
        return str(content)


def normalize_metadata(obj):
    if isinstance(obj, dict):
        return {key: normalize_metadata(value) for key, value in obj.items()}
    if isinstance(obj, list):
        return [normalize_metadata(item) for item in obj]
    if isinstance(obj, uuid.UUID):
        return str(obj)
    return obj


def utc_now_str() -> str:
    return datetime.now(timezone.utc).isoformat()


_DRIVER_LOST_SERVER = {
    "redis": {"ConnectionError", "TimeoutError", "BusyLoadingError"},
    "pymongo": {"AutoReconnect", "NetworkTimeout", "ServerSelectionTimeoutError", "NotPrimaryError"},
}


def store_out_of_reach(error: BaseException | None) -> bool:
    """Whether an error says that the store's server could not be reached, or
    was lost in the middle, and not that it refused what it was asked."""
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        if getattr(error, "no_connection_was_made", False) or getattr(error, "connection_invalidated", False):
            return True
        kind = type(error)
        if kind.__name__ in _DRIVER_LOST_SERVER.get(kind.__module__.split(".")[0], ()):
            return True
        error = error.__cause__ or error.__context__
    return False
