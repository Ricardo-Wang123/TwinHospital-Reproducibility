"""Wire contracts for the seven cited actions. The same schema validates every model transport."""

from __future__ import annotations

from copy import deepcopy

from twinhospital.linked import note_fields as notes
from twinhospital.linked import soap_visit
from twinhospital.linked.vllm import closed_object, formulary_lookup_format, history_query_format

INTRO = """Every piece of evidence you can see has a short ID in the evidence table: F for facts the patient has told
the physician, R for measurements and ED results, H for chart history, M for medication records, AL for
allergy records, I for intake report items, BR and AD for the treating physician's dictation, T for a
dialogue turn in which the patient said they did not know, and S, O and A for items of the confirmed note.
When you record a fact, cite the IDs of the items that show it. Cite only IDs from your evidence table;
a chart record_ref only locates a record. In a note review, a displayed item ID is the target of an edit;
cite a note item only when its ID is in your evidence table. A T item shows only that the patient did not
know part of an answer; cite any fact the same turn does show through its own item.
A citation means "this item shows what I recorded"; do not cite an item that is merely related. If no item
shows a fact, do not record it."""

MEDICATION = (
    "For each medication give cites:[id] with one to four visible IDs that show its indication and\n"
    "any safety fact you checked, such as an allergy, kidney function or a current medicine. You may cite items\n"
    "of the confirmed note (S, O, A) or evidence items. Bind each name to a recorded problem; its Assessment\n"
    "sentences are the reasoning the Plan rests on."
)

ITEM_FIELDS = """Items by heading:
- Chief Complaint: {text}
- History of Present Illness: one sentence per item, {kind:"finding"|"denial"|"uncertain",text}; the sentences
  are read in order as one paragraph
- Past Medical History: {condition,category:"condition"|"procedure"|"functional_status",status:"current"|"past"}
- Family History: {relative,condition}
- Social History: {substance:"tobacco"|"alcohol"|"drugs"|"other",status:"current"|"past"|"never",text}
- Medications: {name,dose,unit,route,frequency,as_needed:boolean}
- Allergies: {allergen,reaction} or {no_known_allergies:true}
- Vital Signs: {name,value,unit}
- Physical Examination: {system:"GENERAL"|"HEENT"|"RESP"|"CV"|"GI"|"GU"|"EXTREM"|"NEURO"|"SKIN"|"PSYCH"|"ACCESS",
  status:"normal"|"abnormal",finding}
- Results: {test,value,unit,finding}
A Medications field the cited item does not state is "" (dose, unit, route, frequency); as_needed is true only when
the item states as-needed use, so false means as-needed use is not stated. For an examination finding whose body
region has no listed system, use the closest system and keep the region's name in finding; a finding that spans two
systems is recorded once per system, each with its own part of the finding."""

