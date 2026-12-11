"""Fictional providers for the test suite."""

from copy import deepcopy

from twinhospital.linked.json_boundary import POLICY as JSON_POLICY
from twinhospital.linked.provider_content import POLICY as CONTENT_POLICY
from twinhospital.linked.provider_profile import PROTOCOL, VERSION


def profile():
    model_names = ["test-role-v1", "test-tool-a-v1", "test-tool-b-v1"]
    return {
        "api_protocol": PROTOCOL,
        "endpoint": "https://api.example.invalid/v1",
        "credential_scope": {"credential_id": "test-key-binding", "endpoint": "https://api.example.invalid/v1"},
        "role_model": model_names[0],
        "tool_models": dict(zip(["tool_a", "tool_b"], model_names[1:])),  # noqa: B905
        "pricing_cny_per_million_tokens": {m: [1.0, 2.0] for m in model_names},
        "pricing_evidence": "independent test fixture; not a vendor tariff",
        "max_attempts": 1,
        "generation_policy": {
            "version": VERSION,
            "response_parsing": deepcopy(JSON_POLICY),
            "provider_content_boundary": deepcopy(CONTENT_POLICY),
            "models": {
                m: {
                    "thinking": False,
                    "temperature": 0.2,
                    "max_completion_tokens": 256,
                    "completion_limit_field": "max_tokens",
                    "completion_limit_includes_reasoning": False,
                    "context_window_tokens": 32768,
                    "request_parameters": {},
                }
                for m in model_names
            },
        },
    }


class Response:
    status_code = 200

    def __init__(self, model):
        self.value = {
            "id": "chat-fixture",
            "object": "chat.completion",
            "created": 1,
            "model": model,
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": '{"ok":true}'}}
            ],
        }

    def json(self):
        return self.value


class HTTP:
    override_model: str | None

    def __init__(self):
        self.calls = []
        self.override_model = None

    def post(self, url, **kwargs):
        self.calls.append((url, deepcopy(kwargs)))
        return Response(self.override_model or kwargs["json"]["model"])
