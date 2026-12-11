"""Write a fictional emergency case and its catalogues for trying the ED designs without credentialed data.

The case follows the runtime case format of the prepared ED cohort (data/README.md#runtime-case-json):
a patient story that the chart repeats, three report waves and one prescribing checkpoint at ED departure.
Every value is invented. The formulary uses generic drug names and the diagnosis list uses public
ICD-10-CM titles. The engineering reference is a plausible answer for this invented case, not a clinician
judgement.

Output folder:
  cases/fict_copd_001.json   the case          manifest.json        for `handoff.inputs pack --manifest`
  formulary_directory.json   names to sign     catalog.json         OpenHIS product map
  products.sql               product fixture   conditions.sql       diagnosis fixture
  diagnosis_mapping.json     `--diagnosis-catalog`
  reference.fictional.json   `handoff.run report --reference`
"""

import argparse
import json
import os
from hashlib import sha256
from pathlib import Path
from typing import Any

from twinhospital.handoff.mimic_formulary import LOCATION, sql_values, stable_number, unit_code
from twinhospital.linked.cases import VERSION, validate_case
from twinhospital.linked.contracts import digest, runtime_case
from twinhospital.linked.formulary_search import FILENAME, FormularyDirectory

DIRECTORY_VERSION = "twinhospital-fictional-ed/1"
SOURCE = "Fictional case written for TwinHospital testing"
ICD10 = "ICD-10-CM"
CASE_ID = "fict_copd_001"
PRODUCT_BASE = 8730000000000000000
CONDITION_BASE = 8730500000000000000
UNIT_SYSTEM = 279125561775755265
QUANTITY_UNIT = unit_code("catalogue unit")

# Generic names across the five study groups, so that the prescriber has to choose.
PRODUCTS = (
    ("Acetaminophen tablet", "acetaminophen"),
    ("Albuterol inhaler", "albuterol"),
    ("Albuterol nebulizer solution", "albuterol"),
    ("Albuterol-ipratropium nebulizer solution", "albuterol+ipratropium"),
    ("Amoxicillin-clavulanate tablet", "amoxicillin+clavulanate"),
    ("Aspirin tablet", "aspirin"),
    ("Azithromycin tablet", "azithromycin"),
    ("Budesonide-formoterol inhaler", "budesonide+formoterol"),
    ("Ceftriaxone injection", "ceftriaxone"),
    ("Cephalexin capsule", "cephalexin"),
    ("Doxycycline tablet", "doxycycline"),
    ("Enoxaparin injection", "enoxaparin"),
    ("Furosemide injection", "furosemide"),
    ("Furosemide tablet", "furosemide"),
    ("Guaifenesin syrup", "guaifenesin"),
    ("Heparin injection", "heparin"),
    ("Insulin glargine injection", "insulin glargine"),
    ("Insulin regular injection", "insulin regular"),
    ("Ipratropium nebulizer solution", "ipratropium"),
    ("Levofloxacin tablet", "levofloxacin"),
    ("Lisinopril tablet", "lisinopril"),
    ("Magnesium sulfate injection", "magnesium sulfate"),
    ("Metformin tablet", "metformin"),
    ("Methylprednisolone injection", "methylprednisolone"),
    ("Metoprolol succinate tablet", "metoprolol"),
    ("Nitrofurantoin capsule", "nitrofurantoin"),
    ("Nitroglycerin sublingual tablet", "nitroglycerin"),
    ("Ondansetron injection", "ondansetron"),
    ("Oxygen", "oxygen"),
    ("Pantoprazole tablet", "pantoprazole"),
    ("Piperacillin-tazobactam injection", "piperacillin+tazobactam"),
    ("Potassium chloride tablet", "potassium chloride"),
    ("Prednisone tablet", "prednisone"),
    ("Sodium chloride 0.9% infusion", "sodium chloride"),
    ("Tiotropium inhaler", "tiotropium"),
    ("Vancomycin injection", "vancomycin"),
)
DIAGNOSES = (
    ("J44.1", "Chronic obstructive pulmonary disease with (acute) exacerbation"),
    ("J44.0", "Chronic obstructive pulmonary disease with (acute) lower respiratory infection"),
    ("J44.9", "Chronic obstructive pulmonary disease, unspecified"),
    ("J96.01", "Acute respiratory failure with hypoxia"),
    ("J96.02", "Acute respiratory failure with hypercapnia"),
    ("J18.9", "Pneumonia, unspecified organism"),
    ("J20.9", "Acute bronchitis, unspecified"),
    ("J45.901", "Unspecified asthma with (acute) exacerbation"),
    ("U07.1", "COVID-19"),
    ("I50.9", "Heart failure, unspecified"),
    ("I10", "Essential (primary) hypertension"),
    ("E11.9", "Type 2 diabetes mellitus without complications"),
    ("N39.0", "Urinary tract infection, site not specified"),
    ("R06.02", "Shortness of breath"),
)
REFERENCE = {
    CASE_ID: {
        "medication_expression": (
            "(Albuterol-ipratropium nebulizer solution or Albuterol nebulizer solution) and "
            "(Prednisone tablet or Methylprednisolone injection) and "
            "(Azithromycin tablet or Doxycycline tablet)"
        ),
        "ed_primary_icd": {"code": "J44.1", "icd_version": 10},
        "disposition": "admit",
        "reference_kind": "fictional_engineering_reference",
    }
}


