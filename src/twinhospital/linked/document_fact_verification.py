"""Score intake and SOAP factual fidelity against the inputs of each author."""

import re
from collections import Counter

from twinhospital.linked import chart_projection, emergency, v4_field_audit
from twinhospital.linked.contracts import digest
from twinhospital.linked.intake import _fact_text, intake_summary

# v2.1: a citation needs no space before "|", and a fact cited again with or without
# its recording time counts as a repeat instead of a second supported line.
POLICY = "document_fact_verification_v2.1"
SECTION_LETTERS = {"Subjective": "S", "Objective": "O", "Assessment": "A"}
MAX_FACTS_PER_SECTION = 12
MAX_FACT_LENGTH = 320
CLAIM = re.compile(r"^\s*(?:[-*]\s+)?([SOA]-[a-f0-9]{12})\s*\|\s*(.*)$")
RECORDING_TIME_SUFFIX = re.compile(r" \(recorded -?\d+(?:\.\d+)? h from episode start\)$")


def _normalized(text):
    return " ".join(text.split())


def _fact_matches(fact, statement):
    text = fact["text"]
    if statement == text:
        return True
    if fact["section"] == "Objective":
        # The reference identifies the reading. A time stated in the note must match too.
        return statement == RECORDING_TIME_SUFFIX.sub("", text)
    return False


def _rates(supported, expected, tested, covered):
    return {
        "supported": supported,
        "tested": tested,
        "expected": expected,
        "covered": covered,
        "fact_accuracy": supported / tested if tested else None,
        "fact_coverage": covered / expected if expected else None,
    }


def score_intake(observation, report):
    """Audit the report that was actually produced, including its rendered text."""
    expected = {
        row["fact_id"]: row
        for row in observation["elicited_facts"]
        if row.get("status") != "unknown" and row.get("value") is not None
    }
    available = {row["fact_id"]: row for row in observation["elicited_facts"]}
    findings = []
    covered = set()
    selected_ids = []
    unknowns = 0
    for row in report["facts"]:
        identifier = row["fact_id"]
        selected_ids.append(identifier)
        if available.get(identifier) == row and identifier not in expected:
            unknowns += 1
            continue
        status = (
            "supported"
            if available.get(identifier) == row
            else "contradictory"
            if identifier in available
            else "unsupported"
        )
        if status == "supported":
            covered.add(identifier)
        findings.append({"fact_id": identifier, "status": status})
    rebuilt = intake_summary(observation, {"fact_ids": selected_ids})["content"]
    text_matches = rebuilt["text"] == report["text"]
    flags_match = all(
        flag in {_fact_text(row) for row in rebuilt["facts"] if row["status"] != "unknown"}
        for flag in report["risk_flags"]
    )
    supported = sum(row["status"] == "supported" for row in findings)
    counts = Counter(row["status"] for row in findings)
    return {
        "report_hash": digest(report),
        "rendered_text_matches": text_matches,
        "risk_flags_match": flags_match,
        "unanswered_questions_match": rebuilt["unanswered_questions"] == report["unanswered_questions"],
        **_rates(supported, len(expected), len(findings), len(covered)),
        "contradictory": counts["contradictory"],
        "unsupported": counts["unsupported"],
        "correctly_marked_unknown": unknowns,
        "missing_fact_ids": sorted(expected.keys() - covered),
        "findings": findings,
    }


def _fact(section, text, source, source_ref):
    text = _normalized(text)
    if not text or len(text) > MAX_FACT_LENGTH:
        return None
    return {
        "id": f"{SECTION_LETTERS[section]}-{digest(text)[:12]}",
        "section": section,
        "text": text,
        "source": source,
        "source_ref": source_ref,
    }


def _patient_records(rows, source, reference):
    for row in rows:
        if row.get("status") != "unknown" and row.get("value") not in (None, ""):
            yield _fact("Subjective", _fact_text(row), source, f"{reference}/{row['fact_id']}")


def _objective(test, value, unit, ref, when=None):
    if not isinstance(test, str) or not test.strip() or type(value) not in (int, float, str):
        return None
    if str(value).strip().casefold() in ("", "nan", "n/a", "pending", "not reported", "not performed"):
        return None
    reading = f"{test}: {value}"
    if unit:
        reading += f" {unit}"
    if when is not None:
        reading += f" (recorded {when} h from episode start)"
    return _fact("Objective", reading, "recorded_measurement", ref)


