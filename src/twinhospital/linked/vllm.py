"""Local vLLM transport and JSON schemas for the ED visit."""

import json
from json import dumps
from typing import Any
from urllib.parse import urlsplit

import requests

from twinhospital.linked import emergency
from twinhospital.linked.contracts import digest
from twinhospital.linked.emergency import SOAP_DESIGNS
from twinhospital.linked.response_contracts import (
    CONTRACTS,
    DOCUMENTATION_ACTIONS,
    documentation_sequences,
    v3_output_limits,
)


def closed_object(fields: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": fields,
        "additionalProperties": False,
        "required": list(fields) if required is None else required,
    }


def formulary_lookup_format() -> dict[str, Any]:
    return closed_object(
        {
            "action": {"enum": ["search_formulary"]},
            "queries": {
                "type": "array",
                "items": {"type": "string", "minLength": 1, "maxLength": 120},
                "minItems": 1,
                "maxItems": 6,
            },
            "offset": {"type": "integer", "minimum": 0},
        },
        ["action", "queries"],
    )


def history_query_format(observation: dict[str, Any]) -> dict[str, Any]:
    fields = {
        "action": {"enum": ["read_history"]},
        "section": {"type": "string", "minLength": 1},
        "offset": {"type": "integer", "minimum": 0},
        "limit": {"type": "integer", "minimum": 1, "maximum": 20},
        "term": {"type": "string", "minLength": 1, "maxLength": 128},
        "encounter_key": {"type": "string"},
    }
    if sections := observation.get("available_chart_sections"):
        fields["section"] = {"enum": list(dict.fromkeys(sections))}
    required = ["action", "section", "offset", "limit"]
    if observation.get("ips_on_demand"):
        required.append("term")
    return closed_object(fields, required)


def documentation_content_format(action: str, references: dict[str, Any], correction: dict[str, Any]) -> dict[str, Any]:
    if correction.get("ed_note_sections_required"):
        section = {"type": "string", "minLength": 1, "maxLength": 3000}
        return closed_object(
            {"sections": closed_object(dict.fromkeys(emergency.NOTE_HEADINGS, section)), "source_sequences": references}
        )
    text: dict[str, Any] = {"type": "string"}
    if action in {"document", "finalize_note"}:
        text["maxLength"] = 12000
    return closed_object({"text": text, "source_sequences": references})


def soa_content_format(references: dict[str, Any], bounds: dict[str, Any] | None = None) -> dict[str, Any]:
    """emergency-v2 note drafts: itemized S and O lists and Assessment prose rendered by the application."""
    from twinhospital.linked.soap_visit import OBJECTIVE, SUBJECTIVE

    item = {"type": "string", "minLength": 1, "maxLength": 400}
    items = {"type": "array", "items": item, "minItems": 1, "maxItems": 40}
    sections = closed_object(
        {
            "Subjective": closed_object(dict.fromkeys(SUBJECTIVE, items)),
            "Objective": closed_object(dict.fromkeys(OBJECTIVE, items)),
            "Assessment": {"type": "string", "minLength": 1, "maxLength": 6000},
        }
    )
    if bounds:
        properties = sections["properties"]
        for block in ("Subjective", "Objective"):
            for heading in properties[block]["properties"]:
                cap = (
                    bounds["items_in_results"]
                    if block == "Objective" and heading == "Results"
                    else bounds["items_per_heading"]
                )
                properties[block]["properties"][heading] = {
                    **items,
                    "maxItems": cap,
                    "items": {**item, "maxLength": bounds["characters_per_item"]},
                }
        properties["Assessment"]["maxLength"] = bounds["assessment_characters"]
        references = {
            **references,
            "maxItems": min(references.get("maxItems", bounds["source_sequences"]), bounds["source_sequences"]),
        }
    return closed_object({"sections": sections, "source_sequences": references})


