"""Small public contracts for linked encounters; no models or HIS calls on import."""

import hashlib
import json
from copy import deepcopy
from dataclasses import asdict, dataclass

MODEL_FAMILIES = ("deepseek", "glm")
RUNTIME_CASE_FIELDS = (
    "case_id",
    "patient_key",
    "group",
    "data_kind",
    "split",
    "encounter_setting",
    "patient_initial",
    "his_initial",
    "formulary",
    "formulary_directory",
    "ed_prescribing_target",
)
RUNTIME_CASE_REQUIRED_FIELDS = ("case_id", "patient_key", "data_kind", "patient_initial", "his_initial", "formulary")
PRESCRIPTION_ITEM_REQUIRED_FIELDS = (
    "drug_code",
    "dose",
    "dose_unit",
    "route",
    "frequency",
    "quantity",
    "quantity_unit",
)
SUPPORTED_MODEL_CONDITIONS = MODEL_FAMILIES + (
    "glm51",
    "glm52",
    "panguflash",
    "pangupro",
    "qwen32b",
    "qwen30b",
    "kimi26",
    "tool_a",
    "tool_b",
)
from twinhospital.linked.scenario_design import BASELINES, WORKFLOWS  # noqa: E402


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    ).hexdigest()


@dataclass(frozen=True)
class TaskCondition:
    task: str
    workflow: str
    model_family: str | None = None

    def __post_init__(self):
        if self.task not in WORKFLOWS or self.workflow not in WORKFLOWS[self.task]:
            raise ValueError("unsupported paper task or workflow")
        if self.workflow in BASELINES:
            if self.model_family is not None:
                raise ValueError("baseline must use fixed role model")
        elif self.model_family not in SUPPORTED_MODEL_CONDITIONS:
            raise ValueError("AI tool condition must be an explicitly supported model label")

    @property
    def config_id(self):
        return ":".join(x for x in (self.task, self.workflow, self.model_family) if x)

    def to_dict(self):
        return {**asdict(self), "config_id": self.config_id}


def paper_conditions(task=None, model_families=None):
    from twinhospital.linked.scenario_design import conditions

    families = ("tool_a",) if model_families is None else tuple(model_families)
    if len(families) != 1:
        raise ValueError("The outpatient design uses one AI tool model.")
    return conditions({families[0]: families[0]}, task=task)


def baseline_conditions():
    from twinhospital.linked.scenario_design import baselines

    return baselines()


def linked_config_id(conditions):
    """Identify the full ordered workflow, rather than its one modified stage."""
    return "linked:" + digest([conditions[task].to_dict() for task in WORKFLOWS])[:12]


def runtime_case(value):
    """The clinical runner never takes an evaluator/provenance object as an observation."""
    result = {key: deepcopy(value[key]) for key in RUNTIME_CASE_FIELDS if key in value}
    for key in RUNTIME_CASE_REQUIRED_FIELDS:
        if key not in result:
            raise ValueError("case missing " + key)
    if not isinstance(result["patient_initial"].get("patient_facts"), list):
        raise ValueError("patient_initial.patient_facts must be a list")
    if not isinstance(result["his_initial"], dict) or not isinstance(result["formulary"], list):
        raise ValueError("invalid hospital initial view or formulary")
    if "ed_prescribing_target" in result:
        target = result["ed_prescribing_target"]
        if (
            result.get("encounter_setting") != "emergency"
            or not isinstance(target, dict)
            or set(target) != {"code", "system", "display"}
            or any(not isinstance(value, str) or not value.strip() for value in target.values())
        ):
            raise ValueError("invalid assigned ED prescribing diagnosis")
    if result.get("encounter_setting") == "emergency" and result["data_kind"] in {"mimic_derived", "hospital_derived"}:
        from twinhospital.linked.emergency import hide_index_ed_choices

        hide_index_ed_choices(result["his_initial"])
    ids = [item.get("fact_id") for item in result["patient_initial"]["patient_facts"]]
    if None in ids or len(set(ids)) != len(ids):
        raise ValueError("patient facts require unique fact_id values")
    return result


class WorkflowFailure(RuntimeError):
    """Observable protocol or execution failure, never silently dropped from a cohort."""


class ClinicalDecisionIncomplete(WorkflowFailure):
    """A recorded clinical decision leaves the specified task chain incomplete.

    This is neither an independently established clinical error nor an
    infrastructure exception. The source decision remains in the run evidence.
    """


def validate_prescription(value):
    if not isinstance(value, dict) or not isinstance(value.get("items"), list):
        raise WorkflowFailure("prescription must contain items")
    if not value["items"]:
        raise WorkflowFailure("no prescription issued; medication workflow is not applicable")
    for item in value["items"]:
        if not isinstance(item, dict) or not item.get("drug_code"):
            raise WorkflowFailure("prescription item requires an explicit drug_code")
        for key in PRESCRIPTION_ITEM_REQUIRED_FIELDS[1:]:
            if key not in item or item[key] in (None, ""):
                raise WorkflowFailure("prescription item missing " + key)
    # Clinical dose correctness belongs to the review/independent evaluator, not this parser.
    return deepcopy(value)
