"""Fictional v4 authors. Intake, interview, diagnosis and the pharmacy return use the SOAP visit fakes."""

from tests.support.encounters import RoleActors, SoapRole
from tests.support.workflows import profiles_v3, run_profile
from twinhospital.linked import note_fields, v4_responses
from twinhospital.linked.emergency import DESIGN_V4


class CitedRole(SoapRole):
    def respond(self, observation):
        action = observation["action"]
        if action not in v4_responses.INSTRUCTIONS:
            return super().respond(observation)
        evidence = observation["evidence"]
        result = next(e["id"] for e in evidence if e["id"].startswith("R"))
        if action in ("write_brief", "dictate_addendum"):
            source = next((e for e in evidence if e["id"].startswith("F")), evidence[0])
            items = (
                [{"text": source["text"], "cites": [source["id"]]}]
                if action == "write_brief"
                else [{"text": "Heart rate 104 beats/min.", "cites": [result]}]
            )
            return {
                "action": "clinical_brief" if action == "write_brief" else "clinical_addendum",
                "content": {"items": items},
            }
        if action == "document":
            source = next((e for e in evidence if e["id"].startswith(("BR", "F"))), evidence[0])
            return {
                "action": "draft",
                "content": {
                    "Subjective": {
                        **{h: [] for h in note_fields.SUBJECTIVE},
                        "Chief Complaint": [{"text": source["text"], "cites": [source["id"]]}],
                    },
                    "Objective": {
                        **{h: [] for h in note_fields.OBJECTIVE},
                        "Vital Signs": [{"name": "Heart rate", "value": "104", "unit": "beats/min", "cites": [result]}],
                    },
                    "Assessment": {
                        p["problem_id"]: [{"text": "The heart rate is elevated.", "cites": [result]}]
                        for p in observation["recorded_problems"]
                    },
                },
            }
        if action == "finalize_note":
            return {
                "decision": "revise",
                "reason": "Clarify the observed pulse.",
                "finalized": True,
                "changes": [
                    {
                        "action": "replace",
                        "item": "A:p1:1",
                        "new": {"text": "The recorded pulse is 104 beats/min.", "cites": [result]},
                    }
                ],
            }
        if action == "review_medication_names":
            review = super().respond(observation)
            return {
                **review,
                "concerns": [
                    {
                        "name": observation["signed_medication_names"][0],
                        "type": "wrong_product",
                        "change": "Review the selected product.",
                        "cites": ["A:p1:1"],
                    }
                ]
                if review["decision"] == "return"
                else [],
            }
        name = "EXAMPLEMED" if observation.get("pharmacist_return") else "ExampleMed"
        if name not in observation["available_medication_names"]:
            return {"action": "search_formulary", "queries": [name], "offset": 0}
        row = {"name": name, "problem_id": observation["allowed_problem_ids"][0], "cites": ["A:p1:1", result]}
        reply = {"action": action, "reason": "Fixture decision.", "medications": [row]}
        if action == "sign_medication_names":
            row["reason"] = "Treat the recorded problem."
            reply["disposition"] = {"code": "admit", "reason": "Fixture admission for observation"}
        return reply


def run_cited(tmp_path, documentation="manual_documentation", *, actors=None):
    label, conditions = next(
        (label, c)
        for label, c in profiles_v3().items()
        if c["documentation"].workflow == documentation and c["preconsult"].workflow == "report_before_consultation"
    )
    return run_profile(tmp_path, label, conditions, actors or RoleActors(CitedRole), scenario_design=DESIGN_V4)
