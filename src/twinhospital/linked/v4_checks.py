"""Verify the cited v4 visit using the journaled calls, source keys and saved note versions."""

from __future__ import annotations

from twinhospital.linked import emergency, evidence_ledger, note_fields, v4_responses
from twinhospital.linked.contracts import WorkflowFailure, digest
from twinhospital.linked.fulfilment import verified_lines
from twinhospital.linked.native_accounts import (
    ADDITIONAL_PATHS,
    NO_HOSPITAL_WRITE,
    WRITE_ACCOUNTS,
    WRITE_PATHS,
    matches_session,
)
from twinhospital.linked.native_his import ROLE_SETTINGS, NativeError
from twinhospital.linked.native_pharmacy import OPERATORS
from twinhospital.linked.soap_visit_v4 import assessment_problem_id


def _changed_calls(run):
    return [c for c in run["calls"] if c["observation"]["action"] in v4_responses.INSTRUCTIONS]


def _completed(run, *actions):
    return [c for c in _changed_calls(run) if c["status"] == "completed" and c["observation"]["action"] in actions]


def _visible(call):
    return {entry["id"] for entry in call["evidence_ledger"]["entries"]}


def _cited(rows, visible):
    return all(note_fields.citations(row["cites"], visible) == row["cites"] for row in rows)


def evidence_table_matches_inputs(run):
    calls = _changed_calls(run)
    required = {"document", "finalize_note", "sign_medication_names", "review_medication_names"}
    doc = run["conditions"]["documentation"]["workflow"]
    if doc in ("brief_to_note", "postvisit"):
        required.add("write_brief" if doc == "brief_to_note" else "dictate_addendum")
    if run["conditions"]["prescription"]["workflow"] != "physician_prescribing":
        required.add("propose_medication_names")
    reached = {c["observation"]["action"] for c in calls}
    journal = {e["call_sequence"]: e for e in run["events"] if e["event"] == "role_call"}
    if required != reached or set(journal) != {c["sequence"] for c in run["calls"]}:
        return False
    for c in calls:
        obs = c["observation"]
        rows = c["evidence_ledger"]["entries"]
        if (
            not rows
            or rows != obs["evidence"]
            or len(_visible(c)) != len(rows)
            or c["observation_hash"] != journal[c["sequence"]]["observation_hash"]
            or c["observation_hash"] != digest(obs)
        ):
            return False
        if any(
            not all(isinstance(row[k], str) and row[k] for k in ("id", "text", "source"))
            or set(row) - {"id", "source", "text", "hours_from_arrival", "links", "status", "said_at"}
            for row in rows
        ):
            return False
    return True


def note_items_cite_visible_evidence(run):
    artifacts = run["artifacts"]
    problems = artifacts["recorded_problems"]
    calls = {c["sequence"]: c for c in _completed(run, "document", "finalize_note")}
    versions = artifacts["note_versions"][:-1]
    if not problems or not versions or not any(c["observation"]["action"] == "document" for c in calls.values()):
        return False
    for c in calls.values():
        if c["observation"]["action"] == "document":
            rows = (r for _, _, r in note_fields.iter_items(c["response"]["content"], problems))
            if not _cited(rows, _visible(c)):
                return False
    for version in versions:
        author = calls[version["author_call"]]
        rows = (r for _, _, r in note_fields.iter_items(version["content"]["items"], problems))
        if author["role"] != version["author_role"] or not _cited(rows, _visible(author)):
            return False
    confirmed = artifacts["confirmed_soa_note"]
    final = _completed(run, "finalize_note")[-1]
    return (
        final["role"] == "doctor"
        and confirmed["content"]["items"]
        == versions[-1]["content"]["items"]
        == artifacts["attested_note"]["content"]["items"]
        and _cited((r for _, _, r in note_fields.iter_items(confirmed["content"]["items"], problems)), _visible(final))
    )


def dictation_items_cite_sources(run):
    mode = run["conditions"]["documentation"]["workflow"]
    expected = {"manual_documentation": [], "brief_to_note": ["write_brief"], "postvisit": ["dictate_addendum"]}[mode]
    calls = _completed(run, "write_brief", "dictate_addendum")
    if not _completed(run, "document") or [c["observation"]["action"] for c in calls] != expected:
        return False
    for c in calls:
        action = c["observation"]["action"]
        content = c["response"]["content"]
        field = "clinical_brief" if action == "write_brief" else "clinical_addendum"
        if (
            c["role"] != "doctor"
            or c["response"]["action"] != field
            or run["artifacts"][field] != content
            or not isinstance(content["items"], list)
            or (not content["items"] and action == "write_brief")
            or not _cited(content["items"], _visible(c))
        ):
            return False
    return True