def _objective_records(source):
    panel = source.get("current_encounter_measurements") or {}
    chart = source.get("hospital_history") or {}
    sections = {"current_observations", "ed_lab_reports", *emergency.REPORT_SECTIONS.values()}
    pages = [entry["page"] for entry in chart.get("queried_pages", []) if entry["page"]["section"] in sections]
    for page in (panel, *pages):
        for row in page.get("records", []):
            record = (
                chart_projection.expand_projected_record(page, row)
                if chart_projection.supported_page(page)
                else row.get("record") or {}
            )
            test = record.get("name") or record.get("display")
            value = next(
                (
                    record[key]
                    for key in ("numeric_value_raw", "value_raw", "value")
                    if record.get(key) not in (None, "")
                ),
                None,
            )
            unit = record.get("unit_raw") or record.get("unit")
            ref = row.get("record_ref")
            when = (record.get("time") or {}).get("recorded_offset_hours")
            yield _objective(test, value, unit, ref, when)
    # emergency-v2 shows the released ED results in their own tables (soap_visit.release_results).
    for block in (source.get("ed_results") or {}).values():
        for table in block.get("tables", []):
            for record in emergency.table_records(table):
                ref, when = record.get("record_ref"), record.get("time.recorded_offset_hours")
                if isinstance(record.get("measurements"), list):
                    for item in record["measurements"]:
                        if isinstance(item, dict):
                            yield _objective(
                                item.get("name"), item.get("value"), item.get("unit"), f"{ref}/{item.get('name')}", when
                            )
                elif record.get("kind") == "ed_diagnostic_finding":
                    if isinstance(record.get("display"), str):
                        yield _fact("Objective", record["display"], "recorded_finding", ref)
                elif record.get("kind") is None:
                    value = next(
                        (
                            record[key]
                            for key in ("numeric_value_raw", "value_raw", "value")
                            if record.get(key) not in (None, "")
                        ),
                        None,
                    )
                    yield _objective(record.get("name"), value, record.get("unit_raw") or record.get("unit"), ref, when)
    for key, group in chart.items():
        if not (key.startswith("ed_") and isinstance(group, dict) and "panels" in group):
            continue
        for panel in group["panels"]:
            for item in panel["results"]:
                yield _objective(
                    item.get("test"),
                    item.get("value"),
                    item.get("unit"),
                    f"{key}/{panel['report_hour']}/{item.get('test')}",
                    panel["report_hour"],
                )


def source_facts(source, patient_facts):
    """Build the index solely from clinical inputs included for this author."""
    candidates = []
    for row in source.get("transcript", []):
        if row["speaker_role"] == "patient":
            sequence = row["sequence"]
            candidates.extend(_patient_records(patient_facts.get(sequence, []), "patient_statement", sequence))
    handoff = source.get("handoff") or {}
    candidates.extend(_patient_records(handoff.get("facts", []), "intake_report", digest(handoff)))
    candidates.extend(_objective_records(source))
    consultation = source.get("consultation") or {}
    for diagnosis in consultation.get("diagnoses", []):
        display, code, certainty = (diagnosis.get(key) for key in ("display", "code", "certainty"))
        if all(isinstance(value, str) and value.strip() for value in (display, code, certainty)):
            candidates.append(_fact("Assessment", f"{display} ({code}, {certainty})", "physician_assessment", code))
    return _unique_facts(candidates)


def _unique_facts(candidates):
    selected = {}
    counts = Counter()
    for fact in candidates:
        if fact and fact["id"] not in selected and counts[fact["section"]] < MAX_FACTS_PER_SECTION:
            selected[fact["id"]] = fact
            counts[fact["section"]] += 1
    return list(selected.values())


def dictation_input(candidates, *, addendum=False):
    instruction = (
        "When a checkable fact is relevant to your dictation, include a line in the format "
        "ID | exact text using an item in documentation_facts. Select the facts you actually "
        "want to pass to the scribe. Preserve negation, uncertainty and recorded units. "
    )
    if addendum:
        instruction += "Use the addendum for findings or the physician assessment that the conversation omits."
    return {"documentation_facts": candidates, "documentation_fact_instruction": instruction}


