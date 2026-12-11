"""Compare observation snapshots on an idle, isolated OpenHIS instance."""

import argparse
import json
import sys
from pathlib import Path

from twinhospital.linked.native_observation import TABLES, IsolatedObservationDB, q


def old_snapshot(db, scope):
    """The original JSON-predicate builder, kept independent of snapshot()."""
    p, e = scope.get("patient_id"), scope.get("encounter_id")
    targets = scope.get("targets") or {}
    queries = []
    for table in TABLES:
        clauses = []
        for field, val in (("patient_id", p), ("encounter_id", e)):
            if val:
                clauses.append("to_jsonb(t)->>" + q(field) + "=" + q(val))
        if table == "adm_patient" and p:
            clauses.append("id::text=" + q(p))
        if table == "adm_encounter" and e:
            clauses.append("id::text=" + q(e))
        for ident in targets.get(table, []):
            clauses.append("id::text=" + q(ident))
        if table == "emr_document_version" and (p or e):
            cond = " OR ".join(
                x for x in [("patient_id=" + q(p)) if p else "", ("encounter_id=" + q(e)) if e else ""] if x
            )
            clauses.append("document_id IN (SELECT id FROM emr_document WHERE " + cond + ")")
        if table == "fin_payment_rec_detail" and (p or e):
            cond = " OR ".join(
                x for x in [("patient_id::text=" + q(p)) if p else "", ("encounter_id::text=" + q(e)) if e else ""] if x
            )
            clauses.append("reconciliation_id IN (SELECT id FROM fin_payment_reconciliation WHERE " + cond + ")")
        where = " OR ".join(clauses) if clauses else "false"
        queries.append(
            "SELECT "
            + q(table)
            + " AS table_name,coalesce(jsonb_agg(to_jsonb(t) ORDER BY id),'[]'::jsonb) AS rows FROM public."
            + table
            + " t WHERE "
            + where
        )
    return db.value("SELECT json_object_agg(table_name,rows) FROM (" + " UNION ALL ".join(queries) + ") s")


def compare(db):
    scopes = db.value("""
        SELECT coalesce(json_agg(scope), '[]'::json) FROM (
            SELECT jsonb_build_object('patient_id',patient_id::text,'encounter_id',id::text) AS scope FROM public.adm_encounter
            UNION SELECT jsonb_build_object('patient_id',id::text) FROM public.adm_patient
            UNION SELECT jsonb_build_object('patient_id',patient_id::text) FROM public.adm_encounter WHERE patient_id IS NOT NULL
        ) s""")  # noqa: E501
    equal, differing_tables = 0, set()
    for scope in scopes:
        old, new = old_snapshot(db, scope), db.snapshot(scope)
        if old == new:
            equal += 1
        else:
            differing_tables.update(table for table in TABLES if old[table] != new[table])
    return {
        "scopes_compared": len(scopes),
        "equal": equal,
        "different": len(scopes) - equal,
        "differing_tables": sorted(differing_tables),
    }


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--deployment-dir", type=Path, help="Existing isolated OpenHIS deployment")
    args = parser.parse_args(argv)
    try:
        result = compare(IsolatedObservationDB(args.deployment_dir))
    except Exception:
        # Database errors can quote patient values. Keep diagnostics data-free too.
        parser.exit(2, "Snapshot comparison could not finish.\n")
    print(json.dumps(result))
    return int(bool(result["different"]))


if __name__ == "__main__":
    sys.exit(main())
