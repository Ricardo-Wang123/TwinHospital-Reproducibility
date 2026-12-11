"""A fictional physician reconciles four long lists, including several facts from the same source."""

from copy import deepcopy

import pytest

from tests.support.cited_notes import CitedRole
from tests.support.encounters import RoleActors, note_row, profile_for, soap_case, soap_runner
from tests.support.prescribing import MODELS, catalogue
from tests.support.workflows import profiles_v3
from twinhospital.linked import emergency, note_fields, response_contracts, scenario_design, v4_responses
from twinhospital.linked.ed_protocol import POST_SIGNATURE_REVIEW, PROTOCOL
from twinhospital.linked.formulary_search import FormularyDirectory


def chart_lists():
    return {
        "Medications": [
            {
                "name": f"Fixture drug {i}",
                "dose": "1",
                "unit": "mg",
                "route": "oral",
                "frequency": "daily",
                "as_needed": False,
            }
            for i in range(1, 20)
        ],
        "Allergies": [{"allergen": f"Fixture allergen {i}", "reaction": "rash"} for i in range(1, 14)],
        "Past Medical History": [
            {"condition": f"Fixture condition {i}", "category": "condition", "status": "past"} for i in range(1, 13)
        ],
        "Results": [
            {"test": f"Fixture assay {i}", "value": str(i), "unit": "U/L", "finding": ""} for i in range(1, 18)
        ],
    }


def chart_list_case(directory):
    case = soap_case(directory)
    chart = case["his_initial"]
    chart["time_basis"].update(ed_order_action_protocol=PROTOCOL, ed_pharmacy_review=POST_SIGNATURE_REVIEW)
    for number, (heading, rows) in enumerate(chart_lists().items(), 1):
        source = " | ".join(note_fields.item_text(heading, row) for row in rows)
        chart["ed_reassessment_workup"].append(
            note_row(
                "ed_diagnostic_finding" if heading == "Results" else "ed_collateral_history",
                f"Fixture list of {heading}: {source}",
                f"src_{number:024x}",
                {"replay_release_at_seconds": 1},
            )
        )
    return case


class ChartListRole(CitedRole):
    def respond(self, observation):
        response = super().respond(observation)
        action = observation["action"]
        if action not in {"document", "finalize_note"}:
            return response
        for heading, rows in chart_lists().items():
            evidence = next(e for e in observation["evidence"] if f"Fixture list of {heading}:" in e["text"])
            assert all(note_fields.item_text(heading, row) in evidence["text"] for row in rows)
            cited = [{**row, "cites": [evidence["id"]]} for row in rows]
            section = "Objective" if heading == "Results" else "Subjective"
            if action == "document":
                response["content"][section][heading] = cited[: 12 if heading == "Results" else 8]
            else:
                drafted = observation["content"]["items"][section][heading]
                response["changes"].extend(
                    {"action": "add", "heading": heading, "new": row} for row in cited[len(drafted) :]
                )
                # The model repeated one existing row and one new row in its otherwise complete response.
                response["changes"].extend(
                    {"action": "add", "heading": heading, "new": row} for row in (cited[0], cited[-1])
                )
        return response


def test_long_lists_survive_physician_revision_and_locked_readback(tmp_path):
    directory = FormularyDirectory(catalogue())
    runner = soap_runner(tmp_path, verify=True, directory=directory, actors=RoleActors(ChartListRole))
    runner.scenario_design = emergency.DESIGN_V4
    label, conditions = next(iter(profiles_v3().items()))
    run = runner.run_case(chart_list_case(directory), run_id="fixture-long-lists", **conditions)
    assert run["status"] == "completed", run.get("failure_reason")
    assert all(scenario_design.execution_checks(run, profile_for(label, conditions, run), MODELS).values())
    assert emergency.verified_closure(run)["medication_names"] == ["EXAMPLEMED"]
    locked = emergency.stored_note_body(emergency.receipt(run, "note.attest")["readback"])
    confirmed = run["artifacts"]["confirmed_soa_note"]["content"]
    assert locked["items"] == confirmed["items"]
    for heading, expected in chart_lists().items():
        section = "Objective" if heading == "Results" else "Subjective"
        saved = locked["items"][section][heading]
        assert [{k: v for k, v in row.items() if k not in {"id", "cites"}} for row in saved] == expected
        assert len({tuple(row["cites"]) for row in saved}) == 1
        assert all(note_fields.item_text(heading, row) in locked["text"] for row in saved)


def test_draft_counts_follow_the_case_and_frozen_pilot_replays_its_limits():
    from tests.test_emergency_v4_fields import PROBLEMS, draft

    obs = {
        "scenario_design": emergency.DESIGN_V4,
        "action": "document",
        "recorded_problems": PROBLEMS,
        "evidence": [{"id": "F1"}],
    }
    obs["output_limits"] = response_contracts.v3_output_limits(obs)
    current = {"action": "draft", "content": draft()}
    for count in (0, 3, 65):
        current["content"]["Subjective"]["Allergies"] = [
            {"allergen": f"Fixture allergen {i}", "reaction": "rash", "cites": ["F1"]} for i in range(count)
        ]
        assert v4_responses.canonical_response(obs, current) == current
    first_pilot = deepcopy(obs)
    first_pilot["output_limits"].update(items_per_heading=8, items_in_results=12)
    assert response_contracts.v3_output_limits(first_pilot) == first_pilot["output_limits"]
    with pytest.raises(ValueError, match="maxItems"):
        v4_responses.canonical_response(first_pilot, current)


def test_additions_keep_distinct_sources_and_replay_the_recorded_review_policy():
    from tests.test_emergency_v4_fields import PROBLEMS, draft

    content = note_fields.note_content(draft(), PROBLEMS, ["F1", "F2"])
    obs = {
        "content": content,
        "evidence": [{"id": "F1"}, {"id": "F2"}],
        "review_context_policy": v4_responses.REVIEW_POLICY,
    }

    def add(source):
        return {"action": "add", "heading": "Chief Complaint", "new": {"text": "Cough.", "cites": [source]}}

    changes = [add("F1"), add("F2"), add("F2")]

    def sources(result):
        return [item["cites"] for item in result["items"]["Subjective"]["Chief Complaint"]]

    assert sources(v4_responses.reviewed_note(obs, changes, PROBLEMS)) == [["F1"], ["F2"]]
    # Removing an original then adding the same fact retains the physician's requested fact.
    assert sources(v4_responses.reviewed_note(obs, [add("F1"), {"action": "delete", "item": "S1"}], PROBLEMS)) == [
        ["F1"]
    ]
    obs.pop("review_context_policy")
    assert sources(v4_responses.reviewed_note(obs, changes, PROBLEMS)) == [["F1"], ["F1"], ["F2"], ["F2"]]