def chart_receipt_format(observation: dict[str, Any]) -> dict[str, Any] | str:
    quotes = []
    for table in observation["tables"]:
        for row in emergency.table_records(table):
            for value in emergency.review_source_fields(row).values():
                if type(value) in (str, int, float):
                    quote = " ".join(str(value).split())[:160].rstrip()
                    if any(char.isalnum() for char in quote):
                        quotes.append(quote)
    previous = (observation.get("previous_reading_receipt") or {}).get("evidence_quote")
    if previous:
        quotes.append(previous)
    if observation.get("required_evidence_section"):
        quotes = list(emergency.review_source_values(observation))
    if not quotes:
        return "json"
    fields = {
        "action": {"enum": ["chart_page_reviewed"]},
        "page_number": {"enum": [observation["page_number"]]},
        "findings": {"type": "string"},
        "evidence_quote": {"enum": list(dict.fromkeys(quotes))},
    }
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def response_format(messages: list[dict[str, Any]]) -> dict[str, Any] | str:
    user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
    if not user.startswith("{"):
        return "json"
    observation = json.loads(user)
    action = observation.get("action")
    correction = observation.get("schema_correction", {})
    if action == "answer" and "patient_facts" in observation.get("patient_memory", {}):
        ids = list(dict.fromkeys(fact["fact_id"] for fact in observation["patient_memory"]["patient_facts"]))
        facts = (
            {"type": "array", "items": {"enum": ids}, "uniqueItems": True, "maxItems": len(ids)}
            if ids
            else {"const": []}
        )
        return closed_object(
            {
                "action": {"enum": ["answer"]},
                "expressed_fact_ids": facts,
                "unanswered": {"type": "boolean"} if ids else {"const": True},
            }
        )
    if observation.get("scenario_design") == emergency.DESIGN_V4:
        from twinhospital.linked import v4_responses

        if action in v4_responses.INSTRUCTIONS:
            return v4_responses.response_schema(observation)
    bounds = v3_output_limits(observation)
    if action == "review_medication_names":
        reason = {"type": "string", "minLength": 1}
        if bounds:
            reason["maxLength"] = bounds["reason_characters"]
        return closed_object(
            {"action": {"enum": [action]}, "decision": {"enum": ["approve", "return"]}, "reason": reason}
        )
    if action in {"propose_medication_names", "sign_medication_names"}:
        choices = [formulary_lookup_format()]
        if action == "sign_medication_names" and not observation.get("require_medication_name_decision"):
            if observation.get("available_chart_sections", True):
                choices.append(history_query_format({**observation, "ips_on_demand": True}))
            if "ask" in observation.get("allowed_response_actions", ["ask"]):
                choices.append(closed_object({"action": {"enum": ["ask"]}, "question": {"type": "string"}}))
        binding = (
            observation.get("primary_binding_confirmation")
            if observation.get("scenario_design") in SOAP_DESIGNS
            else None
        )
        signature_choices = binding or correction
        preserved = signature_choices.get("preserve_medication_names")
        # emergency-v2 binds each name to a recorded problem and signs the disposition with the names.
        problems = observation.get("allowed_problem_ids")
        if available := preserved or observation["available_medication_names"]:
            reason = {"type": "string", "minLength": 1}
            fields = {"action": {"enum": [action]}, "reason": reason}
            if observation.get("names_only_response"):
                fields.pop("reason")
            sources = observation.get("medication_rationale_sources")
            if sources is None and problems is not None:
                item = closed_object({"name": {"enum": available}, "problem_id": {"enum": problems}})
                fields["medications"] = {"type": "array", "minItems": 1, "items": item}
            elif sources is None:
                fields["medication_names"] = {"type": "array", "minItems": 1, "items": {"enum": available}}
            elif sources:
                row = {"name": {"enum": available}, "reason": reason, "evidence_id": {"enum": list(sources)}}
                items = None
                if problems is not None:
                    row = {"name": row["name"], "problem_id": {"enum": problems}, **row}
                    fields["disposition"] = closed_object({"code": {"enum": ["admit", "discharge"]}, "reason": reason})
                    # A format correction keeps the valid problem bindings and the valid disposition.
                    if kept := signature_choices.get("preserve_disposition"):
                        fields["disposition"] = closed_object(
                            {"code": {"enum": [kept["code"]]}, "reason": {"enum": [kept["reason"]]}}
                        )
                    if binding and (original := binding.get("original_signature_rows")):
                        # The physician chooses among their own previous rows. Name uniqueness and original
                        # order are additionally checked in the runtime on every transport.
                        items = {
                            "anyOf": [
                                closed_object({key: {"enum": [value]} for key, value in option.items()})
                                for choices_for_name in original.values()
                                for option in choices_for_name
                            ]
                        }
                    elif bound := signature_choices.get("preserve_problem_ids"):
                        items = {
                            "anyOf": [
                                closed_object(
                                    {
                                        **row,
                                        "name": {"enum": [name]},
                                        "problem_id": {"enum": [bound[name]] if name in bound else problems},
                                    }
                                )
                                for name in available
                            ]
                        }
                fields["medications"] = {"type": "array", "minItems": 1, "items": items or closed_object(row)}
                if binding and preserved:
                    fields["medications"].update(minItems=len(preserved), maxItems=len(preserved))
            else:
                return {"oneOf": choices} if len(choices) > 1 else choices[0]
            if preserved:
                return closed_object(fields)
            choices.append(closed_object(fields))
        return {"oneOf": choices} if len(choices) > 1 else choices[0]
    if action == "collect":
        string = {"type": "string"}
        fact_ids = {"type": "array", "items": string}
        report = closed_object({"action": {"enum": ["summary"]}, "fact_ids": fact_ids, "risk_fact_ids": fact_ids})
        if observation.get("require_intake_summary"):
            return report
        return {"oneOf": [report, closed_object({"action": {"enum": ["ask"]}, "question": string})]}
    if action == "interview":
        string = {"type": "string"}
        ask = {"action": {"enum": ["ask"]}, "question": string, "question_purpose": {"enum": ["diagnostic"]}}
        if recipients := observation.get("question_recipients"):
            ask["recipient"] = {"enum": list(recipients)}
        end = closed_object({"action": {"enum": ["end_interview"]}, "reason": {"type": "string", "minLength": 1}})
        return {"oneOf": [closed_object(ask), history_query_format(observation), end]}
    if action in {"assess", "record_diagnosis"}:
        if choices := correction.get("primary_diagnosis_choices"):
            return closed_object(
                {"primary_diagnosis_index": {"type": "integer", "enum": [row["index"] for row in choices]}}
            )
        string = {"type": "string"}
        strings = {"type": "array", "items": string}
        brief = string
        label = string
        if observation.get("require_working_assessment"):
            brief = {"type": "string", "maxLength": 1600}
            label = {"type": "string", "maxLength": 240}
            strings = {"type": "array", "items": label, "maxItems": 16}
        diagnosis = closed_object(
            {
                "code": label,
                "display": label,
                "system": label,
                "primary": {"type": "boolean"},
                "certainty": {"enum": ["working", "confirmed"]},
            }
        )
        diagnoses = {"type": "array", "items": diagnosis}
        if observation.get("require_working_assessment"):
            diagnoses["maxItems"] = 24
        completed = closed_object(
            {
                "action": {"enum": ["assessment_complete"]},
                "assessment": brief,
                "plan": brief,
                "diagnoses": diagnoses,
                "outstanding_checks": strings,
                "medication_reconciliation": closed_object(
                    {
                        "status": {"enum": ["complete_declared_episode", "partial", "not_assessed"]},
                        "basis": brief,
                        "unresolved": strings,
                    }
                ),
                "allergy_assessment": closed_object(
                    {"status": {"enum": ["none_known", "allergy_reported", "unable_to_ascertain"]}, "basis": brief}
                ),
            }
        )
        if observation.get("fixed_allergy_history"):
            completed["properties"].pop("allergy_assessment")
            completed["required"].remove("allergy_assessment")
        if action == "record_diagnosis":
            # The diagnosis step has no prescribing checks; prescribing follows the confirmed note.
            completed["properties"].pop("outstanding_checks")
            completed["required"].remove("outstanding_checks")
            completed["properties"]["diagnoses"]["minItems"] = 1
        if observation.get("require_working_assessment"):
            return completed
        query = history_query_format(observation)
        if action == "record_diagnosis":
            return {"oneOf": [completed, query]}
        ask = {"action": {"enum": ["ask"]}, "question": string, "question_purpose": {"enum": ["diagnostic"]}}
        if recipients := observation.get("question_recipients"):
            ask["recipient"] = {"enum": list(recipients)}
        return {"oneOf": [completed, query, closed_object(ask)]}
    if (
        action == "review_ed_chart_page"
        and observation.get("source_quote_required")
        and (observation.get("schema_correction") or observation.get("required_evidence_section"))
    ):
        return chart_receipt_format(observation)
    if action in DOCUMENTATION_ACTIONS:
        allowed = documentation_sequences(observation)
        references = {"type": "array", "items": {"type": "integer"}}
        if allowed:
            references["items"]["enum"] = allowed
            references["maxItems"] = len(allowed)
        else:
            references["maxItems"] = 0
        content = documentation_content_format(action, references, correction)
        if observation.get("soa_note_template") and action in {"document", "finalize_note"}:
            content = soa_content_format(references, bounds)
        if action == "finalize_note":
            fields = {
                "decision": {"enum": CONTRACTS[action]["allowed_decisions"]},
                "reason": {"type": "string"},
                "content": content,
                "finalized": {"type": "boolean"},
                "reviewed_allergy_updates": {"type": "array", "items": {"type": "string"}},
            }
            if observation.get("soa_note_template"):
                # emergency-v2: a revision carries the corrected sections and states whether it is final.
                reason = {"type": "string", "minLength": 1}
                if bounds:
                    reason["maxLength"] = bounds["reason_characters"]
                decided = {"decision": {"enum": ["accept", "reject"]}, "reason": reason}
                revised = {
                    "decision": {"enum": ["revise"]},
                    "reason": reason,
                    "content": content,
                    "finalized": {"type": "boolean"},
                }
                required = [list(decided), list(revised)]
                if updates := observation.get("allergy_updates_to_review"):
                    decided["reviewed_allergy_updates"] = revised["reviewed_allergy_updates"] = {
                        "type": "array",
                        "items": {"enum": list(updates)},
                    }
                    if bounds:
                        decided["reviewed_allergy_updates"]["maxItems"] = len(updates)
                return {"oneOf": [closed_object(decided, required[0]), closed_object(revised, required[1])]}
            if observation.get("required_plan_lines"):
                revised = closed_object({**fields, "decision": {"enum": ["revise"]}}, ["decision", "reason", "content"])
                rejected = closed_object({**fields, "decision": {"enum": ["reject"]}}, ["decision", "reason"])
                return {"oneOf": [revised, rejected]}
            required = ["decision", "reason"]
        else:
            fields = {"action": {"enum": CONTRACTS[action]["response_actions"]}, "content": content}
            required = list(fields)
        return {"type": "object", "properties": fields, "required": required, "additionalProperties": False}
    return "json"