INSTRUCTIONS = {
    "document": """{action:"draft",content:{Subjective:{<heading>:[item]},Objective:{<heading>:[item]},
Assessment:{<problem_id>:[{text:string,cites:[id]}]}}}. Every item and every sentence has cites:[id], with one
to four IDs. """
    + ITEM_FIELDS
    + """

Record the Subjective and Objective sections of the ED note as items under these headings, and the
Assessment as reasoning sentences for each recorded problem.
Rules:
1. One item records one fact. Fill each field from the item you cite: copy names, doses, values and units
   exactly. The application writes the note text and any unit conversion.
2. Record only what your cited items show. Do not merge facts from different items into a new claim, and do
   not add normal findings, durations or values that no item states.
3. Keep the source and certainty: "denial" is something the patient or the record says is absent, and
   "uncertain" is something the patient said they do not know. A patient's denial is not an examined
   normal finding, and a relative's condition belongs under Family History.
4. Use one item per relevant fact supported by the evidence available to you. One source can support
   several distinct items. Leave a heading empty when you have nothing to record there.
5. Assessment: for each recorded problem, give your reasoning as a few sentences, each citing the items it
   rests on, including findings that argue against the problem. Medication history, past exposure and
   safety facts may appear where an item shows them, but do not propose new medicines, orders or a
   disposition; the Plan is written after they are signed.
6. Cite the one to four items that directly show each fact. Do not cite an item only because it is related.""",
    "write_brief": """{action:"clinical_brief",content:{items:[{text:string,cites:[id]}]}}. As the treating physician,
dictate a short post-visit summary for the AI writer, who will not see the dialogue. Each item is one spoken sentence
with one finding or one judgment, and cites the facts the patient told you (F) or the chart items that show
it; you may also cite intake report items (I) and T items. Cover what the note needs: the presenting history
with its pertinent negatives, relevant history, medication history and allergies, examination findings, key
results, and your reasoning for each recorded problem. New medication orders and the disposition are decided
later; leave them out. Do not add findings that no item shows.""",
    "dictate_addendum": """{action:"clinical_addendum",content:{items:[{text:string,cites:[id]}]}}. As the same treating
physician, add what the AI writer cannot take from the facts the patient told you: examination findings or assessment
details that were not stated aloud. Each item cites the items that show it. Do not repeat the dialogue or
invent an examination. If nothing needs adding, return items:[].""",
    "finalize_note": """{decision:"accept"|"reject",reason:string} OR
{decision:"revise",reason:string,changes:[change],finalized:boolean}, where change is
{item:id,action:"replace",new:item} or {item:id,action:"delete"} for an existing item, or
{action:"add",heading:string,new:item} for a missing one (for an Assessment sentence, give problem_id instead
of heading). An item has the fields of its heading, with cites:[id].
"""
    + ITEM_FIELDS
    + """

Review the current draft item by item. Use its cites to read the source text in the evidence table. Check that
each item says what its cited evidence says (values and units, denial versus finding, patient versus
relative), that nothing important in your evidence is missing, and that the Assessment reasoning supports
your recorded diagnoses. The recorded diagnoses, their codes and problem IDs are fixed at this step: you can
change the items and the Assessment reasoning, not the diagnosis or its code. A disagreement with a recorded
diagnosis goes in reason; it is not unfinished work on the note. All displayed items will be retained
automatically. If the draft is ready, return accept. Use add once per missing fact; use replace or delete for
the displayed item that needs changing. If one item needs correction, send one change. finalized=true confirms
the changed version after it is saved and read back; use finalized=false only when an item still needs another
edit after this version. Return reject, with the reason, when you cannot sign this note and no allowed edit can
make it acceptable. Explain your judgment in reason.""",
    "sign_medication_names": MEDICATION,
    "propose_medication_names": MEDICATION,
    "review_medication_names": """{action:"review_medication_names",decision:"approve"|"return",reason:string,
concerns:[{name:string,
type:"allergy"|"interaction"|"duplicate"|"contraindication"|"indication_unclear"|"wrong_product"|"other",
cites:[id],change:string}]}. Review each signed name against the problem it is bound to, its cited evidence,
the confirmed note and the chart. This task reviews drug names, not doses or later monitoring. Return only
for a concrete problem with prescribing a name: give one concern per name, with the IDs that show the problem
and the change you need. When you approve, concerns is empty; put monitoring advice in reason.""",
}
MODES = {
    "manual": "You are the treating physician recording your own note from the facts the patient told you, the chart "
    "and your recorded diagnoses.",
    "physician_dictation_and_clinical_records": "You draft from the physician's dictation (BR items) and the chart. "
    "The dialogue is not available to you: record a fact the patient told the physician only if a BR item "
    "states it, and cite that BR item.",
    "encounter_transcript_and_physician_addendum": "You draft from the facts the patient told the physician (F items), "
    "the physician's addendum (AD items) and the chart. The addendum is the treating physician's own "
    "dictation after the visit.",
}
CONCERNS = ["allergy", "interaction", "duplicate", "contraindication", "indication_unclear", "wrong_product", "other"]
REASON = {"type": "string", "minLength": 1, "maxLength": notes.LIMITS["reason_characters"]}
UNCHANGED_REVISION = (
    "Your previous changes left this note version unchanged, so no new version was saved. Accept this version, "
    "send a change that alters it, or reject it with your reason."
)
REVIEW_POLICY = {
    "version": "cited_note_edits_v2",
    "instruction": "The current items are already saved. Return accept or the edits needed for this version. "
    "Each missing fact is added once. The physician explicitly confirms when the edited version is ready.",
    "manual_source_serialization_required": False,
}


