"""Ward replay: an animated page that follows one case through the 27 workflows.

`events` reads the final runs of one case from a post-run selection. For each workflow it keeps, in log order, the
role actions, OpenHIS operations and visit markers with their decisions and readback flags, and the disposition
category. A pharmacist return carries the names added or removed in the next signed version. No dialogue or note
text is included. `render` checks that every flow passes through the visit stages in order
and writes one self-contained HTML page. The page embeds the events, so it is as restricted as the runs.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import itertools
import json
import os
import re
from collections.abc import Mapping, Sequence
from importlib import resources
from pathlib import Path
from typing import Any

from twinhospital.linked import emergency, scenario_design

# Plan letter and code task of each factor, in visit order.
TASKS = (("A", "preconsult"), ("B", "documentation"), ("C", "prescription"))
ROLES = frozenset("doctor patient scribe rx_ai preconsult_ai pharmacist".split())
# Role actions the page names; any other action is shown as a generic role action.
ACTIONS = frozenset(
    """
    ask answer summary report_read clinical_brief clinical_addendum draft propose_medication_names
    sign_medication_names review_medication_names end_interview assessment_complete request_available_sources
    search_formulary accept revise reject edit approve return finalize_note read_history read_opening_summary
    first_intake_followup review_note document collect prepare_consultation read_opening_ips record_diagnosis
    interview request_ed_source_inventory confirm correct finalize revise_draft replace
    """.split()
)
DECISIONS = frozenset("approve return accept revise reject edit correct finalize".split())
# Runtime receipts are verified separately and must never count as native writes.
RUNTIME = frozenset({"queue.enter", "handoff.save", "handoff.read"})
PHARMACY = ("charge.settle", "dispense.prepare", "dispense.issue", "dispense.read")
WRITES = frozenset(
    """
    registration.create encounter.begin_consultation consultation.save
    note.save note.revise order.save order.attest encounter.record_disposition note.attest
    """.split()
)
# Visit markers and the actor each one belongs to.
MARKERS = {
    "shared_intake_prepared": "preconsult_ai",
    "ed_results_released": "his",
    "soa_note_confirmed": "doctor",
    "note_returned_for_revision": "doctor",
    "soap_plan_written": "his",
    "ed_encounter_closed": "his",
}
# The last event of consultation intake, the interview, documentation and prescribing.
STAGE_ENDS = ("encounter.begin_consultation", "consultation.save", "soa_note_confirmed", "encounter.record_disposition")
CLOSING = (
    "order.save",
    "order.attest",
    "encounter.record_disposition",
    "note.revise",
    "soap_plan_written",
    "note.attest",
    "ed_encounter_closed",
)
FLOWS = tuple(f"A{a}-B{b}-C{c}" for a, b, c in itertools.product((1, 2, 3), repeat=3))

Event = dict[str, Any]


def flow_key(conditions: Mapping[str, str]) -> str:
    """The plan levels of one assignment, such as A3-B2-C1, from its code workflows."""
    return "-".join(f"{letter}{scenario_design.WORKFLOWS[task].index(conditions[task]) + 1}" for letter, task in TASKS)


def prescription_change(version: int, before: list[str], after: list[str]) -> dict[str, Any]:
    """Compare exact catalogue names in consecutive signed versions, retaining signing order."""
    return {
        "from_version": version,
        "added": [name for name in after if name not in before],
        "removed": [name for name in before if name not in after],
    }


def run_events(run: Mapping[str, Any]) -> list[Event]:
    """The replay events of one run record, in log order."""
    pharmacy = (run.get("fulfilment") or {}).get("status")
    accounts: Mapping[str, str] = {}
    if pharmacy == "completed" or (run.get("fulfilment") or {}).get("write_accounts"):
        from twinhospital.linked import v4_checks
        from twinhospital.linked.native_accounts import WRITE_ACCOUNTS

        checks = v4_checks.pharmacy_checks(run)
        if pharmacy == "completed" and not (
            checks.get("pharmacy_two_person_dispense") and checks.get("writes_use_designated_accounts")
        ):
            raise ValueError("Cannot replay completed dispensing without verified lines and account evidence.")
        if checks.get("writes_use_designated_accounts"):
            accounts = WRITE_ACCOUNTS
    calls = {call["sequence"]: call for call in run["calls"]}
    versions = (run.get("artifacts") or {}).get("medication_name_versions", ())
    changes = {}
    for number, (returned, successor) in enumerate(itertools.pairwise(versions), 1):
        if returned["review"]["decision"] == "return":
            if successor["supersedes"] != returned["version_id"]:
                raise ValueError("The next signed prescription does not supersede the returned version.")
            changes[returned["pharmacist_call"]] = prescription_change(
                number, returned["medication_names"], successor["medication_names"]
            )
    events: list[Event] = []
    for record in run["events"]:
        name = record["event"]
        if name == "role_call" and record.get("status") == "completed":
            call = calls[record["call_sequence"]]
            if call["role"] not in ROLES:
                raise ValueError(f"Unknown role {call['role']!r} in run {run['run_id']}.")
            response, observation = call.get("response") or {}, call.get("observation") or {}
            if observation.get("action") == "finalize_note":
                action = "finalize_note"
            elif call.get("phase") == "opening_ips_reading":
                action = "read_opening_summary"
            else:
                action = response.get("action") or observation.get("action") or "role_action"
            event: Event = {
                "seq": int(record["sequence"]),
                "who": call["role"],
                "act": action if action in ACTIONS else "role_action",
                "kind": "role",
            }
            decision = response.get("decision")
            if isinstance(decision, str) and decision in DECISIONS:
                event["decision"] = decision
            if record["call_sequence"] in changes:
                if (call["role"], action, decision) != ("pharmacist", "review_medication_names", "return"):
                    raise ValueError("The signed prescription does not match its pharmacist return event.")
                event["prescription_change"] = changes[record["call_sequence"]]
        elif name == "business_request_outcome":
            operation = record["operation"]
            if operation in PHARMACY:
                # Only the verified attempt is shown. The v4 check above reconciles transport retries.
                if pharmacy != "completed" or record.get("readback_verified") is not True:
                    continue
            elif operation not in WRITES and operation not in RUNTIME:
                continue
            local = operation in RUNTIME
            native_write = not local and operation != "dispense.read"
            if native_write and "native_effect" in record and record["native_effect"] is not True:
                raise ValueError(f"Unexpected native effect for {operation}.")
            event = {
                "seq": int(record["sequence"]),
                "who": "system" if local else "his",
                "act": operation,
                "kind": "runtime" if local else "his",
            }
            if operation in accounts:
                event["verified_account"] = accounts[operation]
            if record.get("readback_verified") is True:
                event["verified"] = True
        elif name in MARKERS:
            event = {"seq": int(record["sequence"]), "who": MARKERS[name], "act": name, "kind": "marker"}
            if name == "ed_encounter_closed" and run.get("native_complete") is True:
                event["verified"] = True
                if pharmacy in ("disabled", "not_completed"):
                    event["fulfilment"] = pharmacy
            if name == "ed_results_released":
                event["wave"] = record.get("stage") if record.get("stage") in ("presentation", "reassessment") else ""
            if name == "shared_intake_prepared":
                event["shared"] = record.get("source_run_id") != run["run_id"]
        else:
            continue
        events.append(event)
    return events


def check_flow(key: str, events: Sequence[Event]) -> None:
    """Refuse a flow that the page cannot place in the visit stages."""
    acts = [event["act"] for event in events]
    sequence = [event["seq"] for event in events]
    if sequence != sorted(set(sequence)):
        raise ValueError(f"{key}: events are not in log order.")
    once = (*STAGE_ENDS[:3], "note.attest", "ed_encounter_closed")
    if any(acts.count(act) != 1 for act in once) or "encounter.record_disposition" not in acts:
        raise ValueError(f"{key}: a visit stage is missing or repeated.")
    ends = [acts.index(act) for act in STAGE_ENDS]
    reviews = [i for i, act in enumerate(acts) if act == "review_medication_names"]
    if not 0 < ends[0] < ends[1] < ends[2] < ends[3] or not reviews or reviews[0] < ends[2]:
        raise ValueError(f"{key}: the visit stages are out of order.")
    tail = tuple(acts[reviews[-1] + 1 :])
    if tail not in (CLOSING, CLOSING + PHARMACY):
        raise ValueError(f"{key}: the visit does not close after the last pharmacist review.")
    if any(act in PHARMACY for act in acts[: reviews[-1]]):
        raise ValueError(f"{key}: dispensing starts before closure.")
    if events[reviews[-1]].get("decision") != "approve":
        raise ValueError(f"{key}: no final pharmacist approval.")
    if {"ask", "answer"} & set(acts[ends[1] + 1 :]):
        raise ValueError(f"{key}: the interview continues after the diagnosis.")
    for event in events:
        act, kind = event["act"], event["kind"]
        # Legacy v3 extracts labelled gateway receipts as "his". The viewer normalizes them by operation.
        if act in RUNTIME:
            if kind not in ("his", "runtime") or event.get("verified") is not True:
                raise ValueError(f"{key}: a runtime operation was not read back.")
        elif act in WRITES or act in PHARMACY:
            if kind != "his" or event.get("verified") is not True:
                raise ValueError(f"{key}: an OpenHIS operation was not read back.")
        elif kind in ("his", "runtime"):
            raise ValueError(f"{key}: unknown operation {act}.")


def check_flows(flows: Mapping[str, Sequence[Event]]) -> None:
    if sorted(flows) != sorted(FLOWS):
        raise ValueError("The replay needs one completed run under each of the 27 workflows.")
    for key in FLOWS:
        check_flow(key, flows[key])


def selected_events(entry: Mapping[str, Any], run: dict[str, Any]) -> list[Event]:
    """Consult only the selected v4 batch's own local pharmacy record, when available."""
    if entry.get("run_id") and entry["run_id"] != run.get("run_id"):
        raise ValueError("The run identifier differs from the selection.")
    if run.get("scenario_design") != emergency.DESIGN_V4 or not entry.get("batch"):
        return run_events(run)
    batch = next((p for p in Path(entry["path"]).parents if p.name == entry["batch"]), None)
    if batch is None:
        return run_events(run)
    from twinhospital.handoff import pharmacy_fulfilment

    stored = pharmacy_fulfilment.stored_results(batch, run_id=run["run_id"])
    trace, source = pharmacy_fulfilment.effective_trace(run, stored)
    events = run_events(trace)
    if source == "after_the_fact":
        for event in events:
            if event["act"] == "ed_encounter_closed" or event["act"] in PHARMACY:
                event["fulfilment_source"] = source
    return events


