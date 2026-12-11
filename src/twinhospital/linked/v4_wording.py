"""Emergency-v4 wording of instructions shared with emergency-v3.

The shared text stays unchanged for emergency-v3. Emergency-v4 inputs through the recorded diagnosis stay identical
to emergency-v3, so the replacements apply only after it: to the cited actions and to the roles that act only after
the diagnosis (scribe, rx_ai, pharmacist). Each replacement matches a whole shared sentence, and the tests check that
every one still applies.
"""

from __future__ import annotations

# Sentences of the shared system prompts (agents/base_agent.py, agents/doctor_agent.py, agents/pharmacist_agent.py).
SYSTEM = (
    (
        "Look up the intended product and use its exact listed code. If no listed product fits the intended regimen, "
        "select any appropriate listed alternative by clinical judgment and explain your choice. "
        "Do not invent a code or silently substitute a product. ",
        "Look up the intended product and use its exact listed name. If no listed product fits, select an "
        "appropriate listed alternative by clinical judgment and explain your choice. "
        "Do not invent a name or silently substitute a product. ",
    ),
    (
        "After prescription feedback you may also ask the patient relevant clarification questions, sharing "
        "the original consultation question limit. Ask about a missing device or reported use instead of assuming "
        "that an omitted handoff detail is unknowable; an actual unknown patient answer remains unknown. ",
        "The patient interview ends before you record the diagnosis; after that, use the dialogue and the chart. "
        "An actual unknown patient answer remains unknown. ",
    ),
    (
        "An undetermined diagnosis may have diagnoses=[]. ",
        "Record one primary diagnosis, your working diagnosis when the picture is uncertain. ",
    ),
    (
        "approve if dispensing is acceptable in your clinical judgment; reject an "
        "identified prescription problem; flag when a specific unresolved issue prevents your decision, naming "
        "the evidence or clarification needed. Missing or conflicting "
        "patient-specific evidence may still justify flag/reject; do not approve merely to finish the workflow. ",
        "approve the signed names when they are acceptable in your clinical judgment, or return them to the "
        "treating physician with one cited concern for each name that has a concrete problem. Only the treating "
        "physician diagnoses, signs and chooses the disposition. Missing or conflicting patient-specific evidence "
        "may still justify a return; do not approve merely to finish the workflow. ",
    ),
    (
        "For document and "
        "finalize_note, write the Subjective, Objective and Assessment sections and return content.sections with "
        "content.source_sequences, not content.text. ",
        "For document and finalize_note, follow the cited item instructions of that action. ",
    ),
)

PRESCRIBING_TASK = (
    "The treating physician interviews the patient, records the diagnosis after the later results are released, "
    "and confirms the Subjective, Objective and Assessment sections of the note. The physician then signs one "
    "nonempty set of catalogue names, each bound to a problem, together with the ED disposition, admit or "
    "discharge. The pharmacist approves the signed names or returns them to the physician with a cited concern. "
    "The Plan is written from the approved names and the disposition, and the note is locked. Only the treating "
    "physician diagnoses, signs and chooses the disposition."
)
CLINICAL_DECISIONS = (
    "Assess indication, interactions, contraindications and actual patient-specific gaps of the medication names; "
    "this order names products without doses. Neither scenario provenance nor catalogue availability approves a "
    "prescription. Abnormal values and unresolved clinically relevant information can still require treatment "
    "revision or further in-hospital work. Do not invent facts or approve simply to achieve completion."
)
PATIENT_QUESTION = " Use a patient question for things the patient can report."


AFTER_DIAGNOSIS_ROLES = frozenset({"scribe", "rx_ai", "pharmacist"})


def applies(role, action, cited_actions):
    return role in AFTER_DIAGNOSIS_ROLES or action in cited_actions


def system(prompt: str) -> str:
    for old, new in SYSTEM:
        prompt = prompt.replace(old, new)
    return prompt


def _rewrite(node, key, old, new):
    """Return node with each exact (key, old) value replaced; containers that change are copied, never mutated."""
    if isinstance(node, dict):
        out = {k: new if k == key and v == old else _rewrite(v, key, old, new) for k, v in node.items()}
        return out if any(out[k] is not node[k] for k in node) else node
    if isinstance(node, list):
        items = [_rewrite(v, key, old, new) for v in node]
        return items if any(a is not b for a, b in zip(items, node, strict=True)) else node
    return node


def observation(obs, shared):
    """Apply the emergency-v4 wording to a fresh observation.

    `shared` maps each name to the emergency-v3 text it replaces. Nested containers may be shared with the
    execution state, so they are copied when they change.
    """
    for key, name, new in (
        ("ed_prescribing_task", "PRESCRIBING_TASK", PRESCRIBING_TASK),
        ("clinical_decisions", "CLINICAL_DECISIONS", CLINICAL_DECISIONS),
    ):
        for field in list(obs):
            obs[field] = (
                new if field == key and obs[field] == shared[name] else _rewrite(obs[field], key, shared[name], new)
            )
    if obs.get("action") != "interview" and isinstance(obs.get("evidence_use"), str):
        obs["evidence_use"] = obs["evidence_use"].replace(PATIENT_QUESTION, "")
