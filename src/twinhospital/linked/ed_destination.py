"""The treating physician's binary ED disposition, after native medication issuance."""

import json
import re
from copy import deepcopy

from twinhospital.linked.native_readback import document_body
from twinhospital.linked.emergency import receipt, require
from twinhospital.linked.native_his import NativeBlocked, NativeError, ROLE_SETTINGS
from twinhospital.linked.technical_attempts import TechnicalWorkflowFailure


ACTION = "choose_ed_destination"
OPERATION = "encounter.record_disposition"
FORM_TYPE = "TH_ED_DISPOSITION"
CHOICES = {"admit": "Admit to this hospital", "discharge": "Discharge from the ED"}

# A retrospective presenting-history section can extend beyond the ED decision.
# Explicit accounts of an earlier admission remain eligible history.
_POST_ED = re.compile(
    r"\b(?:on (?:the )?(?:floor|ward)\b|(?:arrival|transfer(?:red)?) (?:on|to) (?:the )?(?:floor|ward|unit)\b"
    r"|(?:was |is |will be )?admitted to (?:the |our )?(?:medical service|hospitalist service|floor|ward|"
    r"(?:m|s|c)?icu|inpatient unit)\b|(?:patient |he |she )(?:was |is |will be )?discharged home\b"
    r"|(?:vitals on transfer|at (?:the )?time of transfer)\b|^hospital course\b)",
    re.I,
)
_EARLIER = re.compile(
    r"\b(?:previous(?:ly)?|prior (?:visit|stay|admission)|recent(?:ly)?|last (?:week|month|year)"
    r"|(?:days?|weeks?|months?|years?) (?:ago|earlier)|then re-presented)\b",
    re.I,
)
_ADMISSION_CLOCK = re.compile(r"\b(prior to|before|day of|days? of) admission\b", re.I)
_WARD_BOUNDARY = re.compile(
    r"\b(?:on the (?:floor|ward)|(?:arrival|transfer(?:red)?) (?:on|to) "
    r"(?:the )?(?:floor|ward)|admitted to the medical service)\b|^hospital course\b",
    re.I,
)


def predecision_case(case):
    """Project retrospective source rows at the ED boundary before intake, chart access or model use."""
    result = deepcopy(case)
    withheld = set()
    ward_source = None
    for row in result["patient_initial"]["patient_facts"]:
        source, text = row.get("source_kind", ""), row.get("value", "")
        if not (isinstance(text, str) and source.startswith("MIMIC-IV-Note") and row.get("topic") == "present_illness"):
            ward_source = None
            continue
        if _WARD_BOUNDARY.search(text) and not _EARLIER.search(text):
            ward_source = source
        if ward_source == source and not _EARLIER.search(text):
            withheld.update(row.get("source_refs") or ())
    sections = [(result["patient_initial"], "patient_facts", "value")]
    sections.extend(
        (result["his_initial"], key, "display") for key in ("ed_workup", "ed_reassessment_workup", "ed_closing_workup")
    )
    for container, section, field in sections:
        if section not in container:
            continue
        released = []
        for row in container[section]:
            text = row.get(field)
            source = row.get("source_kind", "")
            if isinstance(text, str) and source.startswith("MIMIC-IV-Note"):
                refs = row.get("source_refs") or [row.get("source_ref")]
                if withheld.intersection(refs) or (_POST_ED.search(text) and not _EARLIER.search(text)):
                    continue
                row[field] = _ADMISSION_CLOCK.sub(r"\1 the reference time in this history", text)
                row[field] = re.sub(r"^FROM ADMISSION NOTE\s*", "", row[field], flags=re.I)
                row["source_kind"] = source.replace("admission history", "presenting history")
            released.append(row)
        container[section] = released
    return result


def source_label(row):
    """Use only an explicit ED-stay outcome present in the restricted source."""
    labels = {"ADMITTED": "admit", "HOME": "discharge"}
    label = labels.get(row.get("source_disposition"))
    if label is None or ("disposition" in row and row["disposition"] != label):
        raise ValueError("Missing, unsupported or inconsistent source ED-stay disposition")
    return label


def choose(execution, signed):
    execution.prepare_ed_closing_evidence()
    execution.activity_stage = "disposition"
    execution.activity("doctor", "diagnostic")
    searches = set()
    while True:
        response = execution.respond(
            "doctor",
            {
                "action": ACTION,
                "clinical_context": execution.clinical_context(),
                "signed_medication_names": list(signed["medication_names"]),
                "choices": CHOICES.copy(),
                "choice_required": execution.history_queries_remaining("final_ed_disposition") <= 0,
            },
            phase="final_ed_disposition",
        )
        if response["action"] != "read_history":
            break
        query = (
            response["section"],
            response["term"].strip().casefold(),
            response.get("offset", 0),
            response.get("encounter_key"),
        )
        if query in searches:
            raise TechnicalWorkflowFailure("repeated_history_lookup", "Identical ED disposition query already returned")
        searches.add(query)
        execution.read_history(response, "final_ed_disposition")
    execution.perform(OPERATION, {"order_id": signed["order_id"], "code": response["code"]})


