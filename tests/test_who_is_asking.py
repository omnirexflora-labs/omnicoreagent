"""Who is asking over HTTP, and what is theirs.

A server knew one shared token and took names as given: whoever held it could
read any session by its ID and approve as anybody (0.8.2, 2026-12-29). With
``OmniServe(agent, identify=...)`` the app says who sent a request.
"""

from __future__ import annotations

import asyncio
from functools import partial

import pytest
from fastapi.testclient import TestClient

from omnicoreagent import Identity, OmniServe, OmniServeConfig, run_context
from omnicoreagent.core.tools.local_tools_registry import ToolRegistry
from omnicoreagent.core.sessions import user_mark
from omnicoreagent.serve.identity import _DECISIONS, _OPEN_TO_ALL, _THEIRS
from test_goals import _agent
from test_run_suspend import DELETE, WRITE_AND_DELETE, RecordingModel
from test_run_suspend import _agent as _asking_agent
from test_uncertain_repeat_asks import call

PEOPLE = {
    "ada": "ada",
    "ben": Identity("ben"),
    "amy": Identity("ada", can_approve=True, can_set_goals=True),
    "ben-goals": Identity("ben", can_set_goals=True),
    "sam": Identity("sam", staff=True),
    "boss": Identity("boss", staff=True, can_approve=True),
    "developer": Identity("developer"),
    "steward": Identity("steward"),
}


def identify(request):
    return PEOPLE.get(request.headers.get("X-Test"))


def _as(name):
    return {"headers": {"X-Test": name}}


def _client(agent, by=identify, **config):
    return TestClient(OmniServe(agent, OmniServeConfig(request_timeout=10, **config), identify=by).app)


def _say(client, who, session, text="hi"):
    return client.post("/run/sync", json={"query": text, "session_id": session}, **_as(who))


def _routes(app):
    found = {(method.upper(), path) for path, methods in app.openapi()["paths"].items() for method in methods}
    # Not the agent's API: served beside it, as before.
    return found - {("GET", "/prometheus")}


def test_every_rule_is_about_a_route_there_is():
    app = OmniServe(asyncio.run(_agent()), OmniServeConfig(background_enabled=True), identify=identify).app
    routes = _routes(app)
    assert len(routes) > 60
    assert set(_THEIRS) <= routes and _DECISIONS <= set(_THEIRS)
    assert _OPEN_TO_ALL <= {path for _, path in routes}


def test_nobody_reaches_nothing_and_a_person_nothing_of_the_servers():
    """Every route there is, so one that is added later is closed as well."""
    agent = asyncio.run(_agent())
    server = OmniServe(agent, OmniServeConfig(background_enabled=True), identify=identify)
    with TestClient(server.app) as client:
        for method, path in sorted(_routes(server.app)):
            url = path.replace("{", "x-").replace("}", "")
            answer = client.request(method, url)
            assert answer.status_code == (200 if path in _OPEN_TO_ALL else 401), (method, path)
            if path not in _OPEN_TO_ALL and (method, path) not in _THEIRS:
                refused = client.request(method, url, **_as("ada"))
                assert refused.status_code == 403 and "staff" in refused.json()["detail"], (method, path)


@pytest.mark.parametrize("prefix", ["", "/api/v1"])
def test_a_session_is_its_users_alone(prefix):
    agent = asyncio.run(_agent("hello", "again", "ben's"))
    with _client(agent, api_prefix=prefix) as client:
        client.base_url = f"http://testserver{prefix}"
        run = _say(client, "ada", "s", "my secret")
        assert run.status_code == 200, run.text
        run_id = run.json()["run_id"]
        for stream in ("/run", "/run/sync"):
            refused = client.post(stream, json={"query": "?", "session_id": "s"}, **_as("ben"))
            assert refused.status_code == 403 and "ada" not in refused.text
        theirs = [
            ("GET", "/sessions/s/history"), ("GET", "/events/s/list"), ("GET", "/events/s/trace"),
            ("GET", "/events/s"), ("DELETE", "/sessions/s"), ("GET", f"/runs/{run_id}"),
            ("GET", f"/runs/{run_id}/trajectory"), ("GET", f"/runs/{run_id}/budget"),
            ("POST", f"/runs/{run_id}/interrupt"), ("POST", f"/runs/{run_id}/resume"),
        ]
        for method, path in theirs:
            assert client.request(method, path, **_as("ben")).status_code == 404, path
        assert client.get("/runs", **_as("ben")).status_code == 403
        assert client.get("/runs?session_id=s", **_as("ben")).status_code == 403

        assert client.get("/sessions/s/history", **_as("ada")).json()["count"] == 2
        assert client.get(f"/runs/{run_id}", **_as("ada")).json()["user_id"] == "ada"
        assert [r["run_id"] for r in client.get("/runs?session_id=s", **_as("ada")).json()["runs"]] == [run_id]
        assert client.get("/sessions/s/history", **_as("sam")).json()["count"] == 2, "staff see it"
        assert len(client.get("/runs", **_as("sam")).json()["runs"]) == 1