def evidence_ids(observation):
    return [e["id"] for e in observation["evidence"]]


def reviewed_note(obs, changes, problems):
    return notes.apply_changes(
        obs["content"],
        changes,
        problems,
        evidence_ids(obs),
        obs.get("output_limits"),
        idempotent_additions=(obs.get("review_context_policy") or {}).get("version") == REVIEW_POLICY["version"],
    )


def _changes(obs, ids):
    alternatives, existing = [], []
    for section, heading, rows in notes.groups(obs["content"]["items"], obs["recorded_problems"]):
        new = notes.item_schema("Assessment" if section == "Assessment" else heading, ids, shared_cites=True)
        target = "problem_id" if section == "Assessment" else "heading"
        alternatives.append(closed_object({"action": {"enum": ["add"]}, target: {"enum": [heading]}, "new": new}))
        targets = [r["id"] for r in rows]
        if targets:
            alternatives.append(closed_object({"action": {"enum": ["replace"]}, "item": {"enum": targets}, "new": new}))
            existing.extend(targets)
    if existing:
        alternatives.append(closed_object({"action": {"enum": ["delete"]}, "item": {"enum": existing}}))
    return {"type": "array", "minItems": 1, "items": {"oneOf": alternatives}}


def _medication_schema(obs, ids):
    action = obs["action"]
    signing = action == "sign_medication_names"
    binding = obs.get("primary_binding_confirmation") or {}
    keep = binding or obs.get("schema_correction", {})
    # A typed exact catalogue name can be accepted before its first search (medication_names.choose).
    names = notes.REQUIRED_TEXT
    if keep.get("preserve_medication_names"):
        names = {"enum": keep["preserve_medication_names"]}
    elif obs.get("formulary_search_closed") and obs.get("available_medication_names"):
        # A closed search leaves the returned names (medication_names._close_v4_search).
        names = {"enum": sorted(obs["available_medication_names"])}
    row = {
        "name": names,
        "problem_id": {"enum": obs["allowed_problem_ids"]},
        "cites": notes.cites_schema(ids),
    }
    if signing:
        row["reason"] = REASON
    options = binding.get("original_signature_rows")
    if options:
        item = {
            "anyOf": [
                closed_object(
                    {
                        **{k: {"enum": [v]} for k, v in original.items() if k != "cites"},
                        "cites": {
                            "type": "array",
                            "prefixItems": [{"enum": [ref]} for ref in original["cites"]],
                            "minItems": len(original["cites"]),
                            "maxItems": len(original["cites"]),
                        },
                    }
                )
                for rows in options.values()
                for original in rows
            ]
        }
    else:
        item = closed_object(row)
    medications = {"type": "array", "items": item, "minItems": 1}
    if binding:
        size = len(binding["preserve_medication_names"])
        medications.update(minItems=size, maxItems=size)
    fields = {"action": {"enum": [action]}, "medications": medications, "reason": REASON}
    if signing:
        disposition = closed_object({"code": {"enum": ["admit", "discharge"]}, "reason": REASON})
        if keep.get("preserve_disposition"):
            disposition = closed_object({key: {"enum": [value]} for key, value in keep["preserve_disposition"].items()})
        fields["disposition"] = disposition
    decision = closed_object(fields)
    if binding or keep.get("preserve_medication_names"):
        return decision
    choices = [decision]
    if obs.get("formulary_search"):
        choices.append(formulary_lookup_format())
    if signing and obs.get("available_chart_sections") and not obs.get("require_medication_name_decision"):
        choices.append(history_query_format({**obs, "ips_on_demand": True}))
    return {"oneOf": choices} if len(choices) > 1 else decision