def ref(kind, *parts):
    return f"{kind}_" + digest([CASE_ID, *parts])[:24]


def timed(hours):
    return {
        "event_offset_hours": hours,
        "recorded_offset_hours": hours,
        "event_time_known": True,
        "basis": "Hours from ED arrival in this fictional case.",
    }


UNTIMED = {"basis": "History predating arrival; exact time is not recorded.", "event_time_known": False}


def note(kind, display, key, time):
    return {
        "kind": kind,
        "display": display,
        "status": "documented",
        "source_kind": SOURCE + ": ED note",
        "source_ref": ref("src", *key),
        "time": time,
    }


def result(key, name, value, unit, hours, available_at, flag=None, source="ED laboratory"):
    return {
        "record_id": ref("obs", *key),
        "name": name,
        "value_raw": value,
        "unit_raw": unit,
        "flag_raw": flag,
        "status": "final",
        "available_at": available_at,
        "source_kind": f"{SOURCE}: {source}",
        "time": timed(hours),
    }


# Patient facts: (fact_id, topic, words, status, chart copy). The chart copies are the present illness
# that the physician must learn from the patient in emergency-v2.
FACTS = (
    ("dyspnea", "chief_complaint", "I've been more and more short of breath for three days.", "reported", True),
    (
        "sputum",
        "symptom_progression",
        "I'm coughing up more phlegm than usual, and since yesterday it's green.",
        "reported",
        True,
    ),
    (
        "rescue_use",
        "symptom_progression",
        "I've needed my rescue inhaler six or seven times a day, and it only helps a little.",
        "reported",
        True,
    ),
    ("fever", "fever", "I haven't had a fever or chills.", "denied", True),
    ("chest_pain", "chest_pain", "I don't have any chest pain.", "denied", False),
    ("leg_swelling", "leg_swelling", "My ankles aren't swollen.", "denied", False),
    (
        "history",
        "past_medical_history",
        "I have COPD and high blood pressure. I was in hospital for my lungs about a year ago.",
        "reported",
        False,
    ),
    (
        "medications",
        "medications",
        "I use a tiotropium inhaler every morning, an albuterol inhaler when I need "
        "it, and lisinopril 10 mg once a day.",
        "reported",
        False,
    ),
    ("allergy", "allergy_history", "Penicillin gave me a rash years ago.", "reported", False),
    (
        "smoking",
        "social_history",
        "I smoked a pack a day for about forty years and quit five years ago.",
        "reported",
        False,
    ),
    ("home_oxygen", "home_oxygen", "I don't use oxygen at home.", "denied", False),
    ("contacts", "sick_contacts", "My grandson had a cold last week.", "reported", False),
)


