"""Count stopped dispatches in one frozen study's queue journal."""

import argparse
from collections import Counter, defaultdict
import json
from pathlib import Path


def summarize(plan, events):
    groups = {patient['case_id']: patient['group'] for patient in plan['cases']}
    conditions = set(plan['conditions'])
    seen = set()
    counts = defaultdict(Counter)
    assignments = defaultdict(set)
    attempts = Counter()
    stopped_preparations = Counter()
    administrative = Counter()
    holds = Counter()
    for event in events:
        kind = event['event']
        if kind not in {'requeued_at_tail', 'retry_limit', 'batch_hold'}:
            continue
        case, workflow, seed = event['unit']
        group = groups[case]
        preparation = workflow == 'intake'
        if ((preparation and seed != plan['report_seed']) or
                (not preparation and (workflow not in conditions or seed not in plan['seeds']))):
            raise ValueError('Queue event is outside the frozen assignments')
        stage = 'shared_intake' if preparation else 'encounter'
        if kind == 'batch_hold':
            holds[stage] += 1
            continue
        unit = (case, workflow, seed)
        dispatch = (*unit, event['dispatch'])
        if dispatch in seen:
            raise ValueError('Multiple stop causes for the same dispatch')
        seen.add(dispatch)
        reason = event['reason']
        if reason == 'interrupted_local_step':
            administrative[stage] += 1
        elif preparation:
            stopped_preparations[reason] += 1
        else:
            counts[reason][group] += 1
            assignments[reason].add(unit)
            attempts[unit] += 1
    return {
        'scope': 'Recorded queue stops. Batch holds require separate inspection.',
        'planned_encounters': len(groups) * len(conditions) * len(plan['seeds']),
        'planned_shared_intakes': len(groups),
        'documented_failed_attempts': sum(attempts.values()),
        'assignments_with_documented_failure': len(attempts),
        'assignments_with_multiple_failed_attempts': sum(n > 1 for n in attempts.values()),
        'attempt_reasons': {key: sum(values.values()) for key, values in counts.items()},
        'disease_counts': {key: {g: values[g] for g in sorted(set(groups.values()))}
                           for key, values in counts.items()},
        'affected_assignments_by_reason': {key: len(units) for key, units in assignments.items()},
        'shared_intake_stops': dict(stopped_preparations),
        'administrative_interruptions': dict(administrative),
        'batch_holds_to_inspect': dict(holds),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--study', type=Path, required=True)
    study = parser.parse_args().study
    plan = json.loads((study/'plan.json').read_bytes())
    with (study/'queue/events.jsonl').open(encoding='utf-8') as stream:
        print(json.dumps(summarize(plan, (json.loads(line) for line in stream)), indent=2, sort_keys=True))


if __name__ == '__main__':
    main()
