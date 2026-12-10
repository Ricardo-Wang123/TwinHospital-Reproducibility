"""Run one ED encounter under its assigned consultation, prescribing and note conditions."""
from sandbox.experiments.linked import soap_visit


def run_visit(execution, conditions):
    execution.register()
    execution.preconsult(conditions["preconsult"])
    soap_visit.run_visit(execution, conditions)
