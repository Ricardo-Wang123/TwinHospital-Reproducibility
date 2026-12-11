from twinhospital.handoff.ed_metrics import prescribing_evidence
from twinhospital.linked.chart import HistoryChart
from twinhospital.linked.chart_projection import project_history_page, verify_projection
import pytest


def test_problem_list_and_items_can_be_queried_and_projected():
    chart = HistoryChart({"problem_list": {"status": "recorded", "items": [{"display": "Fixture problem"}]}})
    for name in ("problem_list", "problem_items"):
        page = chart.query(name)
        assert page["returned_count"] == 1
        assert verify_projection(page, project_history_page(page))


def test_reports_distinguish_a_returned_record_from_actual_model_delivery():
    run = {
        "artifacts": {"physician_opening_ips": {"fixture": True}},
        "events": [
            {
                "sequence": 1,
                "event": "history_lookup",
                "request": {"term": "fixture"},
                "section": "problem_list",
                "returned_refs": ["chart_sent", "chart_unsent"],
                "result_status": "visible",
                "accepted_into_context": True,
            },
            {"sequence": 2, "event": "role_call", "call_sequence": 1},
        ],
        "calls": [
            {
                "sequence": 1,
                "role": "doctor",
                "observation": {
                    "clinical_context": {
                        "history": {
                            "queried_pages": [
                                {
                                    "page": {
                                        "records": [
                                            {"record_ref": "chart_sent", "record": {"display": "Fixture problem"}},
                                        ]
                                    }
                                }
                            ]
                        }
                    },
                    "formulary": [{"drug_code": "MIM-FIXTURE"}],
                },
                "response": {},
            }
        ],
    }
    evidence = prescribing_evidence(run, 1)
    assert evidence["delivered_rows"] == 1
    assert evidence["read_rows"] == 0
    assert evidence["chart_searches"][0]["delivered_refs"] == ["chart_sent"]
    assert evidence["chart_searches"][0]["returned_without_delivery"] == ["chart_unsent"]
    assert evidence["visible_product_codes"] == ["MIM-FIXTURE"]