def response_schema(obs):
    action, ids = obs["action"], evidence_ids(obs)
    if action in ("propose_medication_names", "sign_medication_names"):
        return _medication_schema(obs, ids)
    if action == "review_medication_names":
        names = obs["signed_medication_names"]
        concern = closed_object(
            {
                "name": {"enum": names},
                "type": {"enum": CONCERNS},
                "cites": notes.cites_schema(ids),
                "change": notes.REQUIRED_TEXT,
            }
        )
        return {
            "oneOf": [
                closed_object(
                    {
                        "action": {"enum": [action]},
                        "decision": {"enum": [decision]},
                        "reason": REASON,
                        "concerns": {
                            "type": "array",
                            "items": concern,
                            "minItems": 1 if decision == "return" else 0,
                            "maxItems": len(names) if decision == "return" else 0,
                        },
                    }
                )
                for decision in ("return", "approve")
            ]
        }
    if action == "document":
        return closed_object(
            {
                "action": {"enum": ["draft"]},
                "content": notes.note_schema(obs["recorded_problems"], ids, obs.get("output_limits")),
            }
        )
    if action == "finalize_note":
        decided = {"decision": {"enum": ["accept", "reject"]}, "reason": REASON}
        revised = {
            "decision": {"enum": ["revise"]},
            "reason": REASON,
            "changes": _changes(obs, ids),
            "finalized": {"type": "boolean"},
        }
        if updates := obs.get("allergy_updates_to_review"):
            for branch in (decided, revised):
                branch["reviewed_allergy_updates"] = {
                    "type": "array",
                    "items": {"enum": updates},
                    "maxItems": len(updates),
                }
        return {
            "$defs": {"cites": notes.cites_schema(ids)},
            "oneOf": [
                closed_object(branch, [k for k in branch if k != "reviewed_allergy_updates"])
                for branch in (decided, revised)
            ],
        }
    reply = {"write_brief": "clinical_brief", "dictate_addendum": "clinical_addendum"}[action]
    rows = {
        "type": "array",
        "items": notes.item_schema("Assessment", ids),
        "minItems": 1 if action == "write_brief" else 0,
        "maxItems": notes.LIMITS["source_sequences"],
    }
    return closed_object({"action": {"enum": [reply]}, "content": closed_object({"items": rows})})


def _check_repair(previous, current, ids, path=()):
    """A format retry cannot drop or replace an already supplied clinical choice."""
    if isinstance(previous, dict) and isinstance(current, dict):
        if (
            not path
            and previous.get("action") in ("read_history", "search_formulary")
            and previous.keys() <= {"action", "section", "term", "queries", "limit", "offset", "encounter_key"}
        ):
            # A lookup selects information, and can be reformulated after a rejected query.
            return
        clinical_fields = {
            "decision",
            "finalized",
            "medications",
            "disposition",
            "reason",
            "items",
            "changes",
            "concerns",
            "text",
            "change",
            "type",
            "new",
            "item",
            "heading",
            "problem_id",
            *notes.FIELDS,
            *(key for fields in notes.FIELDS.values() for key in fields),
        }
        if (previous.keys() - current.keys()) & clinical_fields:
            raise ValueError("A format correction cannot remove submitted clinical fields.")
        for key in previous.keys() & current.keys():
            if key == "cites" and isinstance(previous[key], list) and isinstance(current[key], list):
                valid = {c for c in previous[key] if isinstance(c, str) and c in ids}
                retained = set(current[key])
                preserves = len(retained) == 4 and retained <= valid if len(valid) > 4 else valid <= retained
                if not preserves:
                    raise ValueError("Preserve the previously supplied visible citations during format repair.")
            elif (
                key != "action"
                or isinstance(previous[key], str)
                and previous[key]
                in {
                    "accept",
                    "reject",
                    "revise",
                    "replace",
                    "delete",
                    "add",
                    *soap_visit.PRESCRIBING_ACTIONS,
                }
            ):
                _check_repair(previous[key], current[key], ids, (*path, key))
    elif isinstance(previous, list) and isinstance(current, list):
        if path == ("reviewed_allergy_updates",) and all(ref in current for ref in previous):
            return
        if not previous and (
            path in (("changes",), ("concerns",), ("content", "items")) or path[:2] == ("content", "Assessment")
        ):
            return
        if len(previous) != len(current):
            raise ValueError("Preserve the submitted clinical items during format repair.")
        for before, after in zip(previous, current):  # noqa: B905
            _check_repair(before, after, ids, (*path, "[]"))
    elif type(previous) is type(current) and previous not in ("", None) and previous != current:
        if (
            isinstance(previous, str)
            and previous.split() == current.split()
            and (previous != previous.strip() or len(previous.splitlines()) > 1)
        ):
            return
        if (
            isinstance(previous, str)
            and path[-1:]
            and path[-1] in notes.ITEM_KEYS
            and ("new" in path or path[:1] == ("content",))
            and len(previous) >= notes.LIMITS["characters_per_item"] > len(current)
        ):
            # Only an item field that was cut off at the limit may be rewritten, and only shorter.
            return
        raise ValueError("Preserve the submitted clinical fields and signing decision during format repair.")