def build_case(directory):
    demographics = {"age": 67, "sex": "F", "age_status": "fictional", "source_kind": SOURCE}
    facts, story = [], []
    for fact_id, topic, words, status, charted in FACTS:
        fact: dict[str, Any] = {
            "fact_id": fact_id,
            "topic": topic,
            "value": words,
            "status": status,
            "reporter": "patient",
            "source_kind": SOURCE + ": patient account",
        }
        if charted:
            fact["source_refs"] = [ref("src", "story", fact_id)]
            story.append(note("ed_collateral_history", "Patient states: " + words, ("story", fact_id), UNTIMED))
        facts.append(fact)
    prior = ref("enc", "prior-admission")
    chart = {
        "demographics": demographics,
        "time_basis": {
            "history_offset_origin": "index_ED_arrival",
            "new_visit_offset_hours": 0,
            "ed_prescribing_schedule": "single_prescription_v1",
            # The prepared ED-100 cohort sets these two in every case; keep the same code paths.
            "ed_order_action_protocol": "primary_treatment_decisions_v1",
            "ed_pharmacy_review": "post_signature_review_v1",
            "ed_order_checkpoints": [{"decision_seconds": 18000, "release_before_seconds": 18000}],
            "ed_decision_offsets_hours": {
                "presentation": 0.75,
                "reassessment": 5.0,
                "reassessment_release_before": 5.0,
            },
        },
        "historical_encounters": [
            {
                "encounter_ref": prior,
                "role": "prior_admission",
                "status": "finished",
                "setting": "inpatient",
                "source_setting": "inpatient",
                "admission_offset_hours": -8904.0,
                "discharge_offset_hours": -8808.0,
                "relative_discharge_days": -367,
                "source_kind": SOURCE + ": prior admission",
                "diagnoses": [
                    {
                        "record_id": ref("dx", "prior", code),
                        "source_encounter_ref": prior,
                        "status": "final",
                        "display": display,
                        "source_sequence": str(n),
                        "source_kind": SOURCE,
                        "coding": {"system": ICD10, "code": code},
                    }
                    for n, (code, display) in enumerate(
                        [("J44.1", DIAGNOSES[0][1]), ("I10", "Essential (primary) hypertension")], 1
                    )
                ],
            }
        ],
        "historical_orders": [],
        "historical_observations": [
            {
                **result(
                    ("prior", "creatinine"),
                    "Creatinine",
                    "0.8",
                    "mg/dL",
                    -8880.0,
                    "history",
                    source="prior admission laboratory",
                ),
                "source_encounter_ref": prior,
            },
            {
                **result(
                    ("prior", "eosinophils"),
                    "Eosinophils",
                    "2.4",
                    "%",
                    -8880.0,
                    "history",
                    source="prior admission laboratory",
                ),
                "source_encounter_ref": prior,
            },
        ],
        "allergy_record": {
            "status": "allergy_reported",
            "source_kind": SOURCE + ": allergy list",
            "as_of_offset_hours": 0,
            "items": [{"name": "Penicillin", "reaction": "Rash", "source_kind": SOURCE}],
        },
        "current_use_record": {
            "status": "patient_reported",
            "source_kind": SOURCE + ": medication list",
            "as_of_offset_hours": 0,
            "items": [
                {
                    "record_id": ref("rx", "home", name),
                    "name": name,
                    "dose": dose,
                    "route": route,
                    "frequency": frequency,
                    "current_use_status": "reported_taking",
                    "source_kind": SOURCE,
                }
                for name, dose, route, frequency in (
                    ("Tiotropium inhaler", "2 puffs", "inhaled", "once daily"),
                    ("Albuterol inhaler", "2 puffs", "inhaled", "as needed"),
                    ("Lisinopril tablet", "10 mg", "oral", "once daily"),
                )
            ],
        },
        "current_observations": [
            result(("triage", name), name, value, unit, 0.1, "physician_consultation", flag, "ED triage")
            for name, value, unit, flag in (
                ("Heart rate", "104", "beats/min", "abnormal"),
                ("Respiratory rate", "26", "breaths/min", "abnormal"),
                ("Oxygen saturation", "87", "% on room air", "abnormal"),
                ("Blood pressure", "148/86", "mmHg", None),
                ("Temperature", "37.2", "C", None),
            )
        ],
        "ed_workup": [
            note("triage_reason", "Shortness of breath", ("triage",), timed(0.05)),
            *story,
            note(
                "ed_collateral_history",
                "Prior history: COPD with one admission for an exacerbation last year; "
                "hypertension; former smoker, 40 pack-years.",
                ("prior-history",),
                UNTIMED,
            ),
            note(
                "ed_diagnostic_finding",
                "Exam: speaks in short phrases; diffuse expiratory wheeze with prolonged "
                "expiration; accessory muscle use; no leg edema; alert and oriented.",
                ("exam",),
                timed(0.3),
            ),
        ],
        "ed_diagnostic_reports": [
            result(("vbg", "ph"), "Venous pH", "7.33", "", 0.5, "presentation", "abnormal"),
            result(("vbg", "pco2"), "Venous pCO2", "54", "mmHg", 0.5, "presentation", "abnormal"),
            result(("poc", "glucose"), "Glucose (point of care)", "132", "mg/dL", 0.4, "presentation"),
        ],
        "ed_reassessment_workup": [
            note(
                "ed_diagnostic_finding",
                "ECG: sinus tachycardia at 102 per minute; no acute ST changes.",
                ("ecg",),
                timed(1.0),
            ),
            {
                **note("repeat_vitals", "Repeat vital signs", ("repeat-vitals",), timed(2.5)),
                "measurements": [
                    {"name": "Oxygen saturation", "value": "91", "unit": "% on 2 L nasal cannula"},
                    {"name": "Respiratory rate", "value": "22", "unit": "breaths/min"},
                    {"name": "Heart rate", "value": "96", "unit": "beats/min"},
                ],
            },
        ],
        "ed_reassessment_reports": [
            result(("lab", name), name, value, unit, hours, "ed_reassessment", flag, source)
            for name, value, unit, hours, flag, source in (
                ("White blood cells", "11.8", "K/uL", 1.4, "abnormal", "ED laboratory"),
                ("Hemoglobin", "13.9", "g/dL", 1.4, None, "ED laboratory"),
                ("Eosinophils", "2.1", "%", 1.4, None, "ED laboratory"),
                ("Sodium", "139", "mEq/L", 1.6, None, "ED laboratory"),
                ("Potassium", "4.1", "mEq/L", 1.6, None, "ED laboratory"),
                ("Bicarbonate", "31", "mEq/L", 1.6, "abnormal", "ED laboratory"),
                ("Creatinine", "0.9", "mg/dL", 1.6, None, "ED laboratory"),
                ("Troponin T", "<0.01", "ng/mL", 1.8, None, "ED laboratory"),
                ("NT-proBNP", "180", "pg/mL", 1.8, None, "ED laboratory"),
                ("SARS-CoV-2 and influenza PCR", "Not detected", "", 2.2, None, "ED laboratory"),
                (
                    "Chest radiograph",
                    "Hyperinflated lungs. No focal consolidation, effusion or pneumothorax.",
                    "",
                    1.2,
                    None,
                    "ED radiology",
                ),
                ("Venous pCO2 (repeat)", "50", "mmHg", 3.5, "abnormal", "ED laboratory"),
            )
        ],
        "ed_closing_reports": [
            result(
                ("sputum", "gram"),
                "Sputum Gram stain",
                "Moderate neutrophils; mixed flora",
                "",
                5.0,
                "closing",
                source="ED microbiology",
            )
        ],
    }
    case = {
        "schema_version": VERSION,
        "case_id": CASE_ID,
        "patient_key": "fict_patient_001",
        "group": "copd",
        "data_kind": "synthetic_independent",
        "split": "development",
        "encounter_setting": "emergency",
        "ed_prescribing_target": {"code": "J44.1", "system": ICD10, "display": DIAGNOSES[0][1]},
        "formulary": [],
        "formulary_directory": directory.descriptor,
        "patient_initial": {
            "demographics": demographics,
            "patient_facts": facts,
            "communication_profile": {"style": "concise", "intentional_misreport": False},
        },
        "his_initial": chart,
        "evaluation": {
            "clinical_reference_status": "fictional_engineering_reference",
            "not_a_treatment_recommendation": True,
        },
        "provenance": {
            "source_kind": "independently_constructed",
            "uses_patient_records": False,
            "source_dataset": None,
            "construction_version": "fictional-ed-v1",
            "purpose": "engineering tests of the ED designs; not a validated clinical case",
        },
    }
    validate_case(case)
    runtime_case(case)
    return case