def vllm_schema(schema: Any) -> Any:
    """Return the decoding schema without uniqueItems, which vLLM's grammar backends reject.

    xgrammar marks uniqueItems unsupported, and llguidance, the backend vLLM falls back to, refuses it
    as an unimplemented key, so the whole request fails with HTTP 400. Repeated identifiers count once
    where they are read (intake._select and the fact sets built from expressed_fact_ids).
    """
    if isinstance(schema, list):
        return [vllm_schema(item) for item in schema]
    if not isinstance(schema, dict):
        return schema
    array = schema.get("type") == "array" or "items" in schema
    return {key: vllm_schema(value) for key, value in schema.items() if not (array and key == "uniqueItems")}


class VLLMChat(requests.Session):
    """Attach the per-action JSON schema to a loopback vLLM OpenAI-compatible Chat Completions endpoint."""

    def __init__(self, endpoint: str, models: Any) -> None:
        super().__init__()
        self.endpoint = endpoint.rstrip("/")
        parsed = urlsplit(self.endpoint)
        if (
            parsed.scheme != "http"
            or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}
            or parsed.username
            or parsed.password
            or parsed.path not in {"", "/v1"}
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("vLLM requires a loopback HTTP base URL with path empty or /v1")
        self.trust_env = False
        self.models = models

    # This session accepts the JSON-only call made by the provider.
    def post(self, url: str, *, json: Any, headers: Any = None, **kwargs: Any) -> requests.Response:  # pyright: ignore[reportIncompatibleMethodOverride]
        if url != self.endpoint + "/chat/completions" or json["model"] not in self.models or json.get("stream"):
            raise ValueError("Unexpected request for the configured local vLLM models")
        limit = json.get("max_tokens") or json.get("max_completion_tokens")
        context = self.models[json["model"]]["context_window_tokens"]
        request_bytes = len(dumps(json["messages"], ensure_ascii=False).encode("utf-8"))
        user = next((m["content"] for m in reversed(json["messages"]) if m["role"] == "user"), "")
        body = dict(json)
        schema_hash = None
        response_format_mode = "none"
        if isinstance(user, str) and user.startswith("{"):
            output_format = response_format(json["messages"])
            if isinstance(output_format, dict):
                output_format = vllm_schema(output_format)
                action = (json_loads(user) or {}).get("action")
                schema_name = "th_" + "".join(c if c.isalnum() or c == "_" else "_" for c in str(action or "response"))
                body["response_format"] = {
                    "type": "json_schema",
                    "json_schema": {"name": schema_name, "strict": True, "schema": output_format},
                }
                response_format_mode = "json_schema"
                schema_hash = digest(output_format)
            else:
                body["response_format"] = {"type": "json_object"}
                response_format_mode = "json_object"
        response = super().post(url, json=body, headers=headers, **kwargs)
        if response.status_code != 200:
            return response
        envelope = response.json()
        usage = envelope.get("usage") if isinstance(envelope, dict) else None
        if isinstance(usage, dict) and isinstance(usage.get("prompt_tokens"), int) and isinstance(limit, int):
            if usage["prompt_tokens"] + limit > context:
                raise ValueError("vLLM did not leave room for the complete recorded prompt and reply")
        if isinstance(envelope, dict):
            envelope["vllm"] = {
                "context_tokens": context,
                "request_bytes": request_bytes,
                "response_format": response_format_mode,
                **({"response_schema_hash": schema_hash} if schema_hash is not None else {}),
            }
            response._content = dumps(envelope, ensure_ascii=False).encode("utf-8")
        return response


def json_loads(text: str) -> dict[str, Any] | None:
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None
