import json

import httpx
import pytest

from applytrack.agent import ModelClient, ModelError, check_model
from applytrack.config import Settings


def config():
    return Settings(
        provider="deepseek",
        model="deepseek-flash",
        base_url="https://api.deepseek.com",
        api_key="synthetic-test-key",
    )


def install_transport(monkeypatch, handler):
    original = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: original(transport=httpx.MockTransport(handler), **kw))


def test_deepseek_non_thinking_tool_roundtrip(monkeypatch):
    calls = []

    def handler(request):
        payload = json.loads(request.content)
        calls.append(payload)
        assert str(request.url) == "https://api.deepseek.com/chat/completions"
        assert payload["thinking"] == {"type": "disabled"}
        assert payload["tool_choice"] == "required"
        assert "parallel_tool_calls" not in payload
        if len(calls) == 2:
            assert payload["messages"][-1]["role"] == "tool"
            assert payload["messages"][-1]["tool_call_id"] == "probe-call"
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "probe-call",
                                    "type": "function",
                                    "function": {
                                        "name": "echo_probe",
                                        "arguments": json.dumps({"value": f"applytrack-probe-{len(calls)}"}),
                                    },
                                }
                            ],
                        }
                    }
                ],
                "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            },
        )

    install_transport(monkeypatch, handler)
    out = check_model(config())
    assert out["ok"] and not out["mailbox_accessed"]
    assert out["usage"]["prompt_tokens"] == 20


@pytest.mark.parametrize("status,fragment", [(401, "MODEL_API_KEY"), (402, "balance"), (429, "Rate limited")])
def test_deepseek_errors_do_not_echo_secrets(monkeypatch, status, fragment):
    install_transport(monkeypatch, lambda req: httpx.Response(status, text="synthetic-test-key"))
    with pytest.raises(ModelError) as err:
        ModelClient(config()).next([{"role": "user", "content": "test"}], [])
    assert fragment in str(err.value)
    assert "synthetic-test-key" not in str(err.value)


def test_deepseek_rejects_multiple_tool_calls(monkeypatch):
    call = {"id": "1", "function": {"name": "echo_probe", "arguments": '{"value":"test"}'}}
    install_transport(
        monkeypatch,
        lambda req: httpx.Response(200, json={"choices": [{"message": {"tool_calls": [call, call]}}]}),
    )
    action, _, _, error = ModelClient(config()).next([], [])
    assert action is None and error