def links_resolve_to_case_ids(run):
    artifacts = run["artifacts"]
    case_keys = artifacts["evidence_case_keys"]
    # Bind every derived edge to the item its author actually submitted. A scribe can see a BR
    # without its F leaves, so those private parent edges must still agree with the physician's call.
    edges = {}
    for c in _completed(run, "write_brief", "dictate_addendum"):
        prefix = "BR" if c["observation"]["action"] == "write_brief" else "AD"
        edges.update({f"{prefix}{i}": item["cites"] for i, item in enumerate(c["response"]["content"]["items"], 1)})
    for _, _, row in note_fields.iter_items(
        artifacts["confirmed_soa_note"]["content"]["items"], artifacts["recorded_problems"]
    ):
        edges[row["id"]] = row["cites"]
    mixed = evidence_ledger.mixed_unknown_turns(run["calls"], run["events"])
    unknown = {
        f"T{turn['sequence']}"
        for turn in artifacts["transcript"]
        if turn["speaker_role"] == "patient" and evidence_ledger.unknown_turn(turn, mixed)
    }
    calls = _changed_calls(run)
    if not case_keys or not calls or not edges:
        return False
    for c in calls:
        record = c["evidence_ledger"]
        roots, links = record["keys"], record["links"]
        if not record["entries"] or not roots or set(roots) & set(links):
            return False
        obs = c["observation"]
        context = obs.get("clinical_context") or obs
        intake = {r["fact_id"] for r in (context.get("handoff") or {}).get("facts", [])}
        for entry in record["entries"]:
            node = entry["id"]
            if node.startswith("I"):
                parents = entry["links"]
                if len(parents) != 1 or case_keys[parents[0]] not in intake:
                    return False
            if entry.get("links") != links.get(node) or not evidence_ledger.resolve(node, record):
                return False
        for node, parents in links.items():
            expected = ["F" + node[1:]] if node.startswith("I") else edges[node]
            if parents != expected or not evidence_ledger.resolve(node, record):
                return False
        if any(key != (node if node in unknown else case_keys.get(node)) for node, key in roots.items()):
            return False
    return True


def assessment_covers_recorded_problems(run):
    artifacts = run["artifacts"]
    problems = artifacts["recorded_problems"]
    ids = [p["problem_id"] for p in problems]
    confirmed = artifacts["confirmed_soa_note"]["content"]["items"]["Assessment"]
    signed = artifacts["attested_note"]["content"]["items"]["Assessment"]
    author = _completed(run, "finalize_note")[-1]
    return (
        bool(ids)
        and len(set(ids)) == len(ids)
        and set(signed) == set(ids)
        and confirmed == signed
        and all(
            isinstance(signed[p], list)
            and signed[p]
            and _cited(signed[p], _visible(author))
            and all(r["id"] == f"A:{p}:{n}" and r["text"].strip() for n, r in enumerate(signed[p], 1))
            for p in ids
        )
    )


