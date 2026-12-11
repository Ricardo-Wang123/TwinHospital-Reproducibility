"""Provider migration tests use only independent fictional messages and mock HTTP."""

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from typing import Any, cast

import pytest

from twinhospital.linked.camel_provider import BudgetedCamelFactory
from twinhospital.linked.contracts import paper_conditions
from twinhospital.linked.json_boundary import POLICY as JSON_POLICY
from twinhospital.linked.provider import BudgetedTransport, BudgetLedger, DataPolicyError, ModelCallError
from twinhospital.linked.provider_content import POLICY as CONTENT_POLICY
from twinhospital.linked.provider_profile import PROTOCOL, VERSION, validate
from twinhospital.paths import CONFIG_DIR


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


class ProfileTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def setup_transport(self, cfg=None):
        cfg = cfg or profile()
        ledger = BudgetLedger(self.root / "fees.sqlite", None)
        http = HTTP()
        transport = BudgetedTransport(cfg, ledger, self.root / "calls", key="fictional-test-key", http_session=http)
        return cfg, ledger, http, transport

    @pytest.mark.camel
    def test_actual_camel_routes_fixed_roles_and_two_new_models(self):
        cfg, ledger, http, t = self.setup_transport()
        f = BudgetedCamelFactory(
            cfg,
            ledger,
            self.root / "calls",
            case_id="independent-fiction",
            data_kind="synthetic_independent",
            run_id="profile-test",
            transport=t,
        )
        for role, label in [
            ("patient", None),
            ("doctor", None),
            ("pharmacist", None),
            ("scribe", "tool_a"),
            ("rx_ai", "tool_b"),
        ]:
            self.assertEqual(
                f.session("test", role, label).respond({"instruction": "Return a JSON ok object"}), {"ok": True}
            )
        self.assertEqual(
            [r[1]["json"]["model"] for r in http.calls], ["test-role-v1"] * 3 + ["test-tool-a-v1", "test-tool-b-v1"]
        )
        with self.assertRaisesRegex(ValueError, "one AI tool model"):
            paper_conditions(model_families=cfg["tool_models"])
        self.assertAlmostEqual(ledger.summary()["accounted_upper_cny"], 0.0002)
        for url, kw in http.calls:
            self.assertEqual(url, "https://api.example.invalid/v1/chat/completions")
            self.assertTrue(kw["verify"])
            self.assertFalse(kw["allow_redirects"])
            self.assertEqual(kw["json"]["max_tokens"], 256)
            self.assertNotIn("thinking", kw["json"])
            self.assertNotIn("chat_template_kwargs", kw["json"])

    def test_generic_wire_preserves_declared_reasoning_parameter_and_omits_temperature(self):
        cfg = profile()
        setting = cfg["generation_policy"]["models"]["test-tool-a-v1"]
        setting.update(
            thinking=True,
            temperature=None,
            completion_limit_includes_reasoning=True,
            request_parameters={"enable_thinking": True},
        )
        cfg, ledger, http, t = self.setup_transport(cfg)
        t.complete([], model="test-tool-a-v1", case_id="fiction", role="scribe", data_kind="synthetic_independent")
        body = http.calls[0][1]["json"]
        self.assertTrue(body["enable_thinking"])
        self.assertNotIn("temperature", body)

    @pytest.mark.camel
    def test_single_tool_uses_the_same_model_in_every_assisted_workflow(self):
        cfg = profile()
        unused = cfg["tool_models"].pop("tool_b")
        del cfg["generation_policy"]["models"][unused]
        del cfg["pricing_cny_per_million_tokens"][unused]
        cfg, ledger, http, t = self.setup_transport(cfg)
        f = BudgetedCamelFactory(
            cfg,
            ledger,
            self.root / "calls",
            case_id="independent-fiction",
            data_kind="synthetic_independent",
            run_id="single-tool-test",
            transport=t,
        )
        for role, label in [
            ("patient", None),
            ("doctor", None),
            ("preconsult_ai", "tool_a"),
            ("rx_ai", "tool_a"),
            ("scribe", "tool_a"),
        ]:
            self.assertEqual(f.session("test", role, label).respond({"instruction": "Return JSON"}), {"ok": True})
        self.assertEqual([r[1]["json"]["model"] for r in http.calls], ["test-role-v1"] * 2 + ["test-tool-a-v1"] * 3)
        self.assertEqual(len(paper_conditions(model_families=cfg["tool_models"])), 9)
        with self.assertRaises(KeyError):
            f.session("test", "scribe", "tool_b")

    def test_profile_rejects_key_destination_drift_and_reserved_parameters(self):
        for field in ["endpoint", "request", "price", "role"]:
            cfg = profile()
            if field == "endpoint":
                cfg["endpoint"] = "https://different.example.invalid/v1"
            elif field == "request":
                cfg["generation_policy"]["models"][cfg["role_model"]]["request_parameters"] = {
                    "model": "silent-substitution"
                }
            elif field == "price":
                cfg["pricing_cny_per_million_tokens"][cfg["role_model"]] = [-1, 2]
            else:
                cfg["role_model"] = "unlisted"
            with self.assertRaises(ValueError):
                validate(cfg)

    def test_restricted_data_permission_is_not_transferred_to_a_new_provider(self):
        cfg, ledger, http, t = self.setup_transport()
        with self.assertRaises(DataPolicyError):
            t.complete([], model=cfg["role_model"], case_id="restricted", role="doctor", data_kind="mimic_derived")
        self.assertEqual(http.calls, [])
        self.assertEqual(ledger.summary()["requests"], 0)

    def test_transport_value_error_settles_reserved_budget(self):
        from unittest.mock import patch

        cfg, ledger, http, transport = self.setup_transport()
        with patch.object(http, "post", side_effect=ValueError("invalid action schema")) as post:
            with self.assertRaisesRegex(ValueError, "invalid action schema"):
                transport.complete(
                    [], model=cfg["role_model"], case_id="fiction", role="doctor", data_kind="synthetic_independent"
                )
        post.assert_called_once()
        summary = ledger.summary()
        self.assertEqual(summary["statuses"], {"unknown_charge": 1})
        self.assertEqual(summary["reserved_cny"], 0)
        self.assertGreater(summary["accounted_upper_cny"], 0)

    def test_model_mismatch_is_billed_and_retained_but_not_used(self):
        cfg, ledger, http, t = self.setup_transport()
        http.override_model = "different-server-model"
        with self.assertRaises(ModelCallError):
            t.complete([], model=cfg["role_model"], case_id="fiction", role="doctor", data_kind="synthetic_independent")
        self.assertEqual(len(http.calls), 1)
        self.assertGreater(ledger.summary()["accounted_upper_cny"], 0)
        record = json.loads(next((self.root / "calls").glob("*.json")).read_text())
        self.assertEqual(record["generation_contract_error"], "returned_model_differs_from_frozen_identity")

    def test_provider_rounding_margin_is_reserved_and_accounted(self):
        cfg = profile()
        cfg["request_rounding_margin_cny"] = 0.000015
        cfg, ledger, http, t = self.setup_transport(cfg)
        t.complete([], model=cfg["role_model"], case_id="fiction", role="doctor", data_kind="synthetic_independent")
        record = json.loads(next((self.root / "calls").glob("*.json")).read_text())
        self.assertAlmostEqual(record["reserved_upper_cny"], (1026 + 512) / 1e6 + 0.000015)
        self.assertAlmostEqual(ledger.summary()["accounted_upper_cny"], 0.000055)
        for bad in (-1, float("nan"), True):
            cfg["request_rounding_margin_cny"] = bad
            with self.assertRaises(ValueError):
                validate(cfg)

    def test_local_zero_fee_profile_keeps_accounting_and_requires_bound_loopback(self):
        cfg = profile()
        cfg["endpoint"] = "http://127.0.0.1:18888/v1"
        cfg["credential_scope"]["endpoint"] = cfg["endpoint"]
        cfg["pricing_cny_per_million_tokens"] = {m: [0, 0] for m in cfg["generation_policy"]["models"]}
        cfg, ledger, http, t = self.setup_transport(cfg)
        t.complete([], model=cfg["role_model"], case_id="fiction", role="doctor", data_kind="synthetic_independent")
        self.assertEqual(ledger.summary()["accounted_upper_cny"], 0)
        self.assertEqual(ledger.summary()["requests"], 1)
        cfg["endpoint"] = "http://remote.example.invalid/v1"
        cfg["credential_scope"]["endpoint"] = cfg["endpoint"]
        with self.assertRaises(ValueError):
            validate(cfg)

    def test_explicit_provider_recovery_requires_all_selected_models(self):
        cfg, ledger, http, t = self.setup_transport()
        ledger.reserve("frozen", 0.01, case_id="probe", role="provider_probe", model=cfg["role_model"])
        ledger.settle("frozen", amount=0, status="http_403")
        ledger.halt_provider("frozen", "ModelArts.81006")
        probes = {}
        for i, model in enumerate(cfg["generation_policy"]["models"]):
            ident = "healthy_" + str(i)
            ledger.reserve(
                ident, 0.1, case_id="provider_health_probe", role="provider_probe", model=model, health_probe=True
            )
            ledger.settle(ident, amount=0.01, status="completed")
            probes[model] = ident
        with self.assertRaisesRegex(ValueError, "every model selected"):
            ledger.recover_provider(
                recovery_id="partial",
                config_sha256="a" * 64,
                probes_by_model={cfg["role_model"]: probes[cfg["role_model"]]},
                evidence={"fixture": True},
                config=cfg,
            )
        before = ledger.summary()["accounted_upper_cny"]
        result = ledger.recover_provider(
            recovery_id="all_models",
            config_sha256="a" * 64,
            probes_by_model=probes,
            evidence={"fixture": True},
            config=cfg,
        )
        self.assertFalse(result["provider_unavailable"])
        self.assertEqual(result["accounted_upper_cny"], before)
        self.assertEqual(http.calls, [])

    def test_vllm_profile_and_transport_attach_per_action_json_schema_and_skip_probe(self):
        from unittest.mock import patch

        import requests

        from twinhospital.linked import vllm

        template = CONFIG_DIR / "provider.vllm.example.json"
        cfg = json.loads(template.read_text(encoding="utf-8"))
        validate(cfg)
        ledger = BudgetLedger(self.root / "vllm.sqlite", None)
        transport = BudgetedTransport(cfg, ledger, self.root / "vllm_calls", key="local-vllm-secret")
        self.assertIsInstance(transport.http, vllm.VLLMChat)
        self.assertFalse(transport.http.trust_env)

        captured = []

        def fake_post(session, url, *, json=None, headers=None, **kwargs):
            captured.append((url, deepcopy(json), deepcopy(headers)))
            reply = requests.Response()
            reply.status_code = 200
            content = (
                "OK"
                if cast(dict[str, Any], json)["messages"][-1]["content"] == "Return the word OK."
                else '{"action":"review_medication_names","decision":"approve","reason":"ok"}'
            )
            body = {
                "id": "vllm-1",
                "object": "chat.completion",
                "created": 1,
                "model": cast(dict[str, Any], json)["model"],
                "usage": {"prompt_tokens": 40, "completion_tokens": 12, "total_tokens": 52},
                "choices": [
                    {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}
                ],
            }
            reply._content = __import__("json").dumps(body).encode("utf-8")
            return reply

        with patch.object(requests.Session, "post", fake_post):
            obs = {"action": "review_medication_names"}
            value, _ = transport.complete(
                [{"role": "user", "content": json.dumps(obs)}],
                model=cfg["role_model"],
                case_id="fiction",
                role="pharmacist",
                data_kind="synthetic_independent",
            )
            self.assertEqual(value["vllm"]["response_format"], "json_schema")
            self.assertIn("response_schema_hash", value["vllm"])
            url, sent, headers = captured[-1]
            self.assertEqual(url, "http://127.0.0.1:8000/v1/chat/completions")
            self.assertEqual(headers["Authorization"], "Bearer local-vllm-secret")
            self.assertEqual(sent["chat_template_kwargs"], {"enable_thinking": False})
            self.assertEqual(sent["response_format"]["type"], "json_schema")
            self.assertEqual(sent["response_format"]["json_schema"]["name"], "th_review_medication_names")
            self.assertTrue(sent["response_format"]["json_schema"]["strict"])
            self.assertEqual(
                sent["response_format"]["json_schema"]["schema"],
                cast(dict[str, Any], vllm.response_format([{"role": "user", "content": json.dumps(obs)}])),
            )

            # Nonclinical health probe must not attach response_format.
            probe_cfg = {**cfg, "max_attempts": 1}
            probe_transport = BudgetedTransport(probe_cfg, ledger, self.root / "vllm_probe", key="local-vllm-secret")
            probe_value, _ = probe_transport.complete(
                [{"role": "user", "content": "Return the word OK."}],
                model=cfg["role_model"],
                case_id="provider_health_probe",
                role="provider_probe",
                data_kind="synthetic_independent",
                provider_probe=True,
            )
            self.assertEqual(probe_value["vllm"]["response_format"], "none")
            self.assertNotIn("response_format", captured[-1][1])

        # Non-loopback endpoints and unsupported local_runtime values are rejected.
        with self.assertRaises(ValueError):
            vllm.VLLMChat("https://remote.example.invalid/v1", cfg["generation_policy"]["models"])
        bad = {**cfg, "local_runtime": "unknown_runtime"}
        with self.assertRaises(ValueError):
            BudgetedTransport(bad, ledger, self.root / "bad", key="k")

    def test_vllm_chat_drops_unique_items_that_vllm_grammars_reject(self):
        from unittest.mock import patch

        import requests

        from twinhospital.linked import vllm
        from twinhospital.linked.contracts import digest

        chat = vllm.VLLMChat("http://127.0.0.1:8000/v1", {"local-model": {"context_window_tokens": 4096}})
        observation = {"action": "answer", "patient_memory": {"patient_facts": [{"fact_id": "F1"}, {"fact_id": "F2"}]}}
        messages = [{"role": "user", "content": json.dumps(observation)}]
        sent = []

        def fake_post(session, url, *, json=None, headers=None, **kwargs):
            sent.append(deepcopy(json))
            reply = requests.Response()
            reply.status_code = 200
            reply._content = (
                __import__("json")
                .dumps(
                    {
                        "usage": {"prompt_tokens": 30, "completion_tokens": 10, "total_tokens": 40},
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {
                                    "role": "assistant",
                                    "content": '{"action":"answer","expressed_fact_ids":["F1"],"unanswered":false}',
                                },
                            }
                        ],
                    }
                )
                .encode("utf-8")
            )
            return reply

        with patch.object(requests.Session, "post", fake_post):
            reply = chat.post(
                "http://127.0.0.1:8000/v1/chat/completions",
                json={"model": "local-model", "messages": messages, "max_tokens": 64},
            )
        intended = cast(dict[str, Any], vllm.response_format(messages))
        decoded = sent[-1]["response_format"]["json_schema"]["schema"]
        self.assertTrue(intended["properties"]["expressed_fact_ids"]["uniqueItems"])
        self.assertEqual(
            decoded["properties"]["expressed_fact_ids"],
            {"type": "array", "items": {"enum": ["F1", "F2"]}, "maxItems": 2},
        )
        self.assertNotIn("uniqueItems", json.dumps(decoded))
        # The recorded hash identifies the schema the decoder actually received.
        self.assertEqual(reply.json()["vllm"]["response_schema_hash"], digest(decoded))


if __name__ == "__main__":
    unittest.main()