def replay_events(selection: Mapping[str, Any], case_id: str) -> dict[str, Any]:
    """Replay events and dispositions of one case's 27 final runs in a post-run selection."""
    flows: dict[str, list[Event]] = {}
    disposition: dict[str, str] = {}
    for entry in selection["final"]:
        if entry["case_id"] != case_id:
            continue
        key = flow_key(selection["conditions"][entry["config_id"]])
        if entry["status"] != "completed":
            raise ValueError(f"{key} has no completed run for this case; choose a case whose 27 runs all completed.")
        run = json.loads(Path(entry["path"]).read_bytes())
        if run["case_id"] != case_id or run.get("native_complete") is not True or not run.get("workflow_complete"):
            raise ValueError(f"{key}: the run is not a complete native run of this case.")
        own = run["conditions"]
        if flow_key({task: own[task]["workflow"] for _, task in TASKS}) != key:
            raise ValueError(f"{key}: the run record names other conditions than the selection.")
        if key in flows:
            raise ValueError(f"{key} appears twice for this case.")
        flows[key] = selected_events(entry, run)
        code = ((run.get("artifacts") or {}).get("ed_disposition") or {}).get("code")
        if code:
            disposition[key] = code
    check_flows(flows)
    return {"flows": {key: flows[key] for key in FLOWS}, "disposition": dict(sorted(disposition.items()))}