def review_changes_applied(run):
    artifacts = run["artifacts"]
    problems, versions = artifacts["recorded_problems"], artifacts["note_versions"]
    calls = _completed(run, "document", "finalize_note")
    reviews = iter(artifacts["note_reviews"])
    confirmed, rewrite = False, True
    version = 0
    current = None
    for c in calls:
        obs, response = c["observation"], c["response"]
        if confirmed:
            return False
        if obs["action"] == "document":
            if not rewrite or obs["previous_draft"] != current:
                return False
            expected = note_fields.note_content(response["content"], problems, _visible(c), obs.get("output_limits"))
            rewrite = False
        else:
            record = next(reviews)
            if (
                rewrite
                or c["role"] != "doctor"
                or obs["content"] != current
                or obs["version"] != version
                or record["reviewed_version"] != version
                or record["content_hash"] != digest(current)
                or record["response"] != response
                or record["decision"] != response["decision"]
            ):
                return False
            if response["decision"] != "revise":
                if record["revision_saved"]:
                    return False
                confirmed = response["decision"] == "accept"
                rewrite = response["decision"] == "reject"
                if not (confirmed or rewrite):
                    return False
                continue
            expected = v4_responses.reviewed_note(obs, response["changes"], problems)
            confirmed = response["finalized"] is True
            if record["revision_saved"] is False:
                if current is None or any(current.get(k) != v for k, v in expected.items()):
                    return False
                continue
            if record["revision_saved"] is not True:
                return False
        stored = versions[version]
        version += 1
        current = stored["content"]
        if (
            stored["author_call"] != c["sequence"]
            or stored["author_role"] != c["role"]
            or stored["version"] != version
            or any(current.get(key) != value for key, value in expected.items())
        ):
            return False
    locked = artifacts["attested_note"]
    body = emergency.stored_note_body(emergency.receipt(run, "note.attest")["readback"])
    return (
        confirmed
        and current is not None
        and next(reviews, None) is None
        and len(versions) == version + 1
        and artifacts["confirmed_soa_note"]["version"] == version
        and artifacts["confirmed_soa_note"]["content"] == current
        and locked["version"] == version + 1
        and locked["content"] == versions[-1]["content"] == body
        and current["items"] == body["items"]
    )


def signed_names_cite_evidence(run):
    artifacts = run["artifacts"]
    assessment = artifacts["confirmed_soa_note"]["content"]["items"]["Assessment"]
    calls = {c["sequence"]: c for c in _completed(run, "sign_medication_names", "review_medication_names")}
    versions = artifacts["medication_name_versions"]
    if not versions:
        return False
    for version in versions:
        c = calls[version["physician_call"]]
        obs = c["observation"]
        rows = c["response"]["medications"]
        pharmacist = calls[version["pharmacist_call"]]
        if (
            not rows
            or not _cited(rows, _visible(c))
            or c["role"] != "doctor"
            or pharmacist["role"] != "pharmacist"
            or c["response"]["action"] != "sign_medication_names"
            or rows != version["medication_rationales"]
            or [r["name"] for r in rows] != version["medication_names"]
            or pharmacist["observation"]["signed_medication_rationales"] != rows
        ):
            return False
        for row in rows:
            problem = assessment_problem_id(
                row["problem_id"], artifacts["recorded_problems"], obs.get("assigned_problem")
            )
            if row["problem_id"] not in obs["allowed_problem_ids"] or not assessment.get(problem):
                return False
    return artifacts["approved_medication_rationales"] == versions[-1]["medication_rationales"]