def dictated_facts(source, clinician_facts):
    """Use the fact as dictated, retaining only details actually transmitted."""
    forwarded = {row["id"]: row for row in clinician_facts}
    from_dictation = []
    for field in ("clinical_brief", "clinical_addendum"):
        content = source.get(field) or {}
        for line in content.get("text", "").splitlines():
            match = CLAIM.fullmatch(line)
            if match:
                item = forwarded.get(match[1])
                statement = _normalized(match[2])
                if item and _fact_matches(item, statement):
                    from_dictation.append({**item, "text": statement, "source": field})
    return from_dictation


def drafting_facts(source, clinician_facts, patient_facts):
    return _unique_facts([*source_facts(source, patient_facts), *dictated_facts(source, clinician_facts)])


def note_input(facts, medication_names_only=False):
    instruction = (
        "Use the four SOAP sections. For each of the selectable facts you document, put it on its own "
        "line as ID | exact text in the indicated section, e.g. S-000000000000 | patient statement. "
        "Use the actual listed ID and text, preserving values, units, negation and uncertainty. "
        "Choose facts relevant to this encounter. Write other clinical narrative on separate lines. "
        "Preserve valid fact lines during review, and correct any that conflict with the available source."
    )
    if medication_names_only:
        instruction += (
            " In Plan include a separate line Final ED orders: with the signed names exactly as "
            "listed, separated by |, and a line ED disposition: with the recorded disposition code."
        )
    return {"documentation_facts": facts, "documentation_fact_instruction": instruction}


def _section_score(text, section, candidates):
    indexed = {fact["id"]: fact for fact in candidates if fact["section"] == section}
    counts = Counter()
    findings = []
    covered = set()
    seen = set()
    for line in text.splitlines():
        match = CLAIM.fullmatch(line)
        if match is None:
            counts["unscored_lines"] += bool(line.strip())
            continue
        identifier, statement = match[1], _normalized(match[2])
        if (identifier, statement) in seen:
            counts["repeated_lines"] += 1
            continue
        seen.add((identifier, statement))
        fact = indexed.get(identifier)
        status = (
            "supported" if fact and _fact_matches(fact, statement) else "citation_mismatch" if fact else "unsupported"
        )
        if status == "supported" and identifier in covered:
            # An Objective fact may be cited with and without its recording time.
            counts["repeated_lines"] += 1
            continue
        counts[status] += 1
        if status == "supported":
            covered.add(identifier)
        findings.append({"id": identifier, "status": status})
    return {
        **_rates(counts["supported"], len(indexed), len(findings), len(covered)),
        "citation_mismatches": counts["citation_mismatch"],
        "unsupported": counts["unsupported"],
        "unscored_lines": counts["unscored_lines"],
        "repeated_lines": counts["repeated_lines"],
        "missing_fact_ids": sorted(indexed.keys() - covered),
        "findings": findings,
    }


def score_soap(content, facts, *, version, medication_ids, disposition, authored_plan=None, exact_names=False):
    sections = emergency.soap_sections(content.get("text"))
    metrics = {section: _section_score(sections.get(section, ""), section, facts) for section in SECTION_LETTERS}
    return {
        "version": version,
        "content_hash": digest(content),
        "four_sections": bool(sections),
        "fact_source_hash": digest(facts),
        "sections": metrics,
        **_rates(
            *(
                sum(section[key] for section in metrics.values())
                for key in ("supported", "expected", "tested", "covered")
            )
        ),
        "authored_plan": authored_plan,
        "plan": (
            emergency.note_order_disposition_check(
                content.get("text"), medication_ids, disposition, exact_medication_names=exact_names
            )
            if disposition is not None
            else None
        ),
    }


def locked_note_body(run):
    """Read the exact persisted content of a note whose attestation has succeeded."""
    return emergency.stored_note_body(emergency.receipt(run, "note.attest")["readback"])


def verified_intake(run, policy):
    artifacts = run["artifacts"]
    intake = artifacts["intake_fact_verification"]
    if policy != POLICY or run.get("document_fact_verification_policy") != policy:
        raise ValueError("Intake audit policy differs from the frozen run.")
    if intake["report_hash"] != digest(artifacts["physician_read_handoff"]):
        raise ValueError("Intake audit and the report received by the physician differ.")
    return intake


