import json

import pytest

pytest.importorskip("fcntl")
from twinhospital.linked.native_observation import TABLES, IsolatedObservationDB
from twinhospital.tools import snapshot_equivalence


@pytest.fixture
def snapshot_sql(monkeypatch):
    monkeypatch.setenv("TH_OPENHIS_PROJECT", "twinhospital-exp-smoke-fixture")
    db = IsolatedObservationDB()
    metadata_queries = []

    def value(query):
        if "information_schema.columns" in query:
            metadata_queries.append(query)
            return [
                ("adm_encounter", "patient_id", "bigint", "pg_catalog.int8"),
                ("adm_encounter_location", "patient_id", "smallint", "pg_catalog.int2"),
                ("emr_document", "patient_id", "integer", "pg_catalog.int4"),
                ("emr_document", "encounter_id", "character varying", "pg_catalog.varchar"),
                ("fin_payment_reconciliation", "encounter_id", "text", "pg_catalog.text"),
                ("adm_patient_identifier", "patient_id", "character", "pg_catalog.bpchar"),
                ("adm_charge_item", "encounter_id", "uuid", "pg_catalog.uuid"),
            ]
        assert query.count("coalesce(jsonb_agg(to_jsonb(t) ORDER BY id),'[]'::jsonb)") == len(TABLES)
        return dict(
            arm.split(" FROM public.", 1)[1].split(" t WHERE ", 1)
            for arm in query.removesuffix(") s").split(" UNION ALL ")
        )

    monkeypatch.setattr(db, "value", value)
    return db.snapshot, metadata_queries


def test_snapshot_filters_only_existing_columns_and_reuses_their_types(snapshot_sql):
    snapshot, metadata = snapshot_sql
    where = snapshot({"patient_id": "7", "encounter_id": "e'1"})
    assert set(where) == set(TABLES)
    assert where["adm_patient"] == "id::text='7'"
    assert where["adm_encounter"] == "t.patient_id=7 OR id::text='e''1'"
    assert where["adm_encounter_reason"] == "false"
    assert where["emr_document"] == "t.patient_id=7 OR t.encounter_id='e''1' COLLATE \"default\""
    assert where["adm_charge_item"] == "to_jsonb(t)->>'encounter_id'='e''1'"
    assert (
        where["emr_document_version"]
        == "document_id IN (SELECT id FROM emr_document WHERE patient_id='7' OR encounter_id='e''1')"
    )
    assert (
        where["fin_payment_rec_detail"]
        == "reconciliation_id IN (SELECT id FROM fin_payment_reconciliation WHERE encounter_id::text='e''1')"
    )
    assert "octet_length(t.patient_id)=octet_length('7'::text)" in where["adm_patient_identifier"]
    assert snapshot({"patient_id": "-32768"})["adm_encounter_location"] == "t.patient_id=-32768"
    assert len(metadata) == 1 and "table_schema='public'" in metadata[0]
    assert all(f"'{table}'" in metadata[0] for table in TABLES)


@pytest.mark.parametrize("value", ["bad'number", "007", "-0", "+7", " 7", "7.0", "9223372036854775808", "9" * 100])
def test_integer_scope_requires_the_exact_stored_text(snapshot_sql, value):
    snapshot, _ = snapshot_sql
    where = snapshot({"patient_id": value})
    assert where["adm_encounter"] == where["emr_document"] == "false"
    # The document parent used native integer input. Validate it before casting.
    quoted = "'" + value.replace("'", "''") + "'"
    assert (
        f"pg_input_is_valid({quoted},'pg_catalog.int4') THEN {quoted} END AS pg_catalog.int4)"
        in where["emr_document_version"]
    )


def test_integer_scope_uses_each_columns_range(snapshot_sql):
    snapshot, _ = snapshot_sql
    where = snapshot({"patient_id": "-32769"})
    assert where["adm_encounter_location"] == "false"
    assert where["adm_encounter"] == "t.patient_id=-32769"
    assert snapshot({"patient_id": "0"})["adm_encounter"] == "t.patient_id=0"


@pytest.mark.parametrize("scope", [{}, {"patient_id": None}, {"patient_id": 0, "encounter_id": ""}])
def test_missing_scope_fields_still_allow_explicit_targets(snapshot_sql, scope):
    snapshot, _ = snapshot_sql
    assert set(snapshot(scope).values()) == {"false"}
    where = snapshot({**scope, "targets": {"emr_document": ["doc'1", "002"]}})
    assert where.pop("emr_document") == "id::text='doc''1' OR id::text='002'"
    assert set(where.values()) == {"false"}


def test_equivalence_reports_only_counts_and_table_names(monkeypatch, capsys):
    scopes = [{"patient_id": "private-identifier", "encounter_id": "11"}, {"patient_id": "private-identifier"}]
    visited = []
    empty = {table: [] for table in TABLES}

    class FakeDB:
        def value(self, sql):
            if "jsonb_build_object" in sql:
                assert "public.adm_patient" in sql and "public.adm_encounter" in sql and "UNION" in sql
                return scopes
            assert "to_jsonb(t)->>'patient_id'='private-identifier'" in sql
            return empty

        def snapshot(self, scope):
            visited.append(scope)
            return {**empty, "adm_patient": [{"private-field": "private-value"}]} if "encounter_id" in scope else empty

    monkeypatch.setattr(snapshot_equivalence, "IsolatedObservationDB", lambda _: FakeDB())
    assert snapshot_equivalence.main([]) == 1
    assert visited == scopes
    output = capsys.readouterr()
    assert json.loads(output.out) == {
        "scopes_compared": 2,
        "equal": 1,
        "different": 1,
        "differing_tables": ["adm_patient"],
    }
    assert output.err == ""
