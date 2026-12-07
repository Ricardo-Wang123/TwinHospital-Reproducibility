"""Verify the original request hash before issuing any previously interrupted role call."""

from copy import deepcopy
from pathlib import Path
import sys

from . import rx_retry_format, rx_study
from sandbox.experiments.linked import continuation, ollama


_LOOKUP = ('The previous response repeated a lookup that already returned. Use the recorded reply, including '
           'a no-record reply. If a different fact is necessary, request it; otherwise make the requested decision.')
_FORMAT = 'The previous response did not meet the output schema. Return one response in the requested format.'
REPAIR_FEEDBACK = {
    'repeated_history_lookup': _LOOKUP, 'repeated_formulary_lookup': _LOOKUP,
    'repeated_clinical_inquiry': 'Review the recorded reply. If the request was rejected, correct its fields. '
                                 'Use search_formulary for orderable drug names or make your own decision.',
    'prescription_validation_failed': 'The previous selection failed the catalogue or duplicate-name check. '
                                     'Use distinct names exactly as shown in the shared catalogue.',
    'model_output_json_invalid': _FORMAT, 'model_output_contract_invalid': _FORMAT,
    'model_output_boundary_invalid': _FORMAT,
}


class CheckedContinuation(continuation.EncounterContinuation):
    def __init__(self, path, identity, *, retry_output_limit=False):
        super().__init__(path, identity, retry_output_limit=retry_output_limit)
        self.bindings = {}
        self.rejected = {}
        self.rejected_records = {}
        self.queries_by_scope = {}
        self.catalogue_pages = {}
        self.corrected_scopes = {}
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
                    self.rejected_records[pos] = receipt.parent / 'result.json'
                    latest[pos] = segment
            expected = (row['kind'],row['request_hash'])
            if self.bindings.setdefault(row['entry_position'],expected) != expected:
                raise ValueError('Conflicting recovery receipts for this step')

    def invoke(self, kind, request, function, metadata=None):
        bound = self.bindings.get(self.position)
        if bound is not None and bound != (kind,rx_study.digest(request)):
            raise ValueError('Recovered step diverged before external dispatch')
        obs = request.get('observation',{}) if kind == 'role' else {}
        chart = obs.get('action') == 'choose_ed_destination'
        catalogue = obs.get('action') in ('propose_medication_names','sign_medication_names') and obs.get('names_only_response')
        if chart or catalogue:
            scope = request['scope']
            expected = 'repeated_history_lookup' if chart else 'repeated_formulary_lookup'
            if self.rejected.get(self.position) == expected:
                self.corrected_scopes[scope] = expected
            if catalogue:
                pages = self.catalogue_pages.setdefault(scope,{})
                for page in obs.get('medication_name_search_results',[]):
                    pages[(page['query'].strip().casefold(),page['offset'])] = {
                        k:page[k] for k in ('query','offset','page_size','total')}
        answer = super().invoke(kind, request, function, metadata)
        if ((chart or catalogue) and isinstance(answer,dict)
                and answer.get('action') == ('read_history' if chart else 'search_formulary')):
            self.queries_by_scope.setdefault(scope,[]).append(deepcopy(answer))
        return answer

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
                        previous_queries = guard.queries_by_scope.get(scope, ())
                        if (reason is None and previous_queries and observation.get('action') in
                                ('choose_ed_destination','sign_medication_names','propose_medication_names')):
                            reason = guard.corrected_scopes.get(scope)
                        if reason is None:
                            return delegate.respond(observation)
                        previous = {}
                        if (reason in ('repeated_history_lookup', 'repeated_formulary_lookup')
                                and guard.position in guard.rejected_records):
                            path = guard.rejected_records[guard.position]
                            calls = rx_study.read(path).get('calls', []) if path.is_file() else []
                            if calls:
                                previous = calls[-1].get('response') or {}
                        feedback = rx_retry_format.correction(reason, observation, previous, REPAIR_FEEDBACK[reason],
                            previous_queries, guard.catalogue_pages.get(scope,{}).values())
                        repaired = {**deepcopy(observation), 'technical_retry_feedback': feedback}
                        evidence = {'reason': reason, 'entry_position':guard.position,
                                    'clinical_input_sha256':rx_study.digest(observation),
                                    'submitted_input_sha256':rx_study.digest(repaired)}
                        if isinstance(feedback, dict):
                            evidence['correction_format'] = feedback['mode']
                            evidence['scope_followup'] = guard.position not in guard.rejected
                        path = guard.path.parent / 'queue-recovery' / (
                            f'feedback-{guard.data["segments"]}-{guard.position}.json')
                        rx_study._atomic(path,evidence)
                        return delegate.respond(repaired)

                return Session()

        return super().factory(CorrectionFactory())


def main(argv):
    # A recovery worker handles one assignment. Use the directory already verified by work_one.
    load_directory = rx_study.directory_for_case
    original_format = ollama.response_format
    directory = None

    def for_case(case, path):
        nonlocal directory
        directory = load_directory(case, path)
        return directory

    rx_study.directory_for_case = for_case
    continuation.EncounterContinuation = CheckedContinuation
    ollama.response_format = lambda messages: rx_retry_format.response_format(messages, original_format, directory)
    rx_study.main(argv)


if __name__ == '__main__':
    main(sys.argv[1:])
