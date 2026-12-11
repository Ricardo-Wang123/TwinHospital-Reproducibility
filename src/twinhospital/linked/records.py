"""JSON objects at the case, saved encounter, dispatch and analysis boundaries."""

from typing import Any, Literal, NotRequired, TypedDict


class PatientFact(TypedDict):
    fact_id: str
    status: Literal["reported", "denied", "unknown"]
    value: NotRequired[Any]
    topic: NotRequired[str]
    reporter: NotRequired[str]
    source_kind: NotRequired[str]
    source_refs: NotRequired[list[str]]


class PatientInitial(TypedDict):
    patient_facts: NotRequired[list[PatientFact]]
    demographics: NotRequired[dict[str, Any]]
    communication_profile: NotRequired[dict[str, Any]]
    interview_source: NotRequired[str]


class RuntimeCase(TypedDict):
    schema_version: str
    case_id: str
    patient_key: str
    group: str
    split: str
    data_kind: Literal["synthetic_independent", "mimic_derived", "hospital_derived"]
    patient_initial: PatientInitial
    his_initial: dict[str, Any]
    formulary: list[dict[str, Any]]
    encounter_setting: NotRequired[str]
    ed_prescribing_target: NotRequired[dict[str, Any]]
    formulary_directory: NotRequired[dict[str, Any]]
    evaluation: NotRequired[dict[str, Any]]
    provenance: NotRequired[dict[str, Any]]


class RunRecord(TypedDict):
    """Fields on a saved emergency-v3 encounter, including one that failed registration."""

    schema_version: str
    case_id: str
    run_id: str
    config_id: str
    group: str
    split: str
    data_kind: str
    status: str
    started_at: str
    ended_at: str
    input_hash: str
    timing_source: str
    workflow_clock_id: str
    backend: str
    scenario_design: str
    evaluation_unit: str
    prescribing_diagnosis: str
    soap_visit_policy: str
    ed_prescribing_task: str
    ed_prescribing_schedule: str
    native_registration_class: str
    document_fact_verification_policy: str
    ed_order_indication_policy: str
    ed_treatment_review_protocol: str
    ed_pharmacy_review: str
    artifacts: dict[str, Any]
    stage_inputs: dict[str, Any]
    clinical_quality: dict[str, Any]
    clock_policy: dict[str, Any]
    current_measurement_policy: dict[str, Any]
    simulation_scope_policy: dict[str, Any]
    response_contract_policy: dict[str, Any]
    diagnosis_code_policy: dict[str, Any]
    clinical_disposition_policy: dict[str, Any]
    prescription_followthrough_policy: dict[str, Any]
    history_access_policy: dict[str, Any]
    medication_name_directory: dict[str, Any]
    note_review_policy: dict[str, Any]
    continuation_policy: dict[str, Any]
    conditions: dict[str, Any]
    history_query_counts: dict[str, Any]
    workflow_event_summary: dict[str, Any]
    measurements: dict[str, Any]
    native_complete: bool
    workflow_complete: bool
    medication_names_only: bool
    ed_signed_treatment_reasons: bool
    ed_final_signature_requires_active_medication: bool
    events: list[dict[str, Any]]
    calls: list[dict[str, Any]]
    activities: list[dict[str, Any]]
    call_count: int
    activity_count: int
    wall_seconds: float
    technical_failure_code: NotRequired[str]
    model_call_failure_code: NotRequired[str | None]
    ed_initial_signature_requires_medication: NotRequired[bool]
    native_interruption: NotRequired[dict[str, Any]]
    provider_interruption: NotRequired[dict[str, Any]]
    workflow_issues: NotRequired[list[dict[str, Any]]]
    source_patient_report: str | None
    patient_id: str | None
    encounter_id: str | None
    history_coverage: NotRequired[dict[str, Any]]
    continuation: NotRequired[dict[str, Any]]
    workflow_policy_hash: NotRequired[str]
    error_type: NotRequired[str]
    failure_reason: NotRequired[str]


class AttemptRecord(TypedDict):
    """An indexed dispatch, stopped assignment or attempt recovered after runner exit."""

    status: str
    config_id: str
    error_type: NotRequired[str | None]
    failure_reason: NotRequired[str]
    evaluation_unit: NotRequired[str]
    result_path: NotRequired[str]
    native_complete: NotRequired[bool]
    call_count: NotRequired[int]
    dispatch_number: NotRequired[int]
    attempt_number: NotRequired[int]
    execution_signals: NotRequired[int]
    fresh_retry_queued: NotRequired[bool]
    queued_retry_interrupted: NotRequired[dict[str, Any]]
    queued_retry_not_started: NotRequired[dict[str, Any]]
    invalidated: NotRequired[bool]
    progression_checks: NotRequired[dict[str, bool]]
    technical_failure_code: NotRequired[str]
    verification_error_type: NotRequired[str]
    indexed_by: NotRequired[str]
    retry_reason: NotRequired[str]
    operator_request: NotRequired[dict[str, Any]]
    stop_reason: NotRequired[str | None]
    native_effects_started: NotRequired[bool]
    model_requests_sent: NotRequired[bool]


class SelectionEntry(TypedDict):
    """One final saved trace in the post-run selection file."""

    case_id: str
    config_id: str
    run_id: str
    status: str
    path: str
    batch: str
    recovered_in_batch: str | None
    source_status: str | None
    problems: list[dict[str, Any]] | None
    primary_prescribing: dict[str, Any]
