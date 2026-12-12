---
name: verify-twinhospital
description: Verify changes to TwinHospital's encounter engine, analysis and reporting with the fictional pytest suite, frozen workflow digests, Ruff and Pyright.
---

# Verify TwinHospital

Use Python 3.12 from the repository root. These checks use fictional fixtures and mock services. They need no credentials, real records, OpenHIS provisioning or model endpoint. On Windows, run the commands inside WSL. Set a Linux environment outside the checkout before invoking uv to protect the Windows `.venv`.

```bash
export UV_PROJECT_ENVIRONMENT="$HOME/venvs/twinhospital-uv"
```

Use the project's synced development environment. Run `uv sync --frozen` when setting it up. Leave both golden recording switches unset for verification.

```bash
unset TH_WRITE_GOLDEN TH_WRITE_CLINICAL
```

For focused analysis and reporting regressions, run the following checks.

```bash
uv run --no-sync pytest -q \
  tests/test_post_run_analysis.py::test_analysis_requires_a_score_for_each_completed_run \
  tests/test_post_run_analysis.py::test_repeat_input_cannot_be_counted_twice \
  tests/test_merged_report.py::test_interrupted_report_preserves_snapshot
```

For changes to cited fields, dispensing or replay, run the relevant tests.

```bash
uv run --no-sync pytest -q tests/test_emergency_v4_reporting.py tests/test_pharmacy_fulfilment.py tests/test_ward_replay.py
```

Full verification exercises all 27 fictional workflows and compares the observed model inputs and hospital operations with their recorded digests.

```bash
uv run --no-sync pytest -q tests
uv run --no-sync ruff check
uv run --no-sync ruff format --check
uv run --no-sync pyright
```

Report the tested revision, pytest count and static-check results. A fictional regression run cannot verify a live study. Use the study's own release and receipts for historical or operational questions. Follow the [project data rules](../../../AGENTS.md#data-and-privacy-rules).
