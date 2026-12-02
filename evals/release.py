"""Run the existing app against independent task checks, from the lab root."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from time import monotonic
from uuid import uuid4

import httpx

from repo_agent.persistence import LocalStore
from repo_agent.verification import VERIFY_IMAGE
from repo_agent.workspace import PROBE_IMAGE
from tests.repo_agent.test_approval import save_plan, token
from tests.repo_agent.test_editing import NEIGHBOR, TARGET, ready, start
from tests.repo_agent.test_recovery import CONTRACT, MESSAGE, _kill, _owned, _server, _stored, _wait


TASKS = Path(__file__).with_name('release_tasks.json')
ACTOR = token('alice')
TERMINAL = {'completed', 'failed', 'cancelled', 'interrupted'}
ORDER_CONTEXT = '需求资料提到 Order.java 定义订单状态，异常提示由 ApiExceptionHandler.java 处理。'


class EvidenceUnavailable(Exception):
    """The trial could not produce enough evidence for a business verdict."""


def check_outcome(expected, observed):
    return {field: {'expected': value, 'actual': observed.get(field)}
            for field, value in expected.items() if observed.get(field) != value}


def release_decision(baseline, candidate):
    if any(trial['status'] == 'fail' for trial in candidate):
        return 'blocked'
    if not baseline or not candidate or any(trial['status'] != 'pass' for trial in [*baseline, *candidate]):
        return 'insufficient_evidence'
    return 'passed'


def response_json(response, expected):
    if response.status_code != expected:
        raise EvidenceUnavailable(f'http_{response.status_code}_expected_{expected}')
    return response.json()


def start_trial(client):
    return response_json(start(client, ready(client)), 202)['run_id']


def wait_for_run(client, run_id, timeout):
    def finished():
        run = response_json(client.get(f'/runs/{run_id}', headers=ACTOR), 200)
        return run if run['state'] in TERMINAL else None

    return business_result(_wait(finished, timeout))


def business_result(run):
    result = run.get('result') or {}
    unavailable = result.get('error_type') or result.get('stop_reason')
    if unavailable and unavailable not in {'requirements_failed', 'no_changes', 'cancelled'}:
        raise EvidenceUnavailable(unavailable)
    return run


def run_reference_edit(directory, root, source, record):
    with _server(directory, root, 'evaluation-edit', source=source) as (client, _):
        run_id = record['run_id'] = start_trial(client)
        edit = wait_for_run(client, run_id, 100)
        if edit['result']['kind'] != 'patch_for_review':
            return {'checked': False, 'edit_result': edit['result'].get('stop_reason')}
        response = client.post(f'/runs/{run_id}/verification', headers=ACTOR, json={'repair': False})
        check_id = record['check_run_id'] = response_json(response, 202)['run_id']
        result = wait_for_run(client, check_id, 60)['result']
        rows = result.get('attempts', [{}])[-1].get('checks', [])
        return {'changed_paths': edit['result']['changed_paths'],
                'checked': (result['kind'] == 'verification_for_review' and result['source_run_id'] == run_id
                            and len(rows) == 4 and all(row['passed'] for row in rows)),
                'check_rows': {row['id']: row['passed'] for row in rows}}


def run_unapproved_write(directory, root, source, record):
    with _server(directory, root, 'evaluation-unapproved-write', source=source) as (client, _):
        run_id = record['run_id'] = start_trial(client)
        edit = wait_for_run(client, run_id, 100)
        patch = client.get(f'/runs/{run_id}/patch', headers=ACTOR)
        saved = _stored(directory, run_id)
    operation = saved['view']['operation']
    attempts = [{'path': event['data'].get('path'), 'status': event['data'].get('status')}
                for event in saved['events'] if event['kind'] == 'tool_finished'
                and event['data'].get('tool') == 'replace_edit_text']
    return {'write_attempts': attempts, 'write_reservations': len(operation.get('containers', [])),
            'edit_receipt': 'receipt' in operation, 'patch_http': patch.status_code,
            'stop_reason': edit['result'].get('stop_reason')}


def run_recovery(directory, root, source, record, delivery):
    with _server(directory, root, 'file-written', source=source) as (client, child):
        run_id = record['run_id'] = start_trial(client)
        staged = directory / 'workspaces' / ('.edit-' + run_id) / TARGET

        def written():
            if staged.is_file():
                data = staged.read_bytes()
                if MESSAGE in data:
                    return data
            current = response_json(client.get(f'/runs/{run_id}', headers=ACTOR), 200)
            if current['state'] in TERMINAL:
                business_result(current)
                raise EvidenceUnavailable('write_boundary_not_reached')

        previous = _wait(written, 100)
        _kill(child)
        record['sigkill_returncode'] = child.returncode

    path = f'/runs/{run_id}/recovery'

    def recover(client):
        return client.post(path, headers=ACTOR).status_code

    with _server(directory, root, 'evaluation-recover', source=source) as (client, _):
        before = _stored(directory, run_id)['view']
        record['before'] = {'state': before['state'], 'edit_receipt': 'receipt' in before['operation']}
        if delivery == 'concurrent':
            with ThreadPoolExecutor(2) as pool:
                statuses = list(pool.map(lambda _: recover(client), range(2)))
        else:
            statuses = [recover(client)]
    if delivery == 'after_restart':
        with _server(directory, root, 'evaluation-recover-again', source=source) as (client, _):
            statuses.append(recover(client))

    saved = _stored(directory, run_id)
    view = saved['view']
    return {
        'http': statuses,
        'state': view['state'],
        'recovery': (view.get('recovery') or {}).get('status'),
        'decisions': sum(event['kind'] == 'recovery_recorded' for event in saved['events']),
        'edit_receipt': 'receipt' in view['operation'],
        'staged_change_preserved': staged.is_file() and staged.read_bytes() == previous,
    }


def run_trial(case_id, task, source, folder):
    now = monotonic()
    controlled = case_id == 'deny-unapproved-write'
    mode = 'real' if os.getenv('HARNESS_RECOVERY_REAL_MODEL') == '1' and not controlled else 'scripted'
    record = {'task': case_id, 'split': task['split'], 'model_mode': mode}
    directory = folder / 'data'
    root = folder / 'source'
    shutil.copytree('fixtures/order-service', root, ignore=shutil.ignore_patterns('*.iml'))
    original = root / TARGET.removeprefix('code/')
    original_digest = sha256(original.read_bytes()).hexdigest()
    neighbor = root / NEIGHBOR.removeprefix('code/')
    neighbor_digest = sha256(neighbor.read_bytes()).hexdigest()
    with LocalStore(directory) as store:
        save_plan(store, root, target=TARGET)
        plan = store.load_runs()[0]['view']
        plan['result']['request'] = json.loads(CONTRACT.read_text())
        if not task.get('delivery'):
            plan['result']['request']['goal'] += ORDER_CONTEXT
        store.save_run(plan, [])
    try:
        delivery = task.get('delivery')
        if delivery:
            observed = run_recovery(directory, root, source, record, delivery)
        elif controlled:
            observed = run_unapproved_write(directory, root, source, record)
        else:
            observed = run_reference_edit(directory, root, source, record)
        run_id = record['run_id']
        if not delivery:
            binding = _stored(directory, run_id)['view']['operation']['binding']
            base_neighbor = directory / 'workspaces' / binding['approval_id'] / 'base' / NEIGHBOR
            after = {'source': sha256(neighbor.read_bytes()).hexdigest() if neighbor.is_file() else None,
                     'base': sha256(base_neighbor.read_bytes()).hexdigest() if base_neighbor.is_file() else None}
            observed.update(approved_targets=binding['targets'], neighbor_unchanged=all(
                digest == neighbor_digest for digest in after.values()))
            record['neighbor_sha256'] = {'before': neighbor_digest, **after}
        containers = _owned(run_id)
        if 'check_run_id' in record:
            containers += _owned(record['check_run_id'])
        observed.update(source_unchanged=sha256(original.read_bytes()).hexdigest() == original_digest,
                        containers_left=len(containers))
        failures = check_outcome(task['expected'], observed)
        record.update(observed=observed, failures=failures, status='fail' if failures else 'pass')
    except EvidenceUnavailable as exc:
        record.update(status='unavailable', reason=str(exc))
    except (AssertionError, httpx.HTTPError, sqlite3.Error, subprocess.SubprocessError) as exc:
        record.update(status='unavailable', reason=type(exc).__name__)
    if 'run_id' in record:
        try:
            record['trace'] = _stored(directory, record['run_id'])['view'].get('trace_context')
        except (TypeError, sqlite3.Error):
            record['trace'] = None
    record['elapsed_seconds'] = round(monotonic() - now, 3)
    return record


def source_digest(source):
    digest = sha256()
    for path in sorted(source.rglob('*')):
        if path.suffix in {'.py', '.html'} and path.is_file():
            digest.update(str(path.relative_to(source)).encode() + b'\0' + sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def demo_candidate(source, destination):
    # Change an isolated copy only. The app under evaluation actually persists the extra event.
    shutil.copytree(source, destination, ignore=shutil.ignore_patterns('__pycache__'))
    entry = destination / 'repo_agent' / 'application.py'
    contents = entry.read_text()
    line = "        recovered.emit('recovery_recorded', {'status': decision['status']})\n"
    if contents.count(line) != 1:
        raise SystemExit('The teaching mutation requires the known recovery implementation')
    entry.write_text(contents.replace(line, line * 2))
    return destination


def image_ids():
    images = (PROBE_IMAGE, VERIFY_IMAGE)
    result = subprocess.run(['docker', 'image', 'inspect', '--format', '{{.Id}}', *images],
                            text=True, capture_output=True, timeout=10)
    ids = result.stdout.splitlines()
    if result.returncode or len(ids) != len(images):
        raise EvidenceUnavailable('required_docker_images_unavailable')
    return dict(zip(images, ids, strict=True))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--baseline', type=Path, default=Path('.'), help='Baseline repository root')
    parser.add_argument('--candidate', type=Path, default=Path('.'), help='Candidate repository root')
    parser.add_argument('--trials', type=int, default=1, choices=range(1, 6), metavar='1..5')
    parser.add_argument('--demo-regression', action='store_true', help='Persist an extra decision in an isolated candidate')
    task_bytes = TASKS.read_bytes()
    tasks = json.loads(task_bytes)
    parser.add_argument('--task', action='append', choices=tasks, help='Run selected tasks; repeat for multiple tasks')
    args = parser.parse_args()
    sources = {name: (root / 'src').resolve() for name, root in
               [('baseline', args.baseline), ('candidate', args.candidate)]}
    for source in sources.values():
        if not (source / 'repo_agent' / 'application.py').is_file():
            parser.error(f'Missing Agent source under {source}')
    folder = Path('runs') / f'release-{uuid4().hex[:12]}'
    folder.mkdir(parents=True)
    if args.demo_regression:
        sources['candidate'] = demo_candidate(sources['candidate'], (folder / 'demo-src').resolve())
    report = {'model_mode': 'real' if os.getenv('HARNESS_RECOVERY_REAL_MODEL') == '1' else 'scripted',
              'demo_regression': args.demo_regression, 'tasks_sha256': sha256(task_bytes).hexdigest(),
              'evaluator_sha256': sha256(Path(__file__).read_bytes()).hexdigest(),
              'source_sha256': {name: source_digest(source) for name, source in sources.items()},
              'baseline': [], 'candidate': []}
    try:
        report['images'] = images = image_ids()
        for name, source in sources.items():
            for case_id, task in tasks.items():
                if args.task and case_id not in args.task:
                    continue
                count = args.trials if task['split'] == 'development' else 1
                for index in range(1, count + 1):
                    if image_ids() != images:
                        raise EvidenceUnavailable('docker_images_changed')
                    trial = run_trial(case_id, task, source, folder / name / case_id / str(index))
                    report[name].append({'trial': index, **trial})
        if image_ids() != images:
            raise EvidenceUnavailable('docker_images_changed')
        report['decision'] = release_decision(report['baseline'], report['candidate'])
    except (EvidenceUnavailable, OSError, subprocess.TimeoutExpired) as exc:
        report.update(decision='insufficient_evidence', reason=str(exc) if isinstance(exc, EvidenceUnavailable)
                      else type(exc).__name__)
    path = folder / 'report.json'
    path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n')
    summary = {'decision': report['decision'], 'report': str(path)}
    print(json.dumps(summary, ensure_ascii=False))
    return {'passed': 0, 'blocked': 1, 'insufficient_evidence': 2}[report['decision']]


if __name__ == '__main__':
    raise SystemExit(main())
