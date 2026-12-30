import httpx
import pytest

from sandbox_runners import github
from sandbox_runners.github import API, REGISTER_RETRY_DELAYS, GitHubApp

JIT = "/repos/acme/app/actions/runners/generate-jitconfig"
CREATED = (201, {"runner": {"id": 5}, "encoded_jit_config": "cfg"})


@pytest.fixture
def sleeps(monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(github.asyncio, "sleep", sleep)
    return waits


def make_app(monkeypatch, register, runners=(), token=()):
    """A GitHubApp whose registration and token calls give these replies in order."""
    calls = []
    register, token = list(register), list(token)

    def handler(request):
        path = request.url.path
        calls.append((request.method, path))
        if path.endswith("/access_tokens"):
            reply = token.pop(0) if token else 201
            body = {"token": "t", "expires_at": "2099-01-01T00:00:00Z"}
            return httpx.Response(reply, json=body)
        if path == JIT:
            reply = register.pop(0)
            if isinstance(reply, Exception):
                raise reply
            status, body = reply if isinstance(reply, tuple) else (reply, {})
            return httpx.Response(status, json=body)
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={"runners": list(runners)})

    http = httpx.AsyncClient(base_url=API, transport=httpx.MockTransport(handler))
    app = GitHubApp("1", "key", http)
    monkeypatch.setattr(app, "_app_jwt", lambda: "jwt")
    return app, calls


def register(app):
    return app.generate_jitconfig(7, "acme/app", "gha-7-42-1000", ["render-sandbox"])


@pytest.mark.parametrize("error", [500, 502, 503, 504, httpx.ConnectError("x")])
async def test_registration_retries_temporary_errors(monkeypatch, sleeps, error):
    app, calls = make_app(monkeypatch, [error, error, CREATED])
    assert await register(app) == (5, "cfg")
    assert calls.count(("POST", JIT)) == 3
    assert sleeps == list(REGISTER_RETRY_DELAYS[:2])


async def test_registration_retries_a_failed_token_request(monkeypatch, sleeps):
    app, _ = make_app(monkeypatch, [CREATED], token=[503])
    assert await register(app) == (5, "cfg")
    assert len(sleeps) == 1


async def test_registration_gives_up_after_the_last_delay(monkeypatch, sleeps):
    app, calls = make_app(monkeypatch, [503] * 10)
    with pytest.raises(httpx.HTTPStatusError):
        await register(app)
    assert calls.count(("POST", JIT)) == len(REGISTER_RETRY_DELAYS) + 1
    assert sleeps == list(REGISTER_RETRY_DELAYS)


@pytest.mark.parametrize("status", [401, 403, 404, 409, 422])
async def test_registration_does_not_retry_other_errors(monkeypatch, sleeps, status):
    app, calls = make_app(monkeypatch, [status])
    with pytest.raises(httpx.HTTPStatusError):
        await register(app)
    assert calls.count(("POST", JIT)) == 1
    assert not any(method == "DELETE" for method, _ in calls)
    assert sleeps == []


async def test_registration_replaces_a_runner_whose_reply_was_lost(monkeypatch, sleeps):
    lost = {"id": 4, "name": "gha-7-42-1000", "status": "offline", "busy": False}
    app, calls = make_app(monkeypatch, [502, 409, CREATED], runners=[lost])
    assert await register(app) == (5, "cfg")
    assert ("DELETE", "/repos/acme/app/actions/runners/4") in calls


async def test_registration_keeps_a_conflicting_runner_that_is_in_use(monkeypatch, sleeps):
    used = {"id": 4, "name": "gha-7-42-1000", "status": "online", "busy": True}
    app, calls = make_app(monkeypatch, [502, 409, 409], runners=[used])
    with pytest.raises(httpx.HTTPStatusError):
        await register(app)
    assert not any(method == "DELETE" for method, _ in calls)