def write_account_details(run):
    """Join each write to its login and every exposed author field. Keep the evidence source for review."""
    events = run["events"]
    intents = {e["request_id"]: e for e in events if e["event"] == "business_request_intent"}
    accounts = run["fulfilment"]["write_accounts"]
    doctor = next(
        e["response"]["data"]["signatory_id"]
        for e in events
        if e["event"] == "business_operation"
        and e["operation"] == "personnel.registry"
        and e["response"].get("readback_verified") is True
    )
    details = []
    observed = set()
    finished = set()
    for event in events:
        if event["event"] != "business_operation":
            continue
        finished.add(event["request_id"])
        op = event["operation"]
        response = event["response"]
        scope = intents[event["request_id"]]["scope"]
        logs = accounts.get(scope["idempotency_key"], [])
        if op not in WRITE_ACCOUNTS:
            if logs or op not in NO_HOSPITAL_WRITE:
                raise ValueError("Unclassified native write")
            continue
        account = WRITE_ACCOUNTS[op]
        ok = (
            event["role"] == scope["role"]
            and scope["actor_id"] == event["role"] + "-1"
            and intents[event["request_id"]]["operation"] == op
        )
        roles = (
            {"doctor", "scribe"}
            if op in {"note.save", "note.revise"}
            else {"registration.create": {"administrator", "cashier"}, **{k: {v[0]} for k, v in OPERATORS.items()}}.get(
                op, {"doctor"}
            )
        )
        ok = ok and event["role"] in roles and all(matches_session(row, account, doctor) for row in logs)
        if response.get("readback_verified") is not True:
            if any(
                next_event.get("operation") == op
                and next_event["event"] == "business_operation"
                and next_event["sequence"] > event["sequence"]
                and next_event["response"].get("readback_verified") is True
                and intents[next_event["request_id"]]["scope"]["idempotency_key"] == scope["idempotency_key"]
                for next_event in events
            ):
                continue
            # An unsuccessful transport has unknown effects; never claim a successful account check for it.
            details.append({"operation": op, "source": "unconfirmed_write", "verified": False})
            continue
        observed.add(op)
        ok = (
            ok
            and response.get("native_effect") is True
            and response.get("status") in {"ok", "executed", "replayed"}
            and WRITE_PATHS[op] in {row["path"] for row in logs}
        )
        sources = {"authenticated_role_session"}
        rb = response["readback"]
        if op == "registration.create":
            cashier = rb.get("registration", {}).get("cashierName") or next(
                (r["cashierName"] for r in logs if "cashierName" in r), None
            )
            sources.add("registration.cashierName")
            ok = (
                ok
                and bool(cashier)
                and all(
                    row.get("name")
                    and cashier
                    in {row["name"], row["name"] + row.get("surname", ""), row.get("surname", "") + row["name"]}
                    for row in logs
                )
            )
        for row in logs:
            ok = ok and (row["path"] == WRITE_PATHS[op] or row["path"] in ADDITIONAL_PATHS.get(op, ()))
            if row["path"] in {"/document/save", "/document/submit"}:
                summary = row.get("document") or {}
                ok = (
                    ok
                    and bool(summary.get("id"))
                    and all(str(summary.get(field)) == row["user_id"] for field in ("createdBy", "updatedBy"))
                )
                if rb.get("id"):
                    ok = ok and str(summary.get("id")) == str(rb["id"])
                sources.update(("createdBy", "updatedBy"))
        if op.startswith("note.") or op == "encounter.record_disposition":
            for field in ("createdBy", "updatedBy"):
                if field in rb:
                    ok = ok and all(str(rb[field]) == row["user_id"] for row in logs)
                    sources.add(field)
        if op in {"order.attest", "order.save"}:
            ok = ok and bool(rb)
            for row in rb:
                for field in ("authoredById", "signedById"):
                    if row.get(field) is not None or (field == "authoredById" and op == "order.attest"):
                        sources.add(field)
                        ok = ok and str(row.get(field)) == doctor
        if op == "encounter.begin_consultation":
            sources.add("doctorId")
            recorded = rb.get("doctorId") or next((r["doctorId"] for r in logs if "doctorId" in r), None)
            ok = ok and recorded is not None and str(recorded) == doctor
        if op == "charge.settle":
            sources.add("cashierUserId")
            ok = (
                ok
                and bool(rb["charges"])
                and all(str(r["cashierUserId"]) == ROLE_SETTINGS["cashier"][2] for r in rb["charges"])
            )
        if op.startswith("dispense."):
            sources.add("preparerPractitionerName + candidate directory")
            candidate = rb["preparer_candidate"]
            ok = ok and candidate["id"] == ROLE_SETTINGS["pharmacist_preparer"][2] and candidate["name"] and rb["lines"]
            ok = ok and all(r["preparerPractitionerName"] == candidate["name"] for r in rb["lines"])
        details.append(
            {"operation": op, "request_id": event["request_id"], "source": sorted(sources), "verified": bool(ok)}
        )
    required = set(WRITE_ACCOUNTS) - {"note.revise", *OPERATORS}
    if run["fulfilment"]["status"] == "completed":
        required.update(set(OPERATORS) - {"dispense.read"})
        final = next(
            e["response"]["readback"]
            for e in reversed(events)
            if e["event"] == "business_operation" and e["operation"] == "dispense.read"
        )
        details.append(
            {
                "operation": "dispense.issue",
                "source": ["dispenserPractitionerId", "dispensingPractitionerName"],
                "verified": bool(final["lines"])
                and all(
                    r["dispensingPractitionerName"]
                    and str(r["dispenserPractitionerId"]) == ROLE_SETTINGS["pharmacist"][2]
                    for r in final["lines"]
                ),
            }
        )
    if not required <= observed:
        raise ValueError("Missing designated-account write evidence")
    if any(e["operation"] not in NO_HOSPITAL_WRITE and request not in finished for request, e in intents.items()):
        raise ValueError("Native write intent has no matching outcome")
    if set(accounts) - {e["scope"]["idempotency_key"] for e in intents.values()}:
        raise ValueError("Native write has no matching trace request")
    return details


