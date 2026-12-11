"""Load frozen encounters and verify their signed ED closure against OpenHIS."""

from copy import deepcopy
import json
from pathlib import Path
from collections.abc import Iterable, Iterator

from twinhospital.linked.attempt_view import batch_assignments
from twinhospital.linked.outcomes import classify, StatusClass
from twinhospital.linked.contracts import digest, runtime_case
from twinhospital.linked.ed_destination import OPERATION as DISPOSITION_OPERATION
from twinhospital.linked.emergency import DESIGNS, verified_closure
from twinhospital.linked.linked_acceptance import attempt_label


def read(path):
    return Path(path).read_text(encoding="utf-8")


def recorded_runs(
    batch: Path, case_rows: Iterable[dict], *, include_prior: bool = True
) -> Iterator[tuple[dict, dict, Path, dict]]:
    paths = {r["case_id"]: Path(r["path"]) for r in case_rows}
    summary = json.loads(read(batch / "batch_summary.json"))
    specification = json.loads(read(batch / "specification.json"))
    design = specification.get("scenario_design")
    if design not in DESIGNS:
        raise ValueError("Expected a frozen ED specification")
    seen = set()
    for attempts in batch_assignments(batch, summary, include_prior=include_prior, allow_missing_index=True):
        for item in (*attempts.prior, attempts.latest):
            cid, profile, record = item.case_id, item.profile, item.record
            if not record.get("result_path"):
                continue
            number = record.get("attempt_number", 1)
            if type(number) is not int or number < 1:
                raise ValueError("Invalid attempt number in the batch index")
            label = attempt_label(profile, number)
            path = Path(record["result_path"]).resolve()
            if not path.is_relative_to((batch / cid).resolve()) or (cid, label) in seen:
                raise ValueError("Unexpected result path or duplicate assignment")
            seen.add((cid, label))
            run = json.loads(read(path))
            case = json.loads(read(paths[cid]))
            # emergency-v2 runs also record the prescribing setting of their batch.
            if (
                run["case_id"] != cid
                or run.get("scenario_design") != design
                or run.get("prescribing_diagnosis") != specification.get("prescribing_diagnosis")
                or run["input_hash"] != digest(runtime_case(case))
                or run["run_id"] != batch.name + ":" + cid + ":" + label
                or run["status"] != record["status"]
            ):
                raise ValueError("Result and frozen case/assignment differ")
            yield case, run, path, record


def verify_live(cfg):
    from twinhospital.linked.native_his import NativeOpenHISPort

    observed = 0
    specification = json.loads(read(cfg.batch / "specification.json"))
    for _, run, path, record in recorded_runs(
        cfg.batch,
        json.loads(read(cfg.path("manifest")))["cases"],
        include_prior=not specification.get("medication_names_only"),
    ):
        if classify(record).status_class != StatusClass.COMPLETED or record.get("invalidated"):
            continue
        native = NativeOpenHISPort(path.parents[2] / "native", credentials_path=cfg.credentials, base_url=cfg.his_url)
        binding = native._binding(run)
        evidence = verified_closure(run)
        fresh = deepcopy(run)
        order = binding["orders"][evidence["order_id"]]
        rows = native._read_valid_signed_order(binding, order) if order["native_ids"] else []
        doc = native._client("doctor").post("/document/getContent", {"documentId": evidence["document_id"]})
        for event in fresh["events"]:
            if event.get("event") == "business_operation":
                if event["operation"] == "note.attest":
                    event["response"]["readback"] = doc
                elif event["operation"] == DISPOSITION_OPERATION and event["response"].get("data", {}).get(
                    "document_id"
                ):
                    # The disposition is its own locked document; read it again as well.
                    event["response"]["readback"] = native._client("doctor").post(
                        "/document/getContent", {"documentId": event["response"]["data"]["document_id"]}
                    )
                elif (
                    event["operation"] == "order.attest"
                    and event["response"]["data"].get("order_id") == evidence["order_id"]
                ):
                    event["response"]["readback"] = rows
        if verified_closure(fresh) != evidence:
            raise ValueError("Live signed ED record differs from the run evidence")
        observed += 1
    print(f"Live ED closures verified: {observed}")
    return observed