def _asset(name: str) -> str:
    return resources.files(__name__).joinpath(name).read_text(encoding="utf-8").replace("\r\n", "\n")


def render(data: Mapping[str, Any], record_page: str | None = None) -> str:
    """The page for checked replay events. With `record_page`, each step links to RECORD#flow/WORKFLOW/STAGE."""
    flows, disposition = data["flows"], data.get("disposition") or {}
    check_flows(flows)
    payload = json.dumps(
        {"flows": flows, "disposition": disposition, "recordPage": record_page},
        ensure_ascii=True,
        separators=(",", ":"),
    )
    # A catalogue name can contain a literal '<'. Keep it inside the embedded JSON string.
    payload = payload.replace("<", "\\u003c")
    script, style, page = _asset("page.js"), _asset("page.css"), _asset("page.html")
    if "</script" in script.lower() or "</style" in style.lower():
        raise ValueError("A page asset closes its own element.")

    def image_url(name: str) -> str:
        image = resources.files(__name__).joinpath(name).read_bytes()
        return "data:image/webp;base64," + base64.b64encode(image).decode()

    # The checked-in page is a runnable fictional example. Replace its local assets and demo
    # in one pass so that neither user-supplied text nor the inlined script is templated again.
    digest = base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode()
    data_tag = '<script type="application/json" id="data">'
    values = {
        "script-src 'self'": f"script-src 'sha256-{digest}'",
        "style-src 'self' 'unsafe-inline'": "style-src 'unsafe-inline'",
        "img-src 'self'": "img-src data:",
        '<link rel="stylesheet" href="page.css">': f"<style>{style}</style>",
        data_tag + "</script>": data_tag + payload + "</script>",
        '<script src="demo.js"></script>': "",
        '<script src="page.js"></script>': f"<script>{script}</script>",
    }
    for name in ("floor.webp", "floor_night.webp", "sprites.webp", "people.webp"):
        values[f'"{name}"'] = f'"{image_url(name)}"'
    if any(page.count(token) != 1 for token in values):
        raise ValueError("The page needs each local asset and policy directive once.")
    return re.sub("|".join(map(re.escape, values)), lambda match: values[match.group()], page)