def catalogues():
    products, catalog = [], {}
    for number, (name, ingredient) in enumerate(PRODUCTS, 1):
        code = f"FICT-{number:03}"
        products.append({"drug_code": code, "name": name, "ingredient": ingredient, "name_only": True})
        catalog[code] = {
            "medicationDefinitionId": str(PRODUCT_BASE + number),
            "catalog_bus_no": code,
            "quantity_unit_code": QUANTITY_UNIT,
            "dispenseLocationId": LOCATION,
            "name_only": True,
            "catalogue_version": DIRECTORY_VERSION,
        }
    directory = {
        "version": DIRECTORY_VERSION,
        "native_mapping_sha256": digest(catalog),
        "official_names": sorted(name for name, _ in PRODUCTS),
        "official_formulary_codes": [],
        "recorded_name_sources": {},
        "products": products,
    }
    return directory, catalog


def products_sql(products, catalog):
    # Terminology rows reuse the cohort fixture's identities: OpenHIS keeps one row per system and code.
    term = (stable_number([UNIT_SYSTEM, QUANTITY_UNIT]), UNIT_SYSTEM, QUANTITY_UNIT, "catalogue unit")
    rows = [
        (
            int(catalog[p["drug_code"]]["medicationDefinitionId"]) - PRODUCT_BASE,
            p["drug_code"],
            p["name"],
            QUANTITY_UNIT,
            "Fictional generic name for TwinHospital testing",
        )
        for p in products
    ]
    return f"""BEGIN;
SET LOCAL standard_conforming_strings = on;
SELECT pg_advisory_xact_lock(831107122);
CREATE TEMP TABLE th_fx_terms (n bigint PRIMARY KEY, system_id bigint, code text, label text) ON COMMIT DROP;
INSERT INTO th_fx_terms VALUES
{sql_values([term])};
CREATE TEMP TABLE th_fx_products (n bigint PRIMARY KEY, sku text UNIQUE, name text, quantity_unit text,
                                  provenance text) ON COMMIT DROP;
INSERT INTO th_fx_products VALUES
{sql_values(rows)};

INSERT INTO ter_concept(id,code_system_id,tenant_id,created_at,is_deleted,is_active,code,display,definition,sort_order)
SELECT 8710300000000000000+n,system_id,1,now(),false,true,code,label,'TwinHospital catalogue unit',0
FROM th_fx_terms ON CONFLICT DO NOTHING;

INSERT INTO med_medication_definition
(id,tenant_id,created_at,is_deleted,version,bus_no,name,domain_enum,med_version,name_en,category_code,merchandise_name,
 purchase_unit_code,split_unit_code,active_flag,rx_flag,total_volume,dose_unit_code,package_unit_code,stock_unit_code,
 method_code,location_id,status_enum,org_id,definition,purchase_unit_ratio,stock_unit_ratio,package_unit_ratio,
 official_verified_flag,data_provenance,source_version,source_url)
SELECT {PRODUCT_BASE}+n,1,now(),false,0,sku,name,'WESTERN','fictional',name,'2',name,
       quantity_unit,quantity_unit,true,true,NULL,NULL,quantity_unit,quantity_unit,NULL,
       {LOCATION},'ACTIVE',322663105141149696,provenance,1,1,1,
       false,'TWINHOSPITAL_FICTIONAL','{DIRECTORY_VERSION}',NULL
FROM th_fx_products ON CONFLICT(id) DO NOTHING;

INSERT INTO wkf_inventory_item
(id,tenant_id,created_at,is_deleted,version,category_code,item_table,item_id,name,inventory_status_enum,supplier_id,
 description_text,unit_code,quantity,lot_number,production_date,expiration_date,validity_mon,location_id,packaging_levels)
SELECT {PRODUCT_BASE + 100000000000000}+n,1,now(),false,0,'MEDICATION','med_medication_definition',{PRODUCT_BASE}+n,
       name,'ACTIVE',4100000000000000004,'Virtual hospital supply',quantity_unit,100000,sku,current_date,
       current_date+interval '5 years',60,{LOCATION},1 FROM th_fx_products ON CONFLICT(id) DO NOTHING;

INSERT INTO adm_charge_item_definition
(id,tenant_id,created_at,is_deleted,version,instance_table,instance_id,charge_name,status_enum,org_id,type_code,
 yb_type,price_type_code,lot_no,price_value,priority,official_verified_flag,data_provenance,price_source)
SELECT {PRODUCT_BASE + 1000000000000000}+n*10+k,1,now(),false,0,'med_medication_definition',{PRODUCT_BASE}+n,
       name,'ACTIVE',322663105141149696,'1001','SELF_PAY',pricing.kind,
       CASE WHEN pricing.kind='LOT_NUMBER_PRICE' THEN sku END,1.00,0,false,'SIMULATED','Virtual hospital fixture'
FROM th_fx_products CROSS JOIN (VALUES(1,'SALE'),(2,'LOT_NUMBER_PRICE'),(3,'PURCHASE')) pricing(k,kind)
ON CONFLICT(id) DO NOTHING;

DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM th_fx_terms t JOIN ter_concept c ON (c.code_system_id,c.code)=(t.system_id,t.code)
                 WHERE c.is_active AND NOT c.is_deleted) OR
     EXISTS (SELECT FROM th_fx_products p JOIN med_medication_definition m ON m.id={PRODUCT_BASE}+p.n
             WHERE (m.bus_no,m.name,m.package_unit_code,m.active_flag,m.is_deleted,m.location_id)
                IS DISTINCT FROM (p.sku,p.name,p.quantity_unit,true,false,{LOCATION}::bigint)) OR
     EXISTS (SELECT FROM th_fx_products p JOIN med_medication_definition m ON m.bus_no=p.sku
             WHERE m.id<>{PRODUCT_BASE}+p.n) THEN
    RAISE EXCEPTION 'Fictional product catalogue conflicts with an existing OpenHIS identity';
  END IF;
END $$;
COMMIT;
"""