def verified_audits(run, *, policy, assisted):
    """Bind the measured documents to the actual handed-off, saved and locked versions."""
    artifacts = run["artifacts"]
    if policy != POLICY or run.get("document_fact_verification_policy") != policy:
        raise ValueError("Document audit policy differs from the frozen run.")
    intake_audit = {"intake_fact_verification": verified_intake(run, policy)} if assisted else {}
    if run.get("scenario_design") == emergency.DESIGN_V4:
        from twinhospital.linked import v4_checks

        if not all(v4_checks.execution_checks(run, v4_checks.CLINICAL_CHECKS).values()):
            raise ValueError("The cited note differs from its trace or locked readback.")
        return {
            **intake_audit,
            "cited_field_review": v4_field_audit.review(run),
            "cited_note_verification": {
                "locked_readback": "verified",
                "citations": "structurally_verified",
                "clinical_support": "not_scored",
            },
        }
    soap = artifacts["soap_fact_verification"]
    first = artifacts["note_versions"][0]
    locked = artifacts["attested_note"]
    if soap["policy"] != policy:
        raise ValueError(f"Document audit policy {soap.get('policy')!r} differs from the current scorer {POLICY!r}.")
    if (
        soap["signed_matches"] is not True
        or soap["draft"]["version"] != first["version"]
        or soap["draft"]["content_hash"] != digest(first["content"])
        or soap["signed"]["version"] != locked["version"]
        or soap["signed"]["content_hash"] != digest(locked_note_body(run))
    ):
        raise ValueError("Document evidence does not match the saved draft or the native locked note.")
    if "confirmed" in soap:
        # emergency-v2 also scores the S, O and A note that the physician confirmed before prescribing.
        confirmed = artifacts.get("confirmed_soa_note") or {}
        saved = [row for row in artifacts["note_versions"] if row["version"] == confirmed.get("version")]
        if (
            soap["confirmed"]["version"] != confirmed.get("version")
            or len(saved) != 1
            or soap["confirmed"]["content_hash"] != digest(confirmed.get("content"))
            or saved[0]["content"] != confirmed["content"]
        ):
            raise ValueError("Document evidence does not match the confirmed note.")
    return {**intake_audit, "soap_fact_verification": soap}


def pooled_counts(scores):
    counts = Counter()
    for score in scores:
        for key in ("supported", "expected", "tested", "covered"):
            counts[key] += score[key]
    return _rates(counts["supported"], counts["expected"], counts["tested"], counts["covered"])


def batch_audit_summary(rows, profiles):
    """Count each frozen intake report once; keep draft and signed SOAP evidence separate."""
    reports = {}
    notes = {}
    cited = 0
    reviews = []
    for row in rows:
        status = row.get("document_verification_status")
        if "intake_fact_verification" in row and (
            row.get("intake_verification_status") == "verified" or status in {"verified", "structurally_verified"}
        ):
            intake = row["intake_fact_verification"]
            reports[row["case_id"], intake["report_hash"]] = intake
        if status not in {"verified", "structurally_verified"}:
            continue
        if "cited_note_verification" in row:
            cited += 1
            if "cited_field_review" in row:
                reviews.append(row["cited_field_review"])
            continue
        condition = profiles[row["config_id"]]["conditions"]["documentation"]["workflow"]
        notes.setdefault(condition, []).append(row["soap_fact_verification"])
    return {
        # Every planned assignment appears; a run that never reached the audit is 'not_audited'.
        "planned": len(rows),
        **(
            {
                "cited_notes": {"structurally_verified": cited, "clinical_support": "not_scored"},
                "cited_field_review": v4_field_audit.summary(reviews),
            }
            if cited
            else {}
        ),
        "status_counts": dict(Counter(row.get("document_verification_status", "not_audited") for row in rows)),
        "intake": {"distinct_reports": len(reports), **pooled_counts(reports.values())},
        "soap_by_documentation": {
            condition: {
                "encounters": len(audits),
                **{version: pooled_counts(audit[version] for audit in audits) for version in ("draft", "signed")},
            }
            for condition, audits in sorted(notes.items())
        },
    }
