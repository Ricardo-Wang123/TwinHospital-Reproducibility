import json
from typing import Any, cast

from twinhospital.linked.clinical import _response_shape_errors
from twinhospital.linked.emergency import chart_excerpt_present
from twinhospital.linked.vllm import response_format


def test_local_document_format_bounds_citations_to_available_dialogue():
    messages = [
        {
            "role": "user",
            "content": json.dumps(
                {
                    "action": "document",
                    "allowed_source_scope": {"source_sequences": [2, 3]},
                }
            ),
        }
    ]
    properties = cast(dict[str, Any], response_format(messages))["properties"]["content"]["properties"]
    assert properties["source_sequences"]["items"]["enum"] == [2, 3]
    assert properties["source_sequences"]["maxItems"] == 2


def test_ips_history_lookup_requires_a_specific_term():
    observation = {"action": "interview", "ips_on_demand": True}
    messages = [{"role": "user", "content": json.dumps(observation)}]
    schema = cast(dict[str, Any], response_format(messages))
    query = next(branch for branch in schema["oneOf"] if branch["properties"]["action"]["enum"] == ["read_history"])
    assert "term" in query["required"]
    request = {"action": "read_history", "section": "ed_diagnostic_reports", "offset": 0, "limit": 5}
    assert _response_shape_errors("doctor", observation, request)
    assert _response_shape_errors("doctor", observation, {**request, "term": "   "})
    assert not _response_shape_errors("doctor", observation, {**request, "term": "Chest X-ray"})
    assert not _response_shape_errors("doctor", {"action": "interview"}, request)


def test_numeric_chart_quote_can_include_its_unit_without_repeating_the_test_name():
    table = {
        "section": "ed_diagnostic_reports",
        "common": {"name": "Oxygen saturation"},
        "columns": ["value_raw", "unit_raw"],
        "rows": [["98.0000", "%"]],
    }
    assert chart_excerpt_present("98.0000%", [table])
    assert chart_excerpt_present("98.0000 %", [table])
    assert not chart_excerpt_present("98.0000 mg/dL", [table])
