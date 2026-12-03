"""Dispatch a frozen ED study, continuing interrupted assignments at the queue tail."""

import argparse
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import time

from . import rx_study
from .rx_queue_recovery import classify_failure, prepare_resume, verify_resume
from sandbox.experiments.linked.run_batch import _atomic
from sandbox.experiments.linked.technical_attempts import POLICY


class Hold(RuntimeError):
    """A batch invariant failed, or runnable work was exhausted before acceptance."""


@contextmanager
def single_dispatcher(path):
    with path.open('a') as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Hold('Another dispatcher owns this study queue') from exc
        yield


def assignments(spec):
    """Stagger frozen workflows across patients and prepare each shared report once."""
    workflows = spec['conditions']
    cases = [row['case_id'] for row in spec['cases']]
    prepared = set()
    for step in range(len(workflows)):
        for index, case in enumerate(cases):
            workflow = workflows[(index + step) % len(workflows)]
            if workflow[1] != '1' and case not in prepared:
                prepared.add(case)
                yield (case, 'intake', spec['report_seed'])
            for seed in spec['seeds']:
                yield (case, workflow, seed)


class Queue:
    def __init__(self, directory, units, fingerprint, *, delay=30,
                 max_resumes=POLICY['maximum_same_encounter_resumes_per_attempt']):
        self.root = Path(directory)
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.units = list(units)
        self.fingerprint = fingerprint
        self.delay = delay
        self.limit = max_resumes
        self.path = self.root / 'state.json'

    def save(self):
        _atomic(self.path, self.state)

    def event(self, name, unit=None, **fields):
        with (self.root / 'events.jsonl').open('a', encoding='utf-8') as stream:
            print(json.dumps(dict(time=time.time(), event=name, unit=unit, **fields)), file=stream, flush=True)
            os.fsync(stream.fileno())

    def load(self, repaired):
        if self.path.exists():
            self.state = rx_study.read(self.path)
            if (self.state['plan'] != self.fingerprint or
                    set(self.state['items']) != {self.key(u) for u in self.units}):
                raise Hold('Queue identity differs from the frozen study')
            if self.state.get('hold') and not repaired:
                raise Hold('Read the recorded hold; use --resume-after-repair after correcting its cause')
            if repaired:
                self.event('operator_resumed_after_repair', detail=self.state.get('hold'))
                self.state['hold'] = None
            for row in self.state['items'].values():
                if row['status'] == 'running':
                    row['status'] = 'ready'
                    self.event('reconcile_interrupted_dispatch', row['unit'])
                if repaired and row['status'] == 'needs_repair':
                    self.event('requeued_after_repair', row['unit'], previous_retries=row['retries'],
                               order=self.state['next_order'])
                    row.update(status='ready', retries=0, due=0, order=self.state['next_order'])
                    self.state['next_order'] += 1
        else:
            items = {self.key(u): dict(unit=u, status='ready', order=i, due=0, retries=0, launches=0)
                     for i, u in enumerate(self.units)}
            if len(items) != len(self.units):
                raise ValueError('Duplicate scheduled assignment')
            self.state = dict(version=1, plan=self.fingerprint, items=items, next_order=len(items), hold=None)
        self.save()

    @staticmethod
    def key(unit):
        return '/'.join(map(str, unit))

    def run(self, execute, verify, *, workers=1, repaired=False, paused=lambda: False, update=lambda state: None):
        if workers < 1:
            raise ValueError('workers must be positive')
        with single_dispatcher(self.root / 'dispatcher.lock'):
            self.load(repaired)
            items = self.state['items']
            active = {}
            def accept(row):
                row['status'] = 'done'
                self.event('verified', row['unit'], dispatch=row['launches'])
            def hold(row, exc):
                row['status'] = 'needs_repair'
                self.state['hold'] = dict(unit=row['unit'], error=type(exc).__name__, detail=str(exc))
                self.event('batch_hold', row['unit'], detail=str(exc))
            def eligible(row, busy):
                case, workflow, _ = row['unit']
                if row['status'] not in ('ready', 'retry') or row['due'] > time.time() or case in busy:
                    return False
                return (workflow == 'intake' or workflow[1] == '1' or case in prepared)
            prepared = set()
            # Import existing receipts, including work committed between child exit and queue persistence.
            for row in items.values():
                try:
                    verified = verify(tuple(row['unit']))
                    if verified:
                        if row['status'] != 'done':
                            accept(row)
                        if row['unit'][1] == 'intake':
                            prepared.add(row['unit'][0])
                    elif row['status'] == 'done':
                        raise Hold('Previously verified assignment has no verified readback')
                except Exception as exc:
                    hold(row, exc)
                    self.save()
                    update(self.state)
                    raise
            self.save()
            with ThreadPoolExecutor(max_workers=workers) as pool:
                while True:
                    stopping = bool(self.state['hold']) or paused()
                    busy = {row['unit'][0] for row in active.values()}
                    if not stopping:
                        for row in sorted(items.values(), key=lambda r: r['order']):
                            if len(active) >= workers:
                                break
                            if not eligible(row, busy):
                                continue
                            row['status'] = 'running'
                            row['launches'] += 1
                            self.save()
                            self.event('dispatch', row['unit'], dispatch=row['launches'])
                            active[pool.submit(execute, tuple(row['unit']), row['launches'])] = row
                            busy.add(row['unit'][0])
                    update(self.state)
                    if not active:
                        if self.state['hold']:
                            raise Hold(str(self.state['hold']))
                        if stopping:
                            return 'paused'
                        if all(row['status'] == 'done' for row in items.values()):
                            return 'complete'
                        if not any(eligible(dict(row, due=0), set()) for row in items.values()):
                            raise Hold('Remaining assignments need repair or depend on a report needing repair')
                        time.sleep(.5)
                        continue
                    finished, _ = wait(active, timeout=1, return_when=FIRST_COMPLETED)
                    for future in finished:
                        row = active.pop(future)
                        unit = tuple(row['unit'])
                        try:
                            reason = future.result()
                            if reason is None:
                                if not verify(unit):
                                    raise Hold('Worker returned successfully without verifiable output')
                                accept(row)
                                if unit[1] == 'intake':
                                    prepared.add(unit[0])
                            elif row['retries'] >= self.limit:
                                row['status'] = 'needs_repair'
                                self.event('retry_limit', unit, reason=reason, dispatch=row['launches'])
                            else:
                                delay = min(self.delay * 2**min(row['retries'], 3), 300)
                                row.update(status='retry', order=self.state['next_order'],
                                           retries=row['retries']+1, due=time.time()+delay)
                                self.state['next_order'] += 1
                                self.event('requeued_at_tail', unit, reason=reason, dispatch=row['launches'],
                                           due=row['due'], order=row['order'])
                        except Exception as exc:
                            hold(row, exc)
                        self.save()


