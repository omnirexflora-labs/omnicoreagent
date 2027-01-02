"""Ask the OmniServe server in this container how it is.

``python -m omnicoreagent._healthcheck /health`` exits 0 when the server answers,
and with ``/ready`` only when it says it can take work. A container's HEALTHCHECK
runs it. It needs nothing but Python, so an image needs no
curl, and no step that downloads Debian's package lists. It lives outside
``serve`` because it runs every few seconds for good: importing the server took
over a second of CPU each time.
"""

import json
import os
import sys
import urllib.request


def healthy(path: str, timeout: float = 4) -> bool:
    port = os.environ.get("OMNICOREAGENT_SERVE_PORT") or "8000"
    prefix = (os.environ.get("OMNICOREAGENT_SERVE_API_PREFIX") or "").strip().strip("/")
    url = f"http://127.0.0.1:{port}{'/' + prefix if prefix else ''}{path}"
    # No proxy: HTTP_PROXY is for the world outside, and this is the same machine.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(url, timeout=timeout) as answer:
            return json.load(answer).get("ready", True) is True
    except (OSError, ValueError):
        return False


if __name__ == "__main__":
    sys.exit(0 if healthy(sys.argv[1] if len(sys.argv) > 1 else "/ready") else 1)
