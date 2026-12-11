import json
import stat
import sys
from collections import Counter
from hashlib import sha256
from pathlib import Path

import pytest

from tests.support.batches import closed_batch, write
from twinhospital.handoff import run
from twinhospital.linked import batch_recovery, run_batch


@pytest.mark.parametrize("amend", [False, True])
def test_preview_matches_planner_without_changing_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture, amend: bool
) -> None:
    old = {"batch_recovery.py": "1" * 64}
    current = {"batch_recovery.py": "2" * 64}
    monkeypatch.setattr(run_batch, "code_fingerprint", lambda: current)
    batch = closed_batch(
        tmp_path,
        "source",
        {
            ("fixture-a", "P1"): {
                "status": "driver_error",
                "config_id": "c1",
                "failure_reason": batch_recovery.CONTINUATION_LOCK_REFUSAL,
            },
            ("fixture-a", "P2"): {"status": "failed", "config_id": "c2"},
            ("fixture-b", "P1"): {"status": "interrupted_process_exit", "config_id": "c1"},
            ("fixture-b", "P2"): {"status": "not_run_process_exit", "config_id": "c2"},
        },
        code=old,
    )
    config = tmp_path / "run.local.json"
    write(config, {"batch": batch.name, "batches": ".", "mode": "comparison", "medication_names_only": True})
    name = "continuation_lock_release_v2" if amend else None
    rows = batch_recovery.build_plan(batch, amendment=name)["assignments"]
    pairs = sorted((r["case_id"], r["profile"]) for r in rows)
    expected = {
        "source_statuses": Counter(r["source_status"] for r in rows),
        "recovery_reasons": Counter(r["recovery_reason"] for r in rows),
        "selected_assignments": len(rows),
        "selected_pairs_sha256": sha256(json.dumps(pairs, separators=(",", ":")).encode()).hexdigest(),
    }

    def contents() -> dict:
        return {p: p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()}

    before = contents()
    argv = ["twinhospital.handoff.run", "--config", str(config), "plan-recovery", "--preview"]
    if amend:
        argv += ["--amendment", name]
    monkeypatch.setattr(sys, "argv", argv)
    run.main()
    assert contents() == before
    assert json.loads(capsys.readouterr().out) == expected
    output = tmp_path / "selection.json"
    monkeypatch.setattr(sys, "argv", [*argv, "--preview-output", str(output)])
    run.main()
    assert json.loads(capsys.readouterr().out) == expected
    assert json.loads(output.read_bytes()) == sorted(rows, key=lambda r: (r["case_id"], r["profile"]))
    assert stat.S_IMODE(output.stat().st_mode) == 0o600
    with pytest.raises(ValueError, match="new file"):
        run.main()
    monkeypatch.setattr(sys, "argv", [*argv, "--preview-output", str(run.REPOSITORY_ROOT / "private" / "preview.json")])
    with pytest.raises(ValueError, match="outside the checkout"):
        run.main()
    output.unlink()
    assert contents() == before


def test_empty_preview_and_private_read_error(tmp_path: Path, capsys: pytest.CaptureFixture) -> None:
    batch = closed_batch(
        tmp_path,
        "source",
        {
            (c, p): {"status": "failed", "config_id": config}
            for c in ("fixture-a", "fixture-b")
            for p, config in (("P1", "c1"), ("P2", "c2"))
        },
    )
    run._preview_recovery(batch, None, None, None)
    assert json.loads(capsys.readouterr().out) == {
        "source_statuses": {},
        "recovery_reasons": {},
        "selected_assignments": 0,
        "selected_pairs_sha256": sha256(b"[]").hexdigest(),
    }
    with pytest.raises(ValueError, match="nothing to recover"):
        batch_recovery.build_plan(batch)
    with pytest.raises(ValueError, match="preview refused") as caught:
        run._preview_recovery(batch / "fictional-case-id", None, None, None)
    assert "fictional-case-id" not in str(caught.value)


def test_preview_checks_the_frozen_amendment_release(tmp_path: Path) -> None:
    release = tmp_path / "release"
    linked = release / "src/twinhospital/linked"
    linked.mkdir(parents=True)
    (linked / "run_batch.py").write_text("# fictional runner\n")
    (linked / "batch_recovery.py").write_text("# fictional amendment\n")
    current = run_batch.code_fingerprint(release)
    batch = closed_batch(
        tmp_path,
        "source",
        {
            (c, p): {"status": "not_run_process_exit", "config_id": config}
            for c in ("fixture-a", "fixture-b")
            for p, config in (("P1", "c1"), ("P2", "c2"))
        },
        code={**current, "batch_recovery.py": "1" * 64},
    )
    amendment = "openhis_quarantine_recovery_v1"
    assert len(batch_recovery.preview_assignments(batch, amendment, release)) == 4
    (linked / "run_batch.py").write_text("# changed outside the registered amendment\n")
    with pytest.raises(ValueError, match="beyond the amendment"):
        batch_recovery.preview_assignments(batch, amendment, release)
