import json

import httpx
import pytest
from conftest import mail, proposal

from applytrack.agent import ModelError, run_agent
from applytrack.config import Settings
from applytrack.outlook import OutlookConnector, OutlookError, plain
from applytrack.schemas import Action


class FakeModel:
    """Test-only model double; not a live-model accuracy evaluation."""

    def __init__(self, responses):
        self.responses = iter(responses)
        self.observations = []

    def next(self, messages, tools, timeout=None):
        self.observations.append(messages)
        name, args = next(self.responses)
        if name == "error":
            raise ModelError("Provider unavailable")
        action = Action(name=name, arguments=args, call_id="test")
        return (
            action,
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "test",
                        "type": "function",
                        "function": {"name": name, "arguments": json.dumps(args)},
                    }
                ],
            },
            {},
            None,
        )


def test_loop_passes_observations_and_verifies(store):
    body = "Aster received your application for Backend Engineer, R-11."
    key, _ = mail(store, body)
    client = FakeModel([("find_applications", {"company": "Aster"}), ("propose_update", proposal(key, body))])
    out = run_agent(store, key, Settings(model="test-double"), client=client)
    assert out["status"] == "applied"
    assert json.loads(client.observations[1][-1]["content"])["code"] == "candidates"
    assert len(store.traces(out["run_id"])) == 2


def test_budget_persists_review(store):
    key, _ = mail(store, "Needs more context")
    client = FakeModel([("read_thread", {})])
    out = run_agent(store, key, Settings(model="test-double", max_steps=1), client=client)
    assert out["status"] == "needs_review"
    assert len(store.objects("reviews")) == 1


def test_provider_failure_is_not_success(store):
    key, _ = mail(store, "Needs more context")
    out = run_agent(store, key, Settings(model="test-double"), client=FakeModel([("error", {})]))
    assert out["status"] == "retryable_error"
    assert not store.objects("applications")


class FakeAuth:
    def token(self, **kwargs):
        return "test-token"

    def mailbox_id(self):
        return "outlook-test"


def graph_email():
    return {
        "id": "immutable-1",
        "conversationId": "thread-1",
        "from": {"emailAddress": {"address": "hr@example.test"}},
        "subject": "Update",
        "body": {"contentType": "html", "content": "<p>Application received</p>"},
        "receivedDateTime": "2026-12-01T12:00:00Z",
        "sentDateTime": "2026-12-01T11:00:00Z",
    }


def test_pagination_cursor_and_dedup(store):
    calls = []

    def handler(request):
        calls.append(request)
        assert "ImmutableId" in request.headers["Prefer"]
        if "page=2" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "value": [graph_email()],
                    "@odata.deltaLink": "https://graph.microsoft.com/v1.0/delta?token=done",
                },
            )
        if "token=done" in str(request.url):
            return httpx.Response(200, json={"value": [graph_email()], "@odata.deltaLink": str(request.url)})
        return httpx.Response(
            200,
            json={
                "value": [graph_email()],
                "@odata.nextLink": "https://graph.microsoft.com/v1.0/delta?page=2",
            },
        )

    connector = OutlookConnector(FakeAuth(), transport=httpx.MockTransport(handler))
    report = connector.sync(store, ["inbox"], "2026-11-01T00:00:00Z")
    assert report["added"] == 1
    assert len(calls) == 2
    assert connector.sync(store, ["inbox"], "2026-11-01T00:00:00Z")["added"] == 0
    assert len(store.emails()) == 1
    assert "token=done" in store.objects("cursors")[0]["url"]


def test_rate_limit_and_denied_scope():
    requests = []
    sleeps = []

    def handler(req):
        requests.append(req)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "1"})
        return httpx.Response(403)

    connector = OutlookConnector(FakeAuth(), transport=httpx.MockTransport(handler), sleep=sleeps.append)
    with pytest.raises(OutlookError, match="Tenant denied"):
        connector.get("https://graph.microsoft.com/v1.0/me/messages")
    assert sleeps == [1]


def test_cursor_not_advanced_on_incomplete_response(store):
    connector = OutlookConnector(
        FakeAuth(),
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"value": [graph_email()]})),
    )
    with pytest.raises(OutlookError, match="omitted"):
        connector.sync(store, ["inbox"], "2026-11-01T00:00:00Z")
    assert not store.objects("cursors")
    assert not store.emails()


def test_pagination_url_cannot_exfiltrate_token():
    connector = OutlookConnector(FakeAuth())
    with pytest.raises(OutlookError, match="Refusing"):
        connector.get("https://evil.example/v1.0/me/messages")


def test_html_sanitization():
    assert (
        plain({"contentType": "html", "content": "<p>Hello &amp; welcome</p><script>bad()</script>"})
        == "Hello & welcome"
    )