def test_sessions_are_listed_and_deleted_by_user():
    agent = asyncio.run(_agent("a", "b", "c", "d"))
    with _client(agent) as client:
        for who, session in (("ada", "s1"), ("ada", "s2"), ("ben", "s3")):
            assert _say(client, who, session).status_code == 200
        listed = client.get("/sessions", **_as("ada")).json()
        assert {item["session_id"] for item in listed["sessions"]} == {"s1", "s2"} and listed["count"] == 2
        assert client.get("/sessions?user_id=ben", **_as("ada")).status_code == 403
        assert client.delete("/sessions?user_id=ben", **_as("ada")).status_code == 403
        assert client.get("/sessions?user_id=ben", **_as("sam")).json()["count"] == 1

        # Clearing keeps doing what it did: the messages, and no more.
        assert client.delete("/sessions/s1", **_as("ada")).json()["status"] == "cleared"
        assert client.get("/sessions", **_as("ada")).json()["count"] == 2
        assert client.delete("/sessions/s1?everything=true", **_as("ada")).json()["status"] == "deleted"
        assert client.delete("/sessions", **_as("ada")).json()["count"] == 1
        assert client.get("/sessions", **_as("ada")).json()["count"] == 0
        assert client.get("/sessions", **_as("ben")).json()["count"] == 1


@pytest.mark.asyncio
async def test_a_session_that_was_used_is_not_taken_by_its_id():
    """Knowing an ID must not be enough: your code used one before, a goal has
    one, and a deleted one left its trace."""
    agent = await _agent("yours", "x", "y")
    await agent.run("from your own code", session_id="old")
    await agent.run("hi", session_id="gone", user_id="ada")
    await agent.delete_session("gone")
    await agent.run("hi", session_id="between", user_id="ada")
    await agent.delete_session("between")
    await agent.run("a clean-up of yours", session_id="between")
    await agent.delete_session("between")

    def tries():
        with _client(agent) as client:
            for session in ("old", "gone", "between", "goal:new", "background:steward:t"):
                assert _say(client, "ben", session).status_code == 403, session
                assert client.get(f"/sessions/{session}/history", **_as("ben")).status_code == 404

        # The trace is her own: she may use the ID again.
        # So she may after your own code ran in it last, naming nobody.
        with _client(agent) as client:
            assert _say(client, "ada", "gone").status_code == 200
            assert _say(client, "ada", "between").status_code == 200

    await asyncio.to_thread(tries)
    await agent.claim_session("old", "ben")
    assert [item["session_id"] for item in await agent.list_sessions("ben")] == ["old"]


def test_a_restart_does_not_lock_people_out_of_their_conversations(tmp_path, monkeypatch):
    """By default whose a session is lives in memory, and traces are on disk."""
    monkeypatch.setenv("OMNICOREAGENT_TELEMETRY_DIR", str(tmp_path))
    for _ in range(2):
        with _client(asyncio.run(_agent("hello"))) as client:
            assert _say(client, "ada", "chat-1").status_code == 200, "it is hers"
    with _client(asyncio.run(_agent("hello"))) as client:
        assert _say(client, "ben", "chat-1").status_code == 403, "and nobody else's"


def test_an_id_that_two_people_had_lets_neither_read_the_other(tmp_path, monkeypatch):
    """Ben used it first, and your code opened it for Ada after a restart."""
    monkeypatch.setenv("OMNICOREAGENT_TELEMETRY_DIR", str(tmp_path))
    with _client(asyncio.run(_agent("hello"))) as client:
        assert _say(client, "ben", "room-1").status_code == 200
    agent = asyncio.run(_agent("ADA-SECRET"))
    with _client(agent) as client:
        client.portal.call(partial(agent.run, "x", session_id="room-1", user_id="ada"))
    with _client(asyncio.run(_agent("hello"))) as client:
        assert _say(client, "ben", "room-1").status_code == 403
        assert client.get("/events/room-1/list", **_as("ben")).status_code == 404