def writes_use_designated_accounts(run):
    return all(d["verified"] for d in write_account_details(run))


def pharmacy_two_person_dispense(run):
    events = run["events"]
    (locked,) = (
        i
        for i, e in enumerate(events)
        if e["event"] == "business_operation"
        and e["operation"] == "note.attest"
        and e["response"]["readback_verified"] is True
        and e["response"]["readback"]["status"] == "LOCKED"
    )
    (closed,) = (i for i, e in enumerate(events) if e["event"] == "ed_encounter_closed")
    first = next(i for i, e in enumerate(events) if e.get("operation") in OPERATORS)
    if not locked < closed < first or any(e["event"] == "role_call" for e in events[first:]):
        return False
    if {e["call_sequence"] for e in events[:first] if e["event"] == "role_call"} != {
        c["sequence"] for c in run["calls"]
    }:
        return False
    receipts = {}
    closure = run["artifacts"]["ed_closure"]
    expected_hash = digest({"order_id": closure["order_id"]})
    intents = {}
    outcomes = {}
    operations = iter(OPERATORS)
    expected_op = next(operations)
    for e in events[first:]:
        op = e.get("operation")
        if op not in OPERATORS:
            continue
        if e["event"] == "business_request_intent":
            scope = e["scope"]
            if (
                op != expected_op
                or e["payload_hash"] != expected_hash
                or not scope["idempotency_key"]
                or scope["role"] != OPERATORS[op][0]
                or scope["actor_id"] != scope["role"] + "-1"
                or any(scope[k] != run[k] for k in ("run_id", "case_id", "patient_id", "encounter_id"))
            ):
                return False
            intents[e["request_id"]] = op
        if e["event"] == "business_request_outcome":
            if intents.get(e["request_id"]) != op or e["request_id"] in outcomes:
                return False
            outcomes[e["request_id"]] = e
        if e["event"] != "business_operation":
            continue
        if intents.pop(e["request_id"]) != op or e["payload_hash"] != expected_hash:
            return False
        response = e["response"]
        outcome = outcomes.pop(e["request_id"])
        if response.get("readback_verified") is not True:
            if response.get("error_type") != "NativeTransportError" or outcome["status"] != "unresolved_exception":
                return False
            continue
        if outcome["status"] != "response_observed" or outcome["response_hash"] != digest(response):
            return False
        if op in receipts or e["role"] != OPERATORS[op][0] or response["status"] not in {"ok", "executed", "replayed"}:
            return False
        if op != "dispense.read" and response.get("native_effect") is not True:
            return False
        receipts[op] = response["readback"]
        expected_op = next(operations, None)
    signed = emergency.receipt(run, "order.attest", "order_id", closure["order_id"])["readback"]
    return (
        not intents
        and not outcomes
        and list(receipts) == list(OPERATORS)
        and run["fulfilment"]["order_id"] == closure["order_id"]
        and receipts["charge.settle"]["payment_id"] == run["fulfilment"]["payment_id"]
        and verified_lines(receipts, signed, closure["encounter_id"]) == run["fulfilment"]["lines"]
    )


CLINICAL_CHECKS = (
    evidence_table_matches_inputs,
    note_items_cite_visible_evidence,
    links_resolve_to_case_ids,
    dictation_items_cite_sources,
    assessment_covers_recorded_problems,
    review_changes_applied,
    signed_names_cite_evidence,
)
PHARMACY_VALIDATORS = (writes_use_designated_accounts, pharmacy_two_person_dispense)
PHARMACY_CHECKS = {check.__name__ for check in PHARMACY_VALIDATORS}
CHECKS = (*CLINICAL_CHECKS, *PHARMACY_VALIDATORS)


def execution_checks(run, checks=CHECKS):
    results = {}
    for check in checks:
        if check is pharmacy_two_person_dispense and (run.get("fulfilment") or {}).get("status") != "completed":
            continue
        try:
            results[check.__name__] = bool(check(run))
        except (
            AttributeError,
            IndexError,
            KeyError,
            TypeError,
            ValueError,
            StopIteration,
            WorkflowFailure,
            NativeError,
        ):
            results[check.__name__] = False
    return results


def pharmacy_checks(run):
    return execution_checks(run, PHARMACY_VALIDATORS)
