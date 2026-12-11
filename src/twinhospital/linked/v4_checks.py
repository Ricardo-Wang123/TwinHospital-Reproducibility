"""Verify the cited v4 visit using the journaled calls, source keys and saved note versions."""

from __future__ import annotations

from twinhospital.linked import emergency, evidence_ledger, note_fields, v4_responses
from twinhospital.linked.contracts import WorkflowFailure, digest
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


CHECKS = (
    evidence_table_matches_inputs,
    note_items_cite_visible_evidence,
    links_resolve_to_case_ids,
    dictation_items_cite_sources,
    assessment_covers_recorded_problems,
    review_changes_applied,
    signed_names_cite_evidence,
)


def execution_checks(run):
    results = {}
    for check in CHECKS:
        try:
            results[check.__name__] = bool(check(run))
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, StopIteration, WorkflowFailure):
            results[check.__name__] = False
    return results