def write_private(path: Path, text: str) -> None:
    path = path.resolve()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(text)
    os.replace(temporary, path)


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="python -m twinhospital.tools.ward_replay", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    events = commands.add_parser("events", help="Extract the replay events of one case from a post-run selection.")
    events.add_argument("--selection", type=Path, required=True, help="selection.private.json from post_run_analysis")
    events.add_argument("--case", required=True, help="Case ID whose 27 final runs all completed")
    events.add_argument("--output", type=Path, required=True, help="Private JSON file to write")
    page = commands.add_parser("render", help="Write the replay page for an events file.")
    page.add_argument("--events", type=Path, required=True, help="Output of the events command")
    page.add_argument("--output", type=Path, required=True, help="Private HTML file to write")
    page.add_argument("--record-page", help="URL of a full-record page; steps link to URL#flow/WORKFLOW/STAGE")
    args = parser.parse_args(argv)
    if args.command == "events":
        data = replay_events(json.loads(args.selection.read_bytes()), args.case)
        write_private(args.output, json.dumps(data, ensure_ascii=False, indent=1))
    else:
        data = json.loads(args.events.read_bytes())
        write_private(args.output, render(data, args.record_page))
    print(json.dumps({"flows": len(data["flows"]), "events": sum(map(len, data["flows"].values()))}))