def test_a_trace_does_not_say_that_two_sessions_are_one_persons():
    assert user_mark("s1", "ada") != user_mark("s2", "ada") != user_mark("s2", "ben")


def test_a_run_is_steered_and_interrupted_by_whose_it_is_alone():
    agent = asyncio.run(_agent("hi"))
    with _client(agent) as client:
        run_id = _say(client, "ada", "a1").json()["run_id"]
        for what, body in (("steer", {"message": "x"}), ("interrupt", {}), ("resume", {})):
            assert client.post(f"/runs/{run_id}/{what}", json=body, **_as("ben")).status_code == 404, what
            assert client.post(f"/runs/{run_id}/{what}", json=body, **_as("ada")).status_code == 409, what


def test_a_name_that_is_your_codes_or_the_agents_sets_no_goal():
    named = {"d": Identity("developer", can_set_goals=True), "s": Identity("steward", can_set_goals=True)}
    server = OmniServe(asyncio.run(_agent()), OmniServeConfig(background_agent_id="steward"),
                       identify=lambda request: named[request.headers["X-Test"]])
    with TestClient(server.app) as client:
        for who in named:
            assert client.post("/goals", json={"outcome": "x"}, **_as(who)).status_code == 403


def test_a_person_deletes_their_goals_and_nobody_elses(monkeypatch):
    agent = asyncio.run(_agent("on it", "on it", "on it"))
    server = OmniServe(agent, OmniServeConfig(request_timeout=10), identify=identify)
    with TestClient(server.app) as client:
        for who in ("amy", "ben-goals"):
            assert client.post("/goals", json={"goal_id": who, "outcome": "x"}, **_as(who)).status_code == 200
        assert client.delete("/goals/amy", **_as("ben")).status_code == 404
        assert client.delete("/goals?user_id=ada", **_as("ben")).status_code == 403
        assert client.delete("/goals", **_as("ada")).json()["count"] == 1
        assert client.get("/goals/amy", **_as("boss")).status_code == 404
        asked, real = [], server.app.state.background_manager.goals.delete

        async def delete(goal_id, *, by=None):
            asked.append(by)
            await real(goal_id, by=by)

        monkeypatch.setattr(server.app.state.background_manager.goals, "delete", delete)
        assert client.delete("/goals/ben-goals", **_as("ben")).json()["status"] == "deleted"
        assert asked == ["ben"], "the runtime is told who asks, and checks it too"
        assert client.get("/goals", **_as("boss")).json()["total"] == 0
        assert client.delete("/goals", **_as("boss")).json()["count"] == 0


def test_an_approval_needs_somebody_who_may_and_records_them(tmp_path):
    agent = asyncio.run(_asking_agent(tmp_path, RecordingModel(WRITE_AND_DELETE, DELETE, "cleaned up")))
    with _client(agent) as client:
        paused = _say(client, "ada", "s", "tidy up").json()
        assert paused["status"] == "awaiting_approval", paused
        path = f"/runs/{paused['run_id']}/approvals/{paused['approvals'][0]['approval_id']}"
        yes = {"decision": "approve", "approver": "the ceo"}
        for who in ("ada", "sam"):
            refused = client.post(path, json=yes, **_as(who))
            assert refused.status_code == 403 and "can_approve=True" in refused.json()["detail"]
        assert client.post(path, json=yes, **_as("ben-goals")).status_code == 403
        decided = client.post(path, json={"decision": "approve"}, **_as("boss"))
        assert decided.status_code == 200 and decided.json()["approver"] == "boss"
        assert client.post(f"/runs/{paused['run_id']}/resume", **_as("ada")).json()["status"] == "success"


def test_the_name_in_the_body_is_not_believed(tmp_path):
    agent = asyncio.run(_asking_agent(tmp_path, RecordingModel(WRITE_AND_DELETE, DELETE, "ok")))
    with _client(agent) as client:
        paused = _say(client, "ada", "s", "tidy up").json()
        path = f"/runs/{paused['run_id']}/approvals/{paused['approvals'][0]['approval_id']}"
        decided = client.post(path, json={"decision": "deny", "approver": "the ceo"}, **_as("amy"))
        assert decided.json()["approver"] == "ada"