def conditions_sql():
    values = ",".join(
        f"({n},'{code}','{display.replace(chr(39), chr(39) * 2)}')" for n, (code, display) in enumerate(DIAGNOSES, 1)
    )
    return f"""BEGIN;
INSERT INTO cln_condition_definition(id,tenant_id,created_at,is_deleted,version,source_enum,condition_code,clinic_code,name,status_enum,yb_flag,yb_match_flag,official_verified_flag,description,data_provenance,source_version)
SELECT {CONDITION_BASE}+n,1,now(),false,0,'general_dx',code,code,name,'ACTIVE',false,false,false,
'TwinHospital fictional test terminology entry; the physician agent chooses after consultation',
'TWINHOSPITAL_FICTIONAL','{DIRECTORY_VERSION}'
FROM (VALUES{values}) v(n,code,name)
ON CONFLICT(id) DO NOTHING;
COMMIT;
"""  # noqa: E501


def diagnosis_mapping():
    return {
        code: {
            "code": code,
            "display": display,
            "system": ICD10,
            "conditionDefinitionId": str(CONDITION_BASE + n),
            "provenance": "fictional_test_terminology",
        }
        for n, (code, display) in enumerate(DIAGNOSES, 1)
    }


def write(output):
    directory_data, catalog = catalogues()
    directory = FormularyDirectory(directory_data)
    case = build_case(directory)
    (output / "cases").mkdir(parents=True)
    files = {
        FILENAME: directory_data,
        "catalog.json": catalog,
        "diagnosis_mapping.json": diagnosis_mapping(),
        "reference.fictional.json": REFERENCE,
        f"cases/{CASE_ID}.json": case,
    }
    for name, value in files.items():
        (output / name).write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (output / "products.sql").write_text(products_sql(directory_data["products"], catalog), encoding="utf-8")
    (output / "conditions.sql").write_text(conditions_sql(), encoding="utf-8")
    path = output / "cases" / f"{CASE_ID}.json"
    row = {key: case[key] for key in ("case_id", "patient_key", "data_kind", "group", "split")}
    row.update(
        path=path.relative_to(output).as_posix(),
        file_sha256=sha256(path.read_bytes()).hexdigest(),
        case_hash=digest(case),
        runtime_input_hash=digest(runtime_case(case)),
    )
    (output / "manifest.json").write_text(json.dumps({"cases": [row]}, indent=2) + "\n", encoding="utf-8")
    return case


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False, mode=0o700)
    write(output)
    print(f"Prepared the fictional ED case {CASE_ID} in {output}.")


if __name__ == "__main__":
    main()
