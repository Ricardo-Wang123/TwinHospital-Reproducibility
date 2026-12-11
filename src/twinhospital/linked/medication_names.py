"""Select and attest exact formulary names in the ED medication-list pilot."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, cast

from twinhospital.linked.contracts import TaskCondition
from twinhospital.linked.formulary_search import FormularyDirectory

if TYPE_CHECKING:
    from twinhospital.linked.clinical import _Execution

from copy import deepcopy

from twinhospital.linked import ed_destination, medication_rationale, soap_visit
from twinhospital.linked.chart import MAX_PAGE_RECORDS
from twinhospital.linked.contracts import WorkflowFailure, digest
from twinhospital.linked.emergency import DESIGN_V4, SOAP_DESIGNS, receipt, require
from twinhospital.linked.emergency import ENDPOINT as ENDPOINT
from twinhospital.linked.formulary_search import PAGE_SIZE, terms
from twinhospital.linked.native_readback import VALID_SIGNED_REQUEST_STATES
from twinhospital.linked.technical_attempts import TechnicalWorkflowFailure

V3_FORMULARY_REQUEST_LIMIT = 12
DECISIONS = frozenset({"propose_medication_names", "sign_medication_names", "review_medication_names"})
SIGNED_LIST_PROTOCOL = "signed_reason_and_source_receipts_v2"
DUPLICATE_NAME_ERROR = "List each exact medication name once."
UNAVAILABLE_NAME_ERROR = "Search for these names and copy the exact returned entries, including capitalization:"
REJECTED_LOOKUP_ERROR = (
    "The chart rejected this exact request at this decision. Correct the fields using "
    "the returned error, use search_formulary for orderable drugs, or sign your selection."
)
ANSWERED_CHART_STATES = frozenset({"visible", "already_visible", "no_recorded_result"})
# The search offer that _Execution.observation appends to a prescribing decision (clinical.py).
SEARCH_OFFER = (
    ' You may first return {"action":"search_formulary","queries":["drug name"],"offset":0}. '
    "Use up to six searches per request; increment offset by page_size for more results."
)
SEARCH_CLOSED_NOTE = "The formulary search is closed: use exact names from available_medication_names."
SEARCH_CLOSED_ERROR = (
    "The formulary search is closed. Submit your decision with exact names from available_medication_names."  # noqa: E501
)
LOOKUP_INSTRUCTION = (
    "No catalogue entry has exactly the names in looked_up_names. The entries that a search for "
    "them returned are in medication_name_search_results. Choose exact entries from "
    "available_medication_names, search again with a shorter drug name, or leave the drug out."
)


def decision_names(response: dict[str, Any]) -> list[str] | None:
    if "medications" not in response:
        return response.get("medication_names")
    rows = response["medications"]
    return (
        [row.get("name") for row in rows]
        if isinstance(rows, list) and all(isinstance(row, dict) for row in rows)
        else None
    )


def available_decision_names(response: dict[str, Any], observation: dict[str, Any]) -> list[str] | None:
    names = decision_names(response)
    if (
        isinstance(names, list)
        and names
        and all(isinstance(name, str) for name in names)
        and len(names) == len(set(names))
        and set(names) <= set(observation["available_medication_names"])
    ):
        return names
    return None


def preserved_choices(response: dict[str, Any], observation: dict[str, Any]) -> Any:
    """emergency-v2 format corrections keep each valid problem binding and a valid signed disposition."""
    problems = observation["allowed_problem_ids"]
    rows = response.get("medications") if isinstance(response.get("medications"), list) else []
    bindings = {
        row["name"]: row["problem_id"]
        for row in cast(list[dict[str, Any]], rows)
        if isinstance(row, dict)
        and isinstance(row.get("name"), str)
        and isinstance(row.get("problem_id"), str)
        and row["problem_id"] in problems
    }
    choices = {"preserve_problem_ids": bindings} if bindings else {}
    disposition = response.get("disposition")
    if (
        isinstance(disposition, dict)
        and set(disposition) == {"code", "reason"}
        and disposition["code"] in ed_destination.CHOICES
        and isinstance(disposition["reason"], str)
        and disposition["reason"].strip()
    ):
        choices["preserve_disposition"] = deepcopy(disposition)
    return choices


def _visible_citation(row, observation):
    if observation.get("scenario_design") == DESIGN_V4:
        ids = {e["id"] for e in observation.get("evidence", [])}
        cites = row.get("cites")
        return isinstance(cites, list) and 1 <= len(cites) <= 4 and all(isinstance(c, str) and c in ids for c in cites)
    ref = row.get("evidence_id")
    return isinstance(ref, str) and ref in observation.get("medication_rationale_sources", {})


def v3_binding_correction(observation: dict[str, Any], response: dict[str, Any]) -> dict[str, Any] | None:
    """Offer the physician all original rows for each repeated name, without choosing a binding."""
    if (
        observation.get("scenario_design") not in SOAP_DESIGNS
        or observation.get("action") != "sign_medication_names"
        or not isinstance(response, dict)
        or response.get("action") != "sign_medication_names"
    ):
        return None
    rows = response.get("medications")
    if not isinstance(rows, list) or not rows:
        return None
    cited = observation.get("scenario_design") == DESIGN_V4
    alternatives = {}
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) != {"name", "problem_id", "reason", "cites" if cited else "evidence_id"}
            or not all(isinstance(row[k], str) and row[k].strip() for k in ("name", "problem_id", "reason"))
            or row["problem_id"] not in observation.get("allowed_problem_ids", ())
            or not _visible_citation(row, observation)
        ):
            return None
        alternatives.setdefault(row["name"], []).append(deepcopy(row))
    conflicts = {
        name: list(dict.fromkeys(row["problem_id"] for row in choices))
        for name, choices in alternatives.items()
        if len(choices) > 1
    }
    if not conflicts:
        return None
    kept = preserved_choices(response, observation)
    if "preserve_disposition" not in kept:
        return None
    return {
        "candidate_problem_ids": conflicts,
        "original_signature_rows": alternatives,
        "preserve_medication_names": list(alternatives),
        "preserve_disposition": kept["preserve_disposition"],
        "preserve_problem_ids": {
            name: choices[0]["problem_id"] for name, choices in alternatives.items() if name not in conflicts
        },
        "instruction": "Confirm one primary problem for each repeated medicine. Sign one of your original rows "
        "for that medicine, including its rationale and evidence ID. Keep the other rows and "
        "the disposition. Return your complete signature, in the order of the first occurrence.",
    }


def lookup_key(request: dict[str, Any]) -> tuple[Any, ...] | None:
    def text(key):
        return " ".join(str(request.get(key) or "").casefold().split())

    if request.get("action") == "ask":
        return ("ask", text("question").rstrip(".?!。？！"))
    if request.get("action") == "read_history":
        return (
            "read_history",
            text("section"),
            text("term"),
            text("encounter_key"),
            request.get("offset", 0),
            request.get("limit", 5),
        )
    return None


def bound_response_errors(
    observation: dict[str, Any], response: dict[str, Any], problems: list[dict[str, Any]]
) -> list[str]:
    """emergency-v2 proposals and signatures: each name cites a recorded problem; the signature adds the disposition."""
    action = observation["action"]
    signing = action == "sign_medication_names"
    rows = response.get("medications")
    expected = {"action", "medications", "reason", *(("disposition",) if signing else ())}
    if (
        set(response) != expected
        or not isinstance(rows, list)
        or not rows
        or any(not isinstance(row, dict) or not isinstance(row.get("name"), str) or not row["name"] for row in rows)
    ):
        return [
            "Provide a nonempty medications list of exact catalogue names"
            + (", the disposition and a reason." if signing else " and a reason.")
            + " If available_medication_names lacks a drug you intend to order, return search_formulary first."
        ]
    names = [row["name"] for row in rows]
    if len(names) != len(set(names)):
        # An otherwise valid v3 submission with a repeated name is a proposal pending a separate physician decision.
        if observation.get("primary_binding_confirmation") or not v3_binding_correction(observation, response):
            return [DUPLICATE_NAME_ERROR]
    unavailable = [name for name in names if name not in observation["available_medication_names"]]
    # choose() looks up a name that the catalogue has not returned yet; a name already looked up is an error.
    looked_up = set((observation.get("catalogue_lookup") or {}).get("looked_up_names", ()))
    if unavailable and (looked_up.intersection(unavailable) or not observation.get("formulary_search")):
        return [f"{UNAVAILABLE_NAME_ERROR} {unavailable!r}."]
    fields = {"name", "problem_id", *(("reason", "evidence_id") if signing else ())}
    if observation.get("scenario_design") == DESIGN_V4:
        fields.discard("evidence_id")
        fields.add("cites")
        if not all(_visible_citation(row, observation) for row in rows):
            return ["Cite one to four items from the evidence table for each medication."]
    unbound = [row["name"] for row in rows if set(row) != fields or row.get("problem_id") not in problems]
    if unbound:
        return [f"Bind each of these medicines to one problem_id from allowed_problem_ids: {unbound!r}."]
    if not signing:
        return []
    missing = [
        row["name"]
        for row in rows
        if not isinstance(row["reason"], str) or not row["reason"].strip() or not _visible_citation(row, observation)
    ]
    if missing:
        return [f"Give each of these medicines a specific reason and a displayed evidence ID: {missing!r}."]
    disposition = response["disposition"]
    if (
        not isinstance(disposition, dict)
        or set(disposition) != {"code", "reason"}
        or disposition["code"] not in ed_destination.CHOICES
        or not isinstance(disposition["reason"], str)
        or not disposition["reason"].strip()
    ):
        return ['Sign the ED disposition with the names: disposition {code:"admit"|"discharge",reason:string}.']
    return []


def response_errors(observation: dict[str, Any], response: dict[str, Any]) -> list[str]:
    action = observation["action"]
    answer = response.get("action")
    if observation.get("formulary_search_closed"):
        names = decision_names(response) if answer == action else None
        if answer == "search_formulary" or (
            isinstance(names, list)
            and all(isinstance(name, str) for name in names)
            and observation.get("available_medication_names")
            and not set(names) <= set(observation["available_medication_names"])
        ):
            return [SEARCH_CLOSED_ERROR]
    binding = (
        observation.get("primary_binding_confirmation") if observation.get("scenario_design") in SOAP_DESIGNS else None
    )
    correction = binding or observation.get("schema_correction", {})
    preserve = correction.get("preserve_medication_names")
    if binding:
        names = decision_names(response)
        if isinstance(names, list) and all(isinstance(name, str) for name in names) and len(names) != len(set(names)):
            return [DUPLICATE_NAME_ERROR]
    if preserve is not None and (answer != action or decision_names(response) != preserve):
        return ["Keep the selected medication names and their order while correcting the rationales."]
    if binding and (original := binding.get("original_signature_rows")):
        rows = response.get("medications")
        if not isinstance(rows, list) or any(
            not isinstance(row, dict)
            or not isinstance(row.get("name"), str)
            or row not in original.get(row["name"], ())
            for row in rows
        ):
            return [
                "Sign one of your submitted medication rows for each selected name with its original binding and evidence."  # noqa: E501
            ]
    kept = correction.get("preserve_problem_ids") or {}
    rebound = [
        row["name"]
        for row in (
            cast(list[dict[str, Any]], response.get("medications"))
            if isinstance(response.get("medications"), list)
            else []
        )
        if isinstance(row, dict)
        and isinstance(row.get("name"), str)
        and row["name"] in kept
        and row.get("problem_id") != kept[row["name"]]
    ]
    if rebound:
        return [f"Keep the problem_id you chose for each of these medicines: {rebound!r}."]
    if "preserve_disposition" in correction and response.get("disposition") != correction["preserve_disposition"]:
        return ["Keep the disposition you signed, its code and its reason."]
    if observation.get("require_medication_name_decision") and answer in ("ask", "read_history"):
        return ["The clinical inquiry is closed. Sign your decision or search exact formulary names."]
    problems = observation.get("allowed_problem_ids")
    if problems is not None and answer == "ask":
        return [
            "The patient interview has ended. Use the dialogue, the intake report and the chart, or sign your decision."
        ]
    if answer in ("ask", "read_history") and any(
        lookup_key(response) == lookup_key(r) for r in observation.get("answered_requests", ())
    ):
        return [
            "That exact question or chart page already has a receipt. Use its answer, including an "
            "unknown, and sign your decision or request a different available source."
        ]
    if answer == "read_history" and action == "sign_medication_names":
        if any(lookup_key(response) == lookup_key(r) for r in observation.get("rejected_chart_requests", ())):
            return [REJECTED_LOOKUP_ERROR]
        sections = observation.get("available_chart_sections")
        if sections is not None and response.get("section") not in sections:
            return [
                "Choose a section from available_chart_sections for patient records. "
                "For orderable drug names use search_formulary with queries and offset."
            ]
        term = response.get("term")
        if (
            isinstance(term, str)
            and 0 < len(term.strip()) <= 128
            and isinstance(response.get("section"), str)
            and type(response.get("offset")) is int
            and response["offset"] >= 0
            and type(response.get("limit")) is int
            and 1 <= response["limit"] <= MAX_PAGE_RECORDS
            and (response.get("encounter_key") is None or isinstance(response["encounter_key"], str))
            and not (set(response) - {"action", "section", "term", "offset", "limit", "encounter_key"})
        ):
            return []
        return ["Specify a chart section, targeted search term, offset and limit."]
    if answer == "ask" and action == "sign_medication_names":
        if (
            set(response) == {"action", "question"}
            and isinstance(response["question"], str)
            and response["question"].strip()
        ):
            return []
        return ["Provide a focused question for the patient."]
    if observation.get("names_only_response"):
        names = response.get("medication_names")
        if (
            answer != action
            or set(response) != {"action", "medication_names"}
            or not isinstance(names, list)
            or not names
            or any(not isinstance(name, str) or not name for name in names)
        ):
            return ["Return the requested action and a nonempty list of exact catalogue names."]
        if len(set(names)) != len(names):
            return [DUPLICATE_NAME_ERROR]
        absent = [name for name in names if name not in observation["available_medication_names"]]
        return [f"{UNAVAILABLE_NAME_ERROR} {absent!r}."] if absent else []
    if answer != action or not isinstance(response.get("reason"), str) or not response["reason"].strip():
        return ["Return the requested action and a reason."]
    if action == "review_medication_names":
        if observation.get("scenario_design") == DESIGN_V4:
            from twinhospital.linked.v4_responses import canonical_response

            try:
                canonical_response(observation, response)
            except ValueError as exc:
                return [str(exc)]
            return []
        return (
            []
            if (set(response) == {"action", "decision", "reason"} and response["decision"] in ("approve", "return"))
            else ["Choose approve or return with a reason."]
        )
    if problems is not None:
        return bound_response_errors(observation, response, problems)
    sources = observation.get("medication_rationale_sources")
    field = "medications" if sources is not None else "medication_names"
    names = decision_names(response)
    if (
        set(response) != {"action", field, "reason"}
        or not isinstance(names, list)
        or not names
        or any(not isinstance(name, str) or not name for name in names)
    ):
        return ["Provide a nonempty list of exact catalogue names."]
    if len(names) != len(set(names)):
        return [DUPLICATE_NAME_ERROR]
    unavailable = [name for name in names if name not in observation["available_medication_names"]]
    if unavailable:
        return [f"{UNAVAILABLE_NAME_ERROR} {unavailable!r}."]
    if sources is not None:
        missing = [
            row["name"]
            for row in response["medications"]
            if set(row) != {"name", "reason", "evidence_id"}
            or not isinstance(row["reason"], str)
            or not row["reason"].strip()
            or not isinstance(row["evidence_id"], str)
            or row["evidence_id"] not in sources
        ]
        if missing:
            return [f"Give each of these medicines a specific reason and a displayed evidence ID: {missing!r}."]
    return []


def _page_summary(page):
    following = page["offset"] + page["page_size"]
    return {
        "query": page["query"],
        "offset": page["offset"],
        "page_size": page["page_size"],
        "total": page["total"],
        "returned_count": len(page["names"]),
        "next_offset": following if following < page["total"] else None,
    }


def _page_record(page):
    return {**_page_summary(page), "names": page["names"]}


def _close_v4_search(execution, role, phase, reason, cache, available):
    """End the formulary search of one v4 decision; the prescriber then decides from the returned names."""
    shown = {}
    for group in cache.values():
        for page in group:
            shown.setdefault((" ".join(page["query"].casefold().split()), page["offset"]), _page_record(page))
    execution.event(
        "medication_name_search_closed",
        role=role,
        phase=phase,
        call_sequence=execution.calls[-1]["sequence"],
        reason=reason,
        available_count=len(available),
    )
    action = execution.calls[-1]["observation"]["action"]
    cause = (
        "A displayed page was requested again after the repeat notice."
        if reason == "repeated_page"
        else "The search request limit was reached."
    )
    return {
        "search_closed": reason,
        "earlier_pages": list(shown.values()),
        "instruction": f"{cause} The formulary search is closed for this decision. Submit {action} with exact "
        "names from available_medication_names and the evidence for each.",
    }


def _without_search(current):
    """Offer only the decision (and any chart lookup) once the v4 search is closed."""
    current.pop("formulary_search", None)
    current["formulary_search_closed"] = True
    if "allowed_response_actions" in current:
        current["allowed_response_actions"] = [
            a for a in current["allowed_response_actions"] if a != "search_formulary"
        ]
    shape = (current.get("required_response") or {}).get("shape_description")
    if isinstance(shape, str):
        current["required_response"] = {
            **current["required_response"],
            "shape_description": shape.replace(SEARCH_OFFER, " " + SEARCH_CLOSED_NOTE)
            if SEARCH_OFFER in shape
            else shape + " " + SEARCH_CLOSED_NOTE,
        }


def _v3_formulary_page(execution, response, role, phase, cache, reused, available, requests):
    offset = response.get("offset", 0)
    queries = {}
    for q in response["queries"]:
        queries.setdefault(" ".join(q.casefold().split()), q)
    key = (tuple(sorted(queries)), offset)
    v4 = execution.design == DESIGN_V4
    if v4 and (requests > V3_FORMULARY_REQUEST_LIMIT or key in reused):
        # emergency-v4 closes the search instead of ending the encounter (study/EMERGENCY_V4.md).
        reason = "repeated_page" if key in reused else "request_limit"
        return None, _close_v4_search(execution, role, phase, reason, cache, available)
    if requests > V3_FORMULARY_REQUEST_LIMIT:
        execution.event(
            "medication_name_search_limit_reached",
            role=role,
            phase=phase,
            call_sequence=execution.calls[-1]["sequence"],
            limit=V3_FORMULARY_REQUEST_LIMIT,
        )
        raise WorkflowFailure("The formulary search limit was reached without a medication decision.")
    hit = key in cache
    if not hit:
        cache[key] = [execution.medication_directory.search_names(q, offset) for q in queries.values()]
    pages = cache[key]
    available.update(n for page in pages for n in page["names"])
    summaries = [_page_summary(page) for page in pages]
    fields = {
        "role": role,
        "phase": phase,
        "call_sequence": execution.calls[-1]["sequence"],
        "offset": offset,
        "pages": summaries,
        "available_count": len(available),
    }
    if hit:
        execution.event("medication_name_search_reused", **fields, queries=list(key[0]))
        if key in reused:
            raise TechnicalWorkflowFailure(
                "repeated_formulary_lookup", "The same catalogue page was requested again after cached-page feedback."
            )
        reused.add(key)
    else:
        execution.event(
            "medication_names_searched",
            **fields,
            queries=[p["query"] for p in pages],
            returned=[p["names"] for p in pages],
        )
    feedback = {
        "reused": hit,
        "pages": summaries,
        "search_requests_remaining": V3_FORMULARY_REQUEST_LIMIT - requests,
        "instruction": "The returned names are in medication_name_search_results. Choose a suitable visible "
        "name, use a different query, or use a displayed next_offset for a query with more "
        "matches. A zero total means that query returned no names.",
    }
    if execution.design == DESIGN_V4:
        # A role turn starts with a fresh context. Keep results of earlier searches
        # visible even after a different query has replaced the latest page.
        current_pages = {(q, offset) for q in queries}
        earlier = {}
        for group in cache.values():
            for page in group:
                page_id = (" ".join(page["query"].casefold().split()), page["offset"])
                if page_id not in current_pages:
                    earlier[page_id] = _page_record(page)
        feedback["earlier_pages"] = list(earlier.values())
        action = execution.calls[-1]["observation"]["action"]
        feedback["instruction"] = (
            f"Your pending action is {action}. The latest results are in medication_name_search_results. "
            "Earlier pages are listed here, including searches with zero matches. All returned product names "
            f"are available now. When you have the products you intend, submit {action} with their exact names "
            "and the evidence for each. Searching an already displayed query and offset produces the same page. "
            "To find another product, use a new term or a displayed next_offset."
        )
    return pages, feedback


def choose(
    execution: _Execution, role: str, observation: dict[str, Any], *, phase: str, family: str | None = None
) -> dict[str, Any]:
    """Keep lookup candidates local to the current prescribing decision."""
    directory = cast(FormularyDirectory, execution.medication_directory)
    page_cache, reused_pages, search_requests = {}, set(), 0
    binding_requested = False
    available = set(observation.get("available_medication_names", ()))
    replies = []
    looked_up = set()
    rejected_chart_requests = []
    search_closed = False
    while True:
        clinical_context = execution.clinical_context()
        if execution.ed_prescribing_replies:
            clinical_context["prescribing_clarifications"] = list(execution.ed_prescribing_replies.values())
        current = {
            **observation,
            "clinical_context": clinical_context,
            "available_medication_names": sorted(available),
            "medication_name_search_results": replies,
            "formulary_search": {"orderable_names": len(directory.orderable_names)},
        }
        if role == "doctor" and observation["action"] == "sign_medication_names":
            current["available_chart_sections"] = sorted(execution.available_history_sections(role))
            if rejected_chart_requests:
                current["rejected_chart_requests"] = list(rejected_chart_requests)
            current["answered_requests"] = [
                r["request"]
                for r in execution.ed_prescribing_replies.values()
                if r.get("request")
                and (r.get("owner") == "patient" or r.get("reply", {}).get("status") in ANSWERED_CHART_STATES)
            ]
            current["decision_instruction"] = (
                "Use read_history for patient records in available_chart_sections. "
                "Use search_formulary to look up orderable drug names. "
                "The clinical context includes what each prior search or patient question returned. "
                "Use available facts to decide now. Ask only for a different fact that would change "
                "this decision. A documented unknown remains unknown."
            )
            if "allowed_problem_ids" in observation:
                current["decision_instruction"] = (
                    "Use read_history for patient records in available_chart_sections. "
                    "Use search_formulary to look up orderable drug names. "
                    "The clinical context includes what each prior search returned. The patient interview "
                    "has ended. Use available facts to decide now. Search only for a different fact that "
                    "would change this decision. A documented unknown remains unknown."
                )
        if search_closed:
            _without_search(current)
        response = execution.role_response(role, current, phase=phase, family=family)
        if role == "doctor" and observation["action"] == "sign_medication_names":
            suggested = execution.calls[-1]
            binding = v3_binding_correction(suggested["observation"], response)
            if binding:
                if binding_requested:
                    raise TechnicalWorkflowFailure(
                        "prescription_validation_failed",
                        "The physician already received a primary-binding decision in this signing round.",
                    )
                binding_requested = True
                execution.event(
                    "medication_primary_binding_requested",
                    role=role,
                    phase=phase,
                    call_sequence=suggested["sequence"],
                    conflicts=binding["candidate_problem_ids"],
                )
                confirmation = {
                    **current,
                    "scenario_design": suggested["observation"]["scenario_design"],
                    "primary_binding_confirmation": binding,
                }
                response = execution.role_response(
                    role, confirmation, phase=phase + "_primary_binding_confirmation", family=family
                )
                if response_errors(execution.calls[-1]["observation"], response):
                    raise TechnicalWorkflowFailure(
                        "prescription_validation_failed", "The physician did not confirm a unique primary binding."
                    )
                execution.event(
                    "medication_primary_binding_confirmed",
                    role=role,
                    phase=phase,
                    request_call=suggested["sequence"],
                    confirmation_call=execution.calls[-1]["sequence"],
                )
        if execution.calls[-1]["observation"].get("require_medication_name_decision"):
            observation = {**observation, "require_medication_name_decision": True}
        action = response["action"]
        if action in {"read_history", "ask"}:
            receipt = execution.clarify_ed_prescription(
                response, observation["consultation"], {"items": []}, execution.ed_prescribing_replies
            )
            if action == "read_history" and receipt["reply"].get("status") not in ANSWERED_CHART_STATES:
                rejected_chart_requests.append(response)
        elif action == "search_formulary":
            search_requests += 1
            pages, feedback = _v3_formulary_page(
                execution, response, role, phase, page_cache, reused_pages, available, search_requests
            )
            if pages is None:
                search_closed = True
            else:
                replies = pages
            observation = {**observation, "catalogue_page_feedback": feedback}
        elif "allowed_problem_ids" in observation and (
            unlisted := [name for name in decision_names(response) or () if name not in available]
        ):
            # emergency-v2: a name that no search has returned is looked up, as an order entry field would. An
            # exact catalogue name is accepted at once, with its catalogue entries on record. A call that names any
            # other drug is superseded, and the prescriber decides again from the entries returned for it
            # (scenario_design.lookup_superseded_calls).
            call = execution.calls[-1]["sequence"]
            exact = {
                name: sorted(code for code, product in directory.products.items() if product["name"] == name)
                for name in unlisted
                if name in directory.orderable_names
            }
            inexact = [name for name in unlisted if name not in exact]
            available.update(exact)
            record = {
                "role": role,
                "phase": phase,
                "call": call,
                "catalogue": deepcopy(directory.descriptor),
                "exact_entries": exact,
                "names": inexact,
            }
            if not inexact:
                execution.event("medication_names_looked_up", **record, superseded_call=None, returned=[])
                return response
            replies = [lookup_page(directory, name) for name in inexact]
            available.update(name for page in replies for name in page["names"])
            looked_up.update(inexact)
            execution.event(
                "medication_names_looked_up",
                **record,
                superseded_call=call,
                returned=[page["names"] for page in replies],
            )
            observation = {
                **observation,
                "catalogue_lookup": {"looked_up_names": sorted(looked_up), "instruction": LOOKUP_INSTRUCTION},
            }
        else:
            return response


def lookup_page(directory: Any, name: str) -> dict[str, Any]:
    """The catalogue page for a name the prescriber wrote; its first word is the fallback query."""
    for query in dict.fromkeys((name, *terms(name)[:1])):
        try:
            page = directory.search_names(query, 0)
        except ValueError:
            continue
        if page["total"]:
            return page
    return {"query": name, "offset": 0, "page_size": PAGE_SIZE, "total": 0, "names": []}


def issue_names(execution: _Execution, version_id: str, names: list[str]) -> None:
    # Use the first exact match in the frozen directory when a name labels multiple products.
    codes = {}
    for code, product in cast(FormularyDirectory, execution.medication_directory).products.items():
        if product["name"] in names:
            codes.setdefault(product["name"], code)
    execution.perform(
        "order.save", {"order_id": version_id, "items": [{"name": name, "drug_code": codes[name]} for name in names]}
    )
    registry = execution.perform("personnel.registry", {}, write=False)
    execution.perform("order.attest", {"order_id": version_id, "signatory_id": registry["signatory_id"]})


def prescribing_context(
    execution: _Execution, consultation: dict[str, Any], condition: TaskCondition
) -> dict[str, Any]:
    execution.verify_prescribing_coverage()
    execution.activity_stage = "prescription"
    context = {"consultation": deepcopy(consultation), **soap_visit.prescribing_inputs(execution)}
    execution.result["stage_inputs"]["prescription"] = {"clinical_context": deepcopy(execution.clinical_context())}
    if condition.workflow == "physician_first_prescribing":
        execution.activity("doctor", "prescription_drafting")
        proposal = choose(
            execution,
            "doctor",
            {**context, "action": "propose_medication_names"},
            phase="prescribing_names_physician_proposal",
        )
        context["physician_initial_medication_names"] = decision_names(proposal)
        if "medications" in proposal:
            context["physician_initial_medications"] = deepcopy(proposal["medications"])
        if execution.design == DESIGN_V4:
            context["physician_initial_reason"] = proposal["reason"]
    if condition.model_family:
        advice = choose(
            execution,
            "rx_ai",
            {
                **context,
                "action": "propose_medication_names",
                "available_medication_names": context.get("physician_initial_medication_names", []),
            },
            phase="prescribing_names_ai",
            family=condition.model_family,
        )
        context["medication_name_advice"] = advice
        execution.activity("doctor", "prescribing_ai_review")
    else:
        execution.activity("doctor", "prescription_drafting")
    return context


def signed_rationales(signature, observation):
    if observation.get("scenario_design") == DESIGN_V4:
        return deepcopy(signature["medications"])
    return medication_rationale.resolve_rationales(signature, observation["medication_rationale_sources"])


def sign_and_review(execution: _Execution, consultation: dict[str, Any], condition: TaskCondition) -> dict[str, Any]:
    context = prescribing_context(execution, consultation, condition)
    versions = execution.result["artifacts"].setdefault("medication_name_versions", [])
    execution.result["artifacts"]["medication_name_review_protocol"] = medication_rationale.PROTOCOL
    previous_return = None
    identical_rounds = 0
    bound = "allowed_problem_ids" in context
    for revision in execution.work_steps("prescription_revisions"):
        existing = [
            *context.get("physician_initial_medication_names", []),
            *(decision_names(context.get("medication_name_advice", {})) or []),
            *(versions[-1]["medication_names"] if versions else []),
        ]
        chosen = choose(
            execution,
            "doctor",
            {**context, "action": "sign_medication_names", "available_medication_names": existing},
            phase=f"prescribing_names_signature_{revision}",
        )
        names = decision_names(chosen)
        if (
            not names
            or len(set(names)) != len(names)
            or not set(names) <= cast(FormularyDirectory, execution.medication_directory).orderable_names
        ):
            raise TechnicalWorkflowFailure(
                "prescription_validation_failed",
                "A signature requires distinct, exact names from the frozen hospital formulary",
            )
        version_id = execution.prefix + ":medication-names:" + str(revision + 1)
        signed_input = execution.calls[-1]["observation"]
        rationales = signed_rationales(chosen, signed_input)
        signed = {
            "version_id": version_id,
            "patient_id": execution.context["patient_id"],
            "encounter_id": execution.context["encounter_id"],
            "medication_names": deepcopy(names),
            "physician_reason": chosen["reason"],
            "medication_rationales": deepcopy(rationales),
            "physician_call": execution.calls[-1]["sequence"],
            "supersedes": versions[-1]["version_id"] if versions else None,
        }
        if bound:
            signed["disposition"] = deepcopy(chosen["disposition"])
        execution.event("medication_names_signed", **signed, medication_names_sha256=digest(names))
        execution.activity("pharmacist", "prescription_review")
        clarifications = list(execution.ed_prescribing_replies.values())
        evidence = {ref for lookup in execution.chart_search_receipts() for ref in lookup["record_refs"]}
        for item in clarifications:
            reply = item["reply"]
            if item["owner"] == "patient":
                evidence.update(reply.get("expressed_fact_ids") or ())
            else:
                evidence.update(reply.get("record_refs") or ())
                if reply.get("page_hash"):
                    evidence.add(reply["page_hash"])
        review_state = (tuple(sorted(names)), tuple(sorted(evidence)))
        review_input = {
            **context,
            "action": "review_medication_names",
            "clinical_context": execution.clinical_context(),
            "signed_medication_names": deepcopy(names),
            "signed_physician_reason": chosen["reason"],
            "signed_medication_rationales": deepcopy(rationales),
            "prescribing_clarifications": deepcopy(clarifications),
            "version_id": version_id,
        }
        if bound:
            review_input["signed_disposition"] = deepcopy(chosen["disposition"])
        if versions:
            review_input["repeat_review"] = (
                "Read the current signed rationale and the clarification receipts. Identify any remaining "
                "specific problem with the selected drug names for the problems they cite. "
                "Monitoring advice may accompany approval. Return a material unresolved concern explicitly."
                if bound
                else "Read the current signed rationale and the clarification receipts. Identify any remaining "
                "specific problem with the selected drug names for the assigned ED condition. "
                "Monitoring advice may accompany approval. Return a material unresolved concern explicitly."
            )
        review = execution.role_response("pharmacist", review_input, phase=f"prescribing_names_review_{revision}")
        signed.update(review=deepcopy(review), pharmacist_call=execution.calls[-1]["sequence"])
        versions.append(signed)
        execution.event("medication_names_reviewed", version_id=version_id, decision=review["decision"])
        if review["decision"] == "approve":
            issue_names(execution, version_id, names)
            approved = {"items": [{"name": name} for name in names]}
            execution.result["artifacts"]["final_prescription"] = deepcopy(approved)
            execution.result["artifacts"]["approved_medication_names"] = deepcopy(names)
            execution.result["artifacts"]["approved_medication_rationales"] = deepcopy(rationales)
            execution.ed_prescribing_phase = "closed"
            if bound:
                # The disposition signed with these names becomes its own locked OpenHIS record.
                execution.perform(
                    ed_destination.OPERATION, {"order_id": version_id, "code": signed["disposition"]["code"]}
                )
                execution.result["artifacts"]["ed_disposition"] = deepcopy(signed["disposition"])
            return approved
        execution.activity("doctor", "prescription_revision")
        drug_reasons = tuple(
            sorted(
                (
                    row["name"],
                    row.get("problem_id", ""),
                    " ".join(row["reason"].casefold().split()),
                    *(
                        tuple(row["cites"])
                        if "cites" in row
                        else (row["evidence"]["source_locator"], row["evidence"]["excerpt"])
                    ),
                )
                for row in rationales
            )
        )
        current_return = (
            review_state,
            drug_reasons,
            " ".join(chosen["reason"].casefold().split()),
            " ".join(review["reason"].casefold().split()),
            digest(signed.get("disposition")),
            *((digest(review["concerns"]),) if "concerns" in review else ()),
        )
        identical_rounds = identical_rounds + 1 if current_return == previous_return else 1
        previous_return = current_return
        if identical_rounds >= 3:
            execution.event(
                "medication_name_review_unresolved",
                version_id=version_id,
                reason=review["reason"],
                return_count=identical_rounds,
            )
            raise TechnicalWorkflowFailure(
                "repeated_pharmacy_exchange",
                "Doctor and pharmacist repeated the identical signature and return "
                "with unchanged evidence and rationale; no prescription approved",
            )
        context.update(
            returned_medication_names=deepcopy(names),
            pharmacist_return=deepcopy(review),
            prior_signed_reason=chosen["reason"],
            prior_signed_medication_rationales=deepcopy(rationales),
            review_followup="Address the specific return in the new signature. Search an available "
            "source if it can resolve the concern, or document the uncertainty and "
            "make your own choice about the current regimen.",
        )
        if bound:
            context["prior_signed_disposition"] = deepcopy(signed["disposition"])
    raise WorkflowFailure("The medication-name list has no final pharmacist approval")


def verified_medication_names(run: dict[str, Any], patient: str, encounter: str) -> dict[str, Any]:
    """Verify that native signed orders match the final physician and pharmacist decisions."""
    versions = run["artifacts"]["medication_name_versions"]
    calls = {call["sequence"]: call for call in run["calls"]}
    events = run["events"]
    signatures = {e["version_id"]: e for e in events if e["event"] == "medication_names_signed"}
    reviews = {e["version_id"]: e for e in events if e["event"] == "medication_names_reviewed"}
    positions = {e["call_sequence"]: e["sequence"] for e in events if e["event"] == "role_call"}
    require(
        bool(versions) and len(versions) == len(signatures) == len(reviews),
        "missing medication-name signature or approval record",
    )
    previous = None
    protocol = run["artifacts"].get("medication_name_review_protocol")
    for index, version in enumerate(versions):
        names = version["medication_names"]
        vid = version["version_id"]
        physician = calls[version["physician_call"]]
        pharmacist = calls[version["pharmacist_call"]]
        sig, review = signatures[vid], reviews[vid]
        if protocol in {SIGNED_LIST_PROTOCOL, medication_rationale.PROTOCOL}:
            require(
                bool(version.get("physician_reason"))
                and version["physician_reason"]
                == physician["response"].get("reason")
                == sig.get("physician_reason")
                == pharmacist["observation"].get("signed_physician_reason"),
                "pharmacy did not receive the signed rationale for this version",
            )
        require(
            str(version["patient_id"]) == patient
            and str(version["encounter_id"]) == encounter
            and version["supersedes"] == previous
            and (not index or vid != previous)
            and physician["status"] == pharmacist["status"] == "completed"
            and physician["role"] == "doctor"
            and pharmacist["role"] == "pharmacist"
            and physician["observation"]["action"] == "sign_medication_names"
            and not response_errors(physician["observation"], physician["response"])
            and decision_names(physician["response"]) == names
            and pharmacist["observation"]["action"] == "review_medication_names"
            and pharmacist["observation"]["signed_medication_names"] == names
            and pharmacist["observation"]["version_id"] == vid
            and pharmacist["response"] == version["review"]
            and sig["medication_names_sha256"] == digest(names)
            and positions[physician["sequence"]]
            < sig["sequence"]
            < positions[pharmacist["sequence"]]
            < review["sequence"]
            and review["decision"]
            == version["review"]["decision"]
            == ("approve" if index + 1 == len(versions) else "return"),
            "medication-name version differs from the physician signature or pharmacist review",
        )
        if protocol == medication_rationale.PROTOCOL:
            actual_input = physician["observation"]
            if actual_input.get("scenario_design") == DESIGN_V4:
                require(
                    physician.get("evidence_ledger", {}).get("entries") == actual_input.get("evidence")
                    and not response_errors(pharmacist["observation"], pharmacist["response"]),
                    "signed evidence or pharmacist concerns differ from the visible table",
                )
            else:
                sources = medication_rationale.visible_sources(actual_input)
                require(
                    actual_input.get("medication_rationale_sources") == sources,
                    "signed rationale evidence differs from the physician input",
                )
            rationales = signed_rationales(physician["response"], actual_input)
            require(
                rationales
                == version.get("medication_rationales")
                == sig.get("medication_rationales")
                == pharmacist["observation"].get("signed_medication_rationales"),
                "pharmacist did not receive the signed per-medication rationale for this version",
            )
        previous = vid
    require(
        # The review check requires a nonempty signed version list.
        run["artifacts"]["approved_medication_names"] == names  # pyright: ignore[reportUnboundVariable]
        # The review check requires a nonempty signed version list.
        and run["artifacts"]["final_prescription"] == {"items": [{"name": n} for n in names]},  # pyright: ignore[reportUnboundVariable]
        "final medication names differ from the approved version",
    )
    if protocol == medication_rationale.PROTOCOL:
        require(
            run["artifacts"].get("approved_medication_rationales") == versions[-1]["medication_rationales"],
            "final medication rationales differ from the approved version",
        )
    # The review check requires a nonempty signed version list.
    return verified_native_names(run, patient, encounter, previous, names)  # pyright: ignore[reportUnboundVariable]


def verified_native_names(
    run: dict[str, Any], patient: str, encounter: str, previous: Any, names: list[str]
) -> dict[str, Any]:
    """Bind signed names to issued OpenHIS product rows for this patient and encounter."""
    draft = receipt(run, "order.save", "order_id", previous)
    issued = receipt(run, "order.attest", "order_id", previous)
    ids = issued["data"]["native_ids"]
    require(
        draft["data"]["status"] == "draft"
        and issued["data"]["status"] == "signed"
        and [item["name"] for item in draft["data"]["named_items"]] == names
        and draft["data"]["native_ids"] == ids
        and len(set(ids)) == len(ids) == len(names),
        "issued order identities differ from the approved medication names",
    )
    draft_rows = draft["readback"]
    billing_quantity = draft["data"].get("billing_quantity")
    issued_rows = issued["readback"]
    issued_by_id = {str(row["requestId"]): row for row in issued_rows}
    require(
        [str(row["requestId"]) for row in draft_rows] == ids
        and len(issued_rows) == len(ids)
        and set(issued_by_id) == set(ids),
        "incomplete native medication readback",
    )
    for name, saved in zip(names, draft_rows, strict=True):
        issued_row = issued_by_id[str(saved["requestId"])]
        require(
            issued_row.get("productDefinitionId") == saved.get("productDefinitionId")
            and saved.get("productDefinitionId")
            and issued_row.get("adviceDisplayName") == name
            and str(issued_row.get("patientId")) == patient
            and str(issued_row.get("encounterId")) == encounter
            and issued_row.get("statusEnum") in VALID_SIGNED_REQUEST_STATES
            and issued_row.get("reqAuthoredTime")
            and issued_row.get("prescriptionNo"),
            "native medication is unsigned, or differs from the approved product or encounter",
        )
        require(
            all(issued_row.get(field) in (None, "") for field in ("dose", "doseUnitCode", "methodCode", "rateCode")),
            "name-only order includes dosage, route or frequency",
        )
        if billing_quantity is not None:
            require(
                billing_quantity == {"value": 1, "unit": "catalogue_unit", "source": "system_default"}
                and saved.get("unitCode")
                and issued_row.get("unitCode") == saved["unitCode"]
                and saved.get("quantity") == issued_row.get("quantity") == billing_quantity["value"],
                "native billing quantity differs from the system default",
            )
    return {
        "order_id": previous,
        "medication_names": [issued_by_id[identifier]["adviceDisplayName"] for identifier in ids],
        "native_request_ids": ids,
    }