def verify(run, signed, patient, encounter):
    calls = [
        c
        for c in run["calls"]
        if c.get("status") == "completed"
        and c.get("observation", {}).get("action") == ACTION
        and c.get("response", {}).get("action") == "ed_disposition"
    ]
    require(len(calls) == 1 and calls[0]["role"] == "doctor", "expected one final physician disposition")
    call = calls[0]
    code = call["response"].get("code")
    require(
        call["response"].get("action") == "ed_disposition"
        and code in CHOICES
        and call["observation"].get("choices") == CHOICES
        and call["observation"].get("signed_medication_names") == signed["medication_names"],
        "disposition decision or signed drug context differs",
    )
    events = run["events"]

    def sequences(kind, field, value):
        return [e["sequence"] for e in events if e["event"] == kind and e.get(field) == value]

    issue = sequences("business_operation", "operation", "order.attest")
    deciding = sequences("role_call", "call_sequence", call["sequence"])
    recorded = sequences("business_operation", "operation", OPERATION)
    require(
        len(issue) == len(deciding) == len(recorded) == 1 and issue[0] < deciding[0] < recorded[0],
        "ED disposition must follow medication issuance and the physician decision",
    )
    response = receipt(run, OPERATION)
    data, doc = response["data"], response["readback"]
    signers = {str(r.get("authoredById") or "") for r in receipt(run, "order.attest")["readback"]}
    require(len(signers) == 1 and "" not in signers, "issued medication rows lack a common physician")
    signer = signers.pop()
    require(
        response.get("native_effect") is True
        and str(doc.get("patientId")) == patient
        and str(doc.get("encounterId")) == encounter
        and doc.get("status") == "LOCKED"
        and doc.get("documentTypeCode") == FORM_TYPE
        and doc.get("id") is not None
        and str(doc["id"]) == data.get("document_id")
        and document_body(doc) == {"code": code, "order_id": signed["order_id"], "physician_id": signer}
        and data.get("code") == code,
        "native ED disposition or signer differs from physician choice",
    )
    return {
        "code": code,
        "document_id": str(doc["id"]),
        "order_id": signed["order_id"],
        "physician_id": signer,
        "physician_call": call["sequence"],
    }


def record_native(port, payload, binding, pair):
    code, order_id = payload.get("code"), payload.get("order_id")
    order = binding.get("orders", {}).get(order_id)
    if code not in CHOICES or not binding.get("consultation_started") or not order or order.get("status") != "signed":
        raise NativeBlocked("A binary disposition requires an active consultation and its issued medication order")
    port._read_valid_signed_order(binding, order)
    client = port._client("doctor")
    clinician = str(client.identity.get("practitionerId") or "")
    if clinician != ROLE_SETTINGS["doctor"][2]:
        raise NativeBlocked("ED disposition requires the authenticated treating physician")
    body = {"code": code, "order_id": order_id, "physician_id": clinician}

    listing = client.post("/document/getList", {**pair, "documentTypeCode": FORM_TYPE, "pageNo": 1, "pageSize": 2})
    rows = listing["content"]
    if int(listing["totalCount"]) != len(rows) or len(rows) > 1:
        raise NativeBlocked("Ambiguous ED disposition for this encounter")
    if rows:
        doc_id = str(rows[0]["id"])
    else:
        made = client.post("/document/create", {**pair, "documentTypeCode": FORM_TYPE})
        doc_id = str(made["id"])
    identity = {"documentId": doc_id}

    def read():
        doc = port._read_bound_note(client, {"native_id": doc_id}, pair)
        if doc.get("documentTypeCode") != FORM_TYPE or doc.get("status") not in {"DRAFT", "SUBMITTED", "LOCKED"}:
            raise NativeBlocked("Unexpected native ED disposition form")
        return doc

    doc = read()
    if doc["status"] == "DRAFT":
        content = doc.get("content")
        if isinstance(content, str) and content:
            content = json.loads(content)
        if content and any(node.get("content") for node in content.get("content", [])):
            if document_body(doc) != body:
                raise NativeBlocked("Existing ED disposition conflicts with the submitted choice")
        else:
            content = {
                "type": "doc",
                "content": [
                    {"type": "paragraph", "content": [{"type": "text", "text": json.dumps(body, sort_keys=True)}]}
                ],
            }
            client.post("/document/save", {**identity, "content": json.dumps(content), "saveVersion": True})
            doc = read()
    if document_body(doc) != body:
        raise NativeBlocked("Existing ED disposition conflicts with the submitted choice")
    if doc["status"] == "DRAFT":
        client.post("/document/submit", identity)
    if doc["status"] != "LOCKED":
        client.post("/document/changeLockState", {**identity, "action": "LOCK"})
    actual = read()
    if actual["status"] != "LOCKED" or document_body(actual) != body:
        raise NativeError("Persisted ED disposition could not be verified")
    return port._result({"code": code, "document_id": doc_id}, actual)