def _strip_note_fields(rows):
    for row in rows:
        for key, value in row.items():
            if isinstance(value, str):
                row[key] = value.strip()


def _authored_rows(obs, response):
    """Each note item a raw response authors, with its path, before the response shape is validated."""
    action = obs["action"]
    if not isinstance(response, dict):
        return []
    if action == "finalize_note":
        changes = response.get("changes")
        if not isinstance(changes, list):
            return []
        return [(f"changes.{n}.new", change.get("new")) for n, change in enumerate(changes) if isinstance(change, dict)]
    content = response.get("content")
    if not isinstance(content, dict):
        return []
    if action == "document":
        return [
            (f"content.{section}.{heading}.{n}", row)
            for section, headings in content.items()
            if isinstance(headings, dict)
            for heading, rows in headings.items()
            if isinstance(rows, list)
            for n, row in enumerate(rows)
        ]
    if action in ("write_brief", "dictate_addendum") and isinstance(content.get("items"), list):
        return [(f"content.items.{n}", row) for n, row in enumerate(content["items"])]
    return []


def canonical_response(obs, response):
    if cut := notes.cut_off_fields(_authored_rows(obs, response)):
        raise ValueError(notes.CUT_OFF_ERROR.format(fields=", ".join(cut), cap=notes.LIMITS["characters_per_item"]))
    notes.validate_schema(response, response_schema(obs))
    ids = evidence_ids(obs)
    previous = (obs.get("schema_correction") or {}).get("previous_invalid_response")
    if previous:
        _check_repair(previous, response, ids)
    cleaned = deepcopy(response)
    action = obs["action"]
    if action == "document":
        rows = [row for _, _, row in notes.iter_items(cleaned["content"], obs["recorded_problems"])]
        _strip_note_fields(rows)
        notes.note_content(cleaned["content"], obs["recorded_problems"], ids, obs.get("output_limits"))
    elif action == "finalize_note":
        changes = cleaned.get("changes", [])
        rows = [change["new"] for change in changes if "new" in change]
        _strip_note_fields(rows)
        if cleaned["decision"] == "revise":
            reviewed_note(obs, changes, obs["recorded_problems"])
        if (
            (updates := obs.get("allergy_updates_to_review"))
            and (cleaned["decision"] == "accept" or cleaned.get("finalized") is True)
            and set(cleaned.get("reviewed_allergy_updates", [])) != set(updates)
        ):
            raise ValueError("Acknowledge the released allergy updates before signing.")
    elif action in ("write_brief", "dictate_addendum"):
        rows = cleaned["content"]["items"]
        if action == "write_brief" and not rows:
            raise ValueError("Dictate at least one cited item for the brief.")
    elif action == "review_medication_names":
        rows = cleaned["concerns"]
        if (cleaned["decision"] == "return") != bool(rows) or len({r["name"] for r in rows}) != len(rows):
            raise ValueError("A return requires one concrete concern per affected signed name. Approval has none.")
    else:
        rows = cleaned.get("medications", [])
    if "reason" in cleaned and not cleaned["reason"].strip():
        raise ValueError("Supply the reason for the decision.")
    for row in rows:
        if any(k in row and not row[k].strip() for k in ("text", "change", "reason", "name")):
            raise ValueError("An authored item needs nonempty clinical fields.")
        row["cites"] = notes.citations(row["cites"], ids)
    return cleaned
