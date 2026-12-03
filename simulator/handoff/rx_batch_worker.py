"""Verify the original request hash before issuing any previously interrupted role call."""

from copy import deepcopy
from pathlib import Path
import sys

from . import rx_study
from sandbox.experiments.linked import continuation


_LOOKUP = ('The previous response repeated a lookup that already returned. Use the recorded reply, including '
           'a no-record reply. If a different fact is necessary, request it; otherwise make the requested decision.')
_FORMAT = 'The previous response did not meet the output schema. Return one response in the requested format.'
REPAIR_FEEDBACK = {
    'repeated_history_lookup': _LOOKUP, 'repeated_formulary_lookup': _LOOKUP,
    'repeated_clinical_inquiry': _LOOKUP,
    'prescription_validation_failed': 'The previous selection failed the catalogue or duplicate-name check. '
                                     'Use distinct names exactly as shown in the shared catalogue.',
    'model_output_json_invalid': _FORMAT, 'model_output_contract_invalid': _FORMAT,
    'model_output_boundary_invalid': _FORMAT,
}


class CheckedContinuation(continuation.EncounterContinuation):
    def __init__(self, path, identity):
        super().__init__(path, identity)
        self.bindings = {}
        self.rejected = {}
        latest = {}
        for receipt in (Path(path).parent / 'queue-recovery').glob('*/receipt.json'):
            row = rx_study.read(receipt)
            if row['run_id'] != identity['run_id']:
                raise ValueError('Recovery receipt belongs to another encounter')
            if row['reason'] in REPAIR_FEEDBACK:
                pos = row['entry_position']
                segment = row.get('original_segment')
                if segment is None:
                    segment = rx_study.read(receipt.parent / 'original.json')['segments']
                if segment > latest.get(pos, -1):
                    self.rejected[pos] = row['reason']
                    latest[pos] = segment
            expected = (row['kind'],row['request_hash'])
            if self.bindings.setdefault(row['entry_position'],expected) != expected:
                raise ValueError('Conflicting recovery receipts for this step')

    def invoke(self, kind, request, function, metadata=None):
        bound = self.bindings.get(self.position)
        if bound is not None and bound != (kind,rx_study.digest(request)):
            raise ValueError('Recovered step diverged before external dispatch')
        return super().invoke(kind, request, function, metadata)

    def factory(self, original):
        guard = self

        class CorrectionFactory:
            def session(self, scope, role, model_family=None):
                delegate = original.session(scope, role, model_family)

                class Session:
                    def __getattr__(self, name):
                        return getattr(delegate, name)

                    def respond(self, observation):
                        reason = guard.rejected.get(guard.position)
                        if reason is None:
                            return delegate.respond(observation)
                        repaired = {**deepcopy(observation), 'technical_retry_feedback': REPAIR_FEEDBACK[reason]}
                        evidence = {'reason': reason, 'entry_position':guard.position,
                                    'clinical_input_sha256':rx_study.digest(observation),
                                    'submitted_input_sha256':rx_study.digest(repaired)}
                        path = guard.path.parent / 'queue-recovery' / (
                            f'feedback-{guard.data["segments"]}-{guard.position}.json')
                        rx_study._atomic(path,evidence)
                        return delegate.respond(repaired)

                return Session()

        return super().factory(CorrectionFactory())


if __name__ == '__main__':
    # A process handles exactly one assignment. The clinical worker and its frozen source hash are shared.
    continuation.EncounterContinuation = CheckedContinuation
    rx_study.main(sys.argv[1:])