class Study:
    def __init__(self, args, spec):
        self.args = args
        self.spec = spec
        self.root = args.study
        self.cases = {r['case_id']: r for r in spec['cases']}

    def folder(self, unit):
        case, workflow, seed = unit
        return self.root / ('preparation' if workflow == 'intake' else 'runs') / case / workflow / str(seed)

    def verified(self, unit):
        case, workflow, seed = unit
        folder = self.folder(unit)
        if workflow == 'intake':
            record = rx_study.read(self.cases[case]['path'])
            path = self.root / 'intake' / (rx_study.digest(rx_study.shared_identity(record)) + '.json')
            if not path.is_file():
                return False
            rx_study.require_report(self.root, record)
        else:
            file = folder / 'result.json'
            if not file.is_file():
                return False
            result = rx_study.read(file)
            if result.get('status') != 'completed':
                return False
            identity = rx_study.read(folder / 'identity.json')
            if (result['run_id'], result['case_id'], result['config_id'], result['prescribing_study']['seed']) != (
                    identity['run_id'], case, workflow, seed):
                raise Hold('Signed record belongs to a different assignment')
            rx_study.trial.verify(result)
            from .rx_scores import recorded_workflow_measures
            metrics = recorded_workflow_measures(folder, result, identity)
            exempt = {'report_read_seconds','physician_turns_after_report'} if workflow[1]=='1' else set()
            if {name for name, value in metrics.items() if value is None} != exempt:
                raise Hold('A required manuscript measure is missing or incorrectly applicable')
        verify_resume(folder, require_complete=True)
        return True

    def execute(self, unit, dispatch):
        case, workflow, seed = unit
        folder = self.folder(unit)
        folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        # An orphaned worker may still own this visit after a dispatcher restart.
        with rx_study.locked(folder / 'run.lock'):
            if self.verified(unit):
                return None
            prepare_resume(folder)
        args = self.args
        module = 'handoff.rx_batch_worker' if (folder / 'queue-recovery').exists() else 'handoff.rx_study'
        cmd = [sys.executable, '-B', '-m', module, 'intake' if workflow == 'intake' else 'run',
               '--study', str(self.root), '--profile', str(args.profile), '--case', case]
        if args.revision:
            cmd.extend(('--revision', args.revision))
        if args.data_policy:
            cmd.extend(('--data-policy', str(args.data_policy)))
        if workflow != 'intake':
            cmd.extend(('--condition', workflow, '--seed', str(seed), '--credentials', str(args.credentials)))
            if args.diagnosis_mapping:
                cmd.extend(('--diagnosis-mapping', str(args.diagnosis_mapping)))
        log = folder / 'dispatch.log'
        watched = [folder / name for name in ('result.json', 'continuation.json')]
        def revisions():
            return [p.stat().st_mtime_ns if p.exists() else None for p in watched]
        before = revisions()
        with log.open('ab') as sink:
            start = sink.tell()
            proc = subprocess.run(cmd, stdout=sink, stderr=sink, stdin=subprocess.DEVNULL, check=False)
        if proc.returncode == 0:
            return None
        with log.open('rb') as stream:
            stream.seek(max(start, log.stat().st_size - 8192))
            trace = stream.read().decode('utf-8', 'replace').splitlines()
        cause = next((line.strip() for line in reversed(trace) if line.strip()), '')
        transport = ('httpx.ConnectTimeout:', 'httpx.ReadTimeout:', 'httpx.ConnectError:',
                     'httpx.ReadError:', 'httpcore.ConnectError:')
        if cause.startswith(transport):
            return 'service_connection_interrupted'
        reason = classify_failure(folder) if revisions() != before else None
        if not reason:
            raise Hold(f'Worker exited {proc.returncode}; inspect its private dispatch.log')
        prepare_resume(folder, check_only=True)
        return reason


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ('study', 'profile', 'credentials', 'data-policy', 'diagnosis-mapping'):
        parser.add_argument('--'+flag, type=Path, required=flag in ('study','profile','credentials'))
    parser.add_argument('--revision')
    parser.add_argument('--workers', type=int, default=1)
    parser.add_argument('--resume-after-repair', action='store_true')
    args = parser.parse_args(argv)
    os.umask(0o077)
    spec = rx_study.read(args.study / 'plan.json')
    rx_study.validate_schedule(spec)
    if spec['protocol'] != rx_study.trial.PROTOCOL or spec['implementation'] != rx_study.implementation_hash():
        parser.error('Use the software revision and protocol frozen in this study')
    study = Study(args, spec)
    queue = Queue(args.study / 'queue', assignments(spec), rx_study.digest(spec))
    outcome = queue.run(study.execute, study.verified, workers=args.workers, repaired=args.resume_after_repair,
                        paused=(args.study / 'queue' / 'pause').exists)
    print(json.dumps({'state':outcome, 'counts':dict(Counter(r['status'] for r in queue.state['items'].values()))}))


if __name__ == '__main__':
    main()