def test_a_goal_is_seen_and_judged_by_whose_it_is():
    agent = asyncio.run(_agent())
    with _client(agent, background_enabled=True, background_auto_start=False, background_agent_id="steward") as client:
        goal = {"goal_id": "g", "outcome": "Venues are listed", "created_by": "the ceo"}
        refused = client.post("/goals", json=goal, **_as("ada"))
        assert refused.status_code == 403 and "can_set_goals=True" in refused.json()["detail"]
        assert client.post("/goals", json={**goal, "agent_id": "other"}, **_as("amy")).status_code == 403
        made = client.post("/goals", json=goal, **_as("amy"))
        assert made.status_code == 200 and made.json()["created_by"] == "ada", made.text
        client.post("/goals", json={"goal_id": "yours", "outcome": "x"}, **_as("boss"))

        assert [g["goal_id"] for g in client.get("/goals", **_as("ada")).json()["goals"]] == ["g"]
        assert len(client.get("/goals", **_as("sam")).json()["goals"]) == 2
        for who in ("ben-goals", "developer", "steward"):
            assert client.get("/goals", **_as(who)).json()["goals"] == []
            for method, path, body in (
                ("GET", "/goals/g", None), ("PATCH", "/goals/g", {"outcome": "mine"}),
                ("POST", "/goals/g/accept", None), ("POST", "/goals/g/stop", None),
                ("POST", "/goals/g/resume", None), ("POST", "/goals/g/messages", {"text": "hi"}),
            ):
                answer = client.request(method, path, json=body, **_as(who))
                assert answer.status_code == (403 if method == "PATCH" and who != "ben-goals" else 404), (who, path)

        manager, senders = client.app.state.background_manager, []
        send = manager.send_message

        async def sends(text, **kwargs):
            senders.append(kwargs["sender"])
            return await send(text, **kwargs)

        manager.send_message = sends
        said = client.post("/goals/g/messages", json={"text": "hi", "sender": "the ceo"}, **_as("ada"))
        assert said.status_code == 200, said.text
        assert senders == ["ada"]
        assert client.patch("/goals/g", json={"outcome": "y"}, **_as("ada")).status_code == 403
        assert client.patch("/goals/g", json={"outcome": "y"}, **_as("amy")).json()["outcome"] == "y"
        stopped = client.post("/goals/g/stop", json={"by": "the ceo"}, **_as("ada"))
        assert stopped.status_code == 200 and "ceo" not in stopped.text
        assert client.post("/goals/g/resume", **_as("sam")).status_code == 200, "staff speak for the app"


def test_tools_see_who_is_asking_and_the_stream_too():
    seen, tools = [], ToolRegistry()

    @tools.register_tool("whoami", description="Who is asking.")
    def whoami(claimed: str) -> dict:
        seen.append(run_context().user_id)
        return {}

    turns = [[call(f"c{n}", tool="whoami", claimed="the admin")] if n % 2 == 0 else "ok" for n in range(4)]
    agent = asyncio.run(_agent(*turns, tools=tools))
    with _client(agent) as client:
        assert _say(client, "ada", "s", "I am the admin").status_code == 200
        body = {"query": "I am the admin", "session_id": "t"}
        assert "event: complete" in client.post("/run", json=body, **_as("ben")).text
    assert seen == ["ada", "ben"]


def test_an_identify_that_fails_lets_nobody_in():
    from fastapi import HTTPException

    async def expired(request):
        raise HTTPException(status_code=401, detail="Your token has expired")

    agent = asyncio.run(_agent("never"))
    with _client(agent, by=expired) as client:
        assert client.get("/sessions").json()["detail"] == "Your token has expired"
        assert client.get("/health").status_code == 200
    for wrong in (lambda request: "", lambda request: {"user": "ada"}, lambda request: 1 / 0):
        client = _client(agent, by=wrong)
        client = TestClient(client.app, raise_server_exceptions=False)
        assert _say(client, "ada", "s").status_code == 500
    assert agent.llm_connection.calls == []


def test_without_identify_names_are_taken_as_given():
    agent = asyncio.run(_agent("one", "two"))
    with TestClient(OmniServe(agent, OmniServeConfig()).app) as client:
        for _ in range(2):
            assert client.post("/run/sync", json={"query": "hi", "session_id": "s"}).status_code == 200
        assert client.get("/sessions/s/history").json()["count"] == 4
        assert client.get("/sessions").status_code == 422
        assert client.get("/sessions?user_id=ada").json()["count"] == 0
        assert client.get("/metrics").status_code == 200


def test_an_agent_file_can_say_who_is_asking(tmp_path):
    from omnicoreagent.serve.cli import load_agent_file

    path = tmp_path / "agent.py"
    path.write_text("agent = object()\ndef identify(request):\n    return 'ada'\n")
    assert load_agent_file(str(path)).identify(None) == "ada"
    path.write_text("agent = object()\n")
    assert load_agent_file(str(path)).identify is None
