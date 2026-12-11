"""Run one ED encounter under its assigned consultation, prescribing and note conditions."""

from twinhospital.linked import emergency, soap_visit, soap_visit_v4


def run_visit(execution, conditions):
    execution.register()
    execution.preconsult(conditions["preconsult"])
    visit = soap_visit_v4 if execution.design == emergency.DESIGN_V4 else soap_visit
    visit.run_visit(execution, conditions)
