from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
RUNNER = ROOT / 'tools/ci/run_parallel_unittest.py'


def module():
    sys.path.insert(0, str(RUNNER.parent))
    try:
        spec = importlib.util.spec_from_file_location('ci_parallel_test_subject', RUNNER)
        value = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(value)
        return value
    finally:
        sys.path.pop(0)


@contextmanager
def repository(hot=None, rest=None):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory).resolve()
        bodies = {
            '.gitignore': 'out/\n*.json\nshared.txt\n__pycache__/\n',
            'tests/__init__.py': '', 'tests/workflow/__init__.py': '',
            'tests/workflow/test_limited_usage.py': hot or '''
                import os, pathlib, unittest
                class Hot(unittest.TestCase):
                    def test_isolated(self):
                        root=pathlib.Path.cwd()
                        self.assertEqual(pathlib.Path(os.environ['GITHUB_WORKSPACE']),root)
                        self.assertEqual((root/'tasks/release-2-16/seed.txt').read_text(),'seed')
                        (root/'shared.txt').write_text('hot')
            ''',
            'tests/test_other.py': rest or '''
                import pathlib, unittest
                class Other(unittest.TestCase):
                    def test_isolated(self):
                        p=pathlib.Path('shared.txt')
                        self.assertFalse(p.exists())
                        p.write_text('other')
            ''',
        }
        for name, body in bodies.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(textwrap.dedent(body), encoding='utf-8')
        for name in ['run_unittest.py', 'run_parallel_unittest.py']:
            path = root / 'tools/ci' / name
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(RUNNER.parent / name, path)
        archive = root / 'fixtures/release-2-16-tests.zip'
        archive.parent.mkdir()
        with zipfile.ZipFile(archive, 'w') as stream:
            stream.writestr('seed.txt', 'seed')
        for arguments in [('init', '-q'), ('config', 'user.email', 'ci@example.invalid'),
                          ('config', 'user.name', 'CI fixture'), ('config', 'core.autocrlf', 'false'),
                          ('add', '.'), ('commit', '-qm', 'isolated runner fixture')]:
            subprocess.run(['git', '-c', 'maintenance.auto=false', '-c', 'gc.auto=0', *arguments],
                           cwd=root, check=True, capture_output=True)
        yield root


def timing_bytes(ids, durations):
    timing = {
        'schemaVersion': 'alk-ci-test-timings.v1',
        'status': 'PASS',
        'sourceHead': 'older-local-run',
        'testsRun': len(ids),
        'coverage': {'complete': True, 'notStarted': []},
        'inventory': [{'id': case, 'module': case.rsplit('.', 2)[0]} for case in ids],
        'cases': [{'id': case, 'completed': True, 'seconds': seconds}
                  for case, seconds in zip(ids, durations, strict=True)],
    }
    return json.dumps(timing).encode()


class CiParallelRunnerTests(unittest.TestCase):
    def test_balanced_partition_keeps_interleaved_module_fixtures_together(self):
        runner = module()
        names = ['example.repeated', 'example.between', 'example.nested',
                 runner.HOT_MODULE, 'example.large', 'example.small']
        classes = [type('Case', (unittest.TestCase,), {'__module__': name}) for name in names]
        groups = [unittest.TestSuite([case()]) for case in classes]
        groups[2] = unittest.TestSuite([classes[0](), groups[2]])
        suite = unittest.TestSuite(groups)
        discovered = list(runner.serial.inventory(suite))
        weights = dict(zip(names, (10, 15, 15, 30, 20, 10), strict=True))

        self.assertEqual(runner.balanced_partition(suite, discovered, weights), [[0, 1, 2, 5], [3, 4]])
        self.assertIsNone(runner.balanced_partition(suite, discovered[:-1], weights))
        del weights[names[-1]]
        self.assertIsNone(runner.balanced_partition(suite, discovered, weights))

    def test_prior_timings_only_influence_scheduling(self):
        hot = '''
            import unittest
            class Hot(unittest.TestCase):
                def test_isolated(self):
                    pass
            def load_tests(loader, tests, pattern):
                return Hot('test_isolated')
        '''
        with repository(hot=hot) as root:
            ids = ['tests.test_other.Other.test_isolated',
                   'tests.workflow.test_limited_usage.Hot.test_isolated']
            path = root / 'previous.json'
            raw = timing_bytes(ids, (4.0, 17.0))
            path.write_bytes(raw)
            result, value = self.run_fixture(root, '--balance-by-timings', str(path))
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(value['coverageComplete'])
            self.assertEqual(value['testsRun'], 2)
            self.assertEqual(value['scheduling']['strategy'], 'balanced-modules')
            self.assertEqual(value['scheduling']['timingsSHA256'], hashlib.sha256(raw).hexdigest())
            self.assertFalse((root / 'shared.txt').exists())

    def test_disjoint_timings_preserve_zero_weights_and_require_module_coverage(self):
        first = timing_bytes(['tests.test_other.Other.test_isolated'], [4.0])
        for module, strategy in [('tests.workflow.test_limited_usage', 'balanced-modules'),
                                 ('tests.test_obsolete', 'default-partition')]:
            with self.subTest(module=module), repository() as root:
                second = timing_bytes([module + '.Hot.test_isolated'], [0.0])
                (root / 'a.json').write_bytes(first)
                (root / 'b.json').write_bytes(second)
                result, value = self.run_fixture(root, '--balance-by-timings', 'a.json', 'b.json')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(value['coverageComplete'])
                self.assertEqual(value['testsRun'], 2)
                self.assertEqual(value['scheduling'], {
                    'strategy': strategy,
                    'timingsSHA256s': [hashlib.sha256(raw).hexdigest() for raw in (first, second)],
                })

    def test_overlapping_or_invalid_second_report_refuses_before_workers(self):
        for second in [timing_bytes(['tests.test_other.Other.test_different'], [1]), b'{}']:
            with self.subTest(second=second), repository() as root:
                (root / 'a.json').write_bytes(timing_bytes(['tests.test_other.Other.test_isolated'], [0]))
                (root / 'b.json').write_bytes(second)
                result, value = self.run_fixture(root, '--balance-by-timings', 'a.json', 'b.json')
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(value['status'], 'FAIL')
                self.assertEqual(value['workers'], [])
                self.assertFalse((root / 'out/test-timings').exists())

    def test_third_timing_report_is_a_usage_error(self):
        for extra in [('c',), ('--balance-by-timings', 'c')]:
            with self.subTest(extra=extra), repository() as root:
                result, value = self.run_fixture(root, '--balance-by-timings', 'a', 'b', *extra)
                self.assertEqual(result.returncode, 2)
                self.assertIn('at most two reports', result.stderr)
                self.assertIsNone(value)

    def test_invalid_prior_timings_refuse_before_launching_workers(self):
        with repository() as root:
            path = root / 'previous.json'
            path.write_text('{"schemaVersion":"alk-ci-test-timings.v1","status":"FAIL"}', encoding='utf-8')
            result, value = self.run_fixture(root, '--balance-by-timings', str(path))
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(value['status'], 'FAIL')
            self.assertEqual(value['workers'], [])
            self.assertFalse((root / 'out/test-timings').exists())

    def test_fixture_git_never_launches_detached_maintenance(self):
        with tempfile.TemporaryDirectory() as directory:
            trace = Path(directory).resolve() / 'git-trace.jsonl'
            environment = dict(GIT_TRACE2_EVENT=str(trace), GIT_CONFIG_COUNT='2',
                               GIT_CONFIG_KEY_0='maintenance.auto', GIT_CONFIG_VALUE_0='true',
                               GIT_CONFIG_KEY_1='maintenance.autoDetach', GIT_CONFIG_VALUE_1='true')
            with patch.dict(os.environ, environment), repository():
                pass
            events = [json.loads(line) for line in trace.read_text().splitlines()]
            self.assertTrue(any(event.get('event') == 'start' and 'commit' in event.get('argv', [])
                                for event in events))
            automatic = [event for event in events if event.get('event') == 'child_start'
                         and ('maintenance' in event.get('argv', [])
                              or ('gc' in event.get('argv', []) and '--auto' in event.get('argv', [])))]
            self.assertFalse(automatic, automatic)

    def run_fixture(self, root, *arguments):
        result = subprocess.run(
            [sys.executable, '-B', str(RUNNER), '--out', 'out/test-timings.json', *arguments],
            cwd=root, capture_output=True, text=True, timeout=60,
            env=dict(os.environ, PYTHONDONTWRITEBYTECODE='1'),
        )
        path = root / 'out/test-timings.json'
        return result, json.loads(path.read_text()) if path.exists() else None

    def test_two_workers_preserve_coverage_and_isolate_mutations(self):
        with repository() as root:
            before = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root)
            result, value = self.run_fixture(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(value['mode'], 'parallel')
            self.assertEqual(value['testsRun'], 2)
            self.assertTrue(value['coverageComplete'])
            self.assertEqual(len(value['workers']), 2)
            self.assertFalse((root / 'shared.txt').exists())
            self.assertEqual(subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root), before)
            for number in range(2):
                folder = root / 'out/test-timings' / str(number)
                self.assertTrue((folder / 'stderr.log').exists())
                self.assertEqual(json.loads((folder / 'test-timings.json').read_text())['status'], 'PASS')
                self.assertEqual(json.loads((folder / 'roster.json').read_text())['schemaVersion'],
                                 'alk-ci-worker-roster.v2')

    def test_whole_nested_module_preserves_duplicate_ids_and_fixtures(self):
        hot = '''
            import unittest
            events=[]
            def setUpModule(): events.append('module')
            def tearDownModule(): assert events==['module','class','body','body','endclass']
            class Hot(unittest.TestCase):
                @classmethod
                def setUpClass(cls): events.append('class')
                @classmethod
                def tearDownClass(cls): events.append('endclass')
                def test_case(self): events.append('body')
            def load_tests(loader,tests,pattern):
                return unittest.TestSuite([unittest.TestSuite([Hot('test_case'),Hot('test_case')])])
        '''
        with repository(hot=hot) as root:
            result, value = self.run_fixture(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(value['testsRun'], 3)
            self.assertEqual(sum(x['id'].endswith('Hot.test_case') for x in value['inventory']), 2)

    def test_worker_failure_waits_other_group_without_serial_retry(self):
        hot = '''
            import unittest
            class Hot(unittest.TestCase):
                def test_failure(self): self.fail('intentional worker failure')
        '''
        rest = '''
            import pathlib,time,unittest
            class Other(unittest.TestCase):
                def test_completed(self):
                    time.sleep(0.1)
                    pathlib.Path('shared.txt').write_text('completed')
        '''
        with repository(hot, rest) as root:
            result, value = self.run_fixture(root)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(value['status'], 'FAIL')
            reports = [json.loads(p.read_text()) for p in (root / 'out/test-timings').glob('*/test-timings.json')]
            self.assertEqual(sorted(x['status'] for x in reports), ['FAIL', 'PASS'])
            self.assertEqual(sum(x['testsRun'] for x in reports), 2)
            self.assertFalse((root / 'shared.txt').exists())

    def test_unqualified_suite_runs_original_serial_once(self):
        with repository() as root:
            (root / 'tests/workflow/test_limited_usage.py').unlink()
            subprocess.run(['git', 'add', '-u'], cwd=root, check=True, capture_output=True)
            subprocess.run(['git', 'commit', '-qm', 'no qualifying module'], cwd=root,
                           check=True, capture_output=True)
            result, value = self.run_fixture(root)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(value['mode'], 'serial')
            self.assertEqual(value['testsRun'], 1)
            self.assertEqual((root / 'shared.txt').read_text(), 'other')
            self.assertFalse((root / 'out/test-timings').exists())

    def test_dirty_source_and_unsafe_selection_refuse_before_tests(self):
        with repository() as root:
            (root / 'tests/test_other.py').write_text('raise AssertionError("must not import")')
            result, value = self.run_fixture(root)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn('clean committed', value['failure'])
            self.assertFalse((root / 'shared.txt').exists())
        with repository() as root:
            result, value = self.run_fixture(root, '--start', '../outside')
            self.assertNotEqual(result.returncode, 0)
            self.assertIsNone(value)
            output = root / 'out/test-timings.json'
            output.parent.mkdir(exist_ok=True)
            original = '{"status":"PASS","stale":true}'
            output.write_text(original)
            result, _ = self.run_fixture(root)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(output.read_text(), original)
            self.assertFalse((root / 'shared.txt').exists())

    def test_ambiguous_or_fixture_merging_partitions_are_not_qualified(self):
        value = module()

        class Other(unittest.TestCase):
            def test_case(self):
                pass

        class Hot(Other):
            pass

        Other.__module__ = 'controlled.same_module'
        Hot.__module__ = value.HOT_MODULE
        def other():
            return unittest.TestSuite([Other('test_case')])

        def hot():
            return unittest.TestSuite([Hot('test_case')])
        suites = [unittest.TestSuite([other(), hot(), other()]),
                  unittest.TestSuite([other(), hot(), hot()]),
                  unittest.TestSuite([unittest.TestSuite([Hot('test_case'), Other('test_case')]), other()])]
        for suite in suites:
            with self.subTest(suite=suite):
                self.assertIsNone(value.partition(suite, list(value.serial.inventory(suite))))

    def test_worker_roster_mismatch_refuses_before_body(self):
        value = module()
        hot = '''
            import pathlib, unittest
            class Hot(unittest.TestCase):
                def test_body(self):
                    pathlib.Path('shared.txt').write_text('executed', encoding='utf-8')
        '''
        with repository(hot=hot) as root:
            head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip()
            clone = root / 'out/clone'
            clone.parent.mkdir()
            value.clone_source(root, clone, head, time.monotonic() + 30)
            inspect_suite = (
                'import sys,json,unittest;sys.path.insert(0,"tools/ci");import run_unittest as r;'
                's=unittest.TestLoader().discover("tests",top_level_dir=".");'
                'groups=[list(r.inventory(c)) for c in s];'
                'i=next(i for i,g in enumerate(groups) if g and '
                'g[0]["module"]=="tests.workflow.test_limited_usage");'
                'print(json.dumps(dict(fullInventory=list(r.inventory(s)),indices=[i],selectedInventory=groups[i])))'
            )
            baseline = json.loads(subprocess.check_output(
                [sys.executable, '-B', '-c', inspect_suite], cwd=clone, timeout=30,
            ))
            valid = {
                'schemaVersion': 'alk-ci-worker-roster.v1', 'sourceHead': head,
                **baseline,
            }
            compact = {
                'schemaVersion': value.serial.WORKER_ROSTER_SCHEMA, 'sourceHead': head,
                'fullInventorySha256': value.serial.inventory_digest(baseline['fullInventory']),
                'selectedInventorySha256': value.serial.inventory_digest(baseline['selectedInventory']),
                'indices': baseline['indices'],
            }

            def invoke(roster, name):
                (clone / 'roster.json').write_text(json.dumps(roster), encoding='utf-8')
                output = f'{name}.json'
                result = subprocess.run(
                    [sys.executable, '-B', str(clone / 'tools/ci/run_unittest.py'),
                     '--worker-roster', 'roster.json', '--out', output],
                    cwd=clone, capture_output=True, timeout=30,
                )
                return result, json.loads((clone / output).read_text(encoding='utf-8'))

            marker = clone / 'shared.txt'
            for roster in (valid, compact):
                result, report = invoke(roster, roster['schemaVersion'])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(report['status'], 'PASS')
                self.assertEqual(report['testsRun'], 1)
                self.assertEqual(marker.read_text(encoding='utf-8'), 'executed')
                marker.unlink()

            changes = [
                (valid, {'sourceHead': '0' * 40}), (valid, {'fullInventory': []}),
                (valid, {'selectedInventory': []}), (valid, {'indices': baseline['indices'] * 2}),
                (compact, {'sourceHead': '0' * 40}),
                (compact, {'fullInventorySha256': value.serial.inventory_digest(baseline['fullInventory'][::-1])}),
                (compact, {'selectedInventorySha256': value.serial.inventory_digest(baseline['selectedInventory'] * 2)}),
                (compact, {'indices': baseline['indices'] * 2}),
                (compact, {'indices': [True]}), (compact, {'indices': [1000]}),
            ]
            for number, (roster, change) in enumerate(changes):
                with self.subTest(version=roster['schemaVersion'], change=change):
                    result, report = invoke({**roster, **change}, f'bad-report-{number}')
                    self.assertNotEqual(result.returncode, 0)
                    self.assertFalse(marker.exists())
                    self.assertEqual(report['status'], 'FAIL')
                    self.assertEqual(report['interrupted'], 'ValueError')
                    self.assertNotIn('cases', report)

    def test_compact_roster_preserves_large_ordered_inventory_and_duplicates(self):
        serial = module().serial

        class Case(unittest.TestCase):
            def __init__(self, number):
                super().__init__('runTest')
                self.number = number

            def id(self):
                return f'{self.number:04d}.' + 'x' * 160

        duplicate = Case(1)
        assigned = unittest.TestSuite([Case(number) for number in range(5162)] + [duplicate])
        suite = unittest.TestSuite([unittest.TestSuite([Case(5163)]), assigned])
        full = list(serial.inventory(suite))
        selected = list(serial.inventory(assigned))
        head = 'a' * 40
        compact = {
            'schemaVersion': serial.WORKER_ROSTER_SCHEMA, 'sourceHead': head, 'indices': [1],
            'fullInventorySha256': serial.inventory_digest(full),
            'selectedInventorySha256': serial.inventory_digest(selected),
        }
        legacy = {
            'schemaVersion': 'alk-ci-worker-roster.v1', 'sourceHead': head, 'indices': [1],
            'fullInventory': full, 'selectedInventory': selected,
        }
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            roster_path = root / 'roster.json'
            detached_head = root / 'HEAD'
            detached_head.write_text(head + '\n', encoding='ascii')

            def path(value):
                return detached_head if value == '.git/HEAD' else Path(value)

            with patch.object(serial, 'Path', side_effect=path):
                roster_path.write_text(json.dumps(legacy), encoding='utf-8')
                self.assertGreater(roster_path.stat().st_size, serial.WORKER_ROSTER_MAX_BYTES)
                with self.assertRaisesRegex(ValueError, 'roster exceeds its bound'):
                    serial.worker_suite(suite, full, roster_path)
                roster_path.write_text(json.dumps(compact), encoding='utf-8')
                self.assertLess(roster_path.stat().st_size, 1024)
                resulting_suite, resulting_inventory, resulting_head = serial.worker_suite(suite, full, roster_path)
                self.assertIs(list(resulting_suite)[0], assigned)
                self.assertEqual(resulting_inventory, selected)
                self.assertEqual(resulting_inventory[1], resulting_inventory[-1])
                self.assertEqual(resulting_head, head)

    def test_import_fixture_unexpected_success_and_fixture_skip_outcomes(self):
        examples = [
            ('import-error', 'raise ImportError("controlled import")', False),
            ('fixture-error', '''
                import unittest
                class Hot(unittest.TestCase):
                    @classmethod
                    def setUpClass(cls): raise RuntimeError('controlled fixture')
                    def test_case(self): pass
            ''', False),
            ('unexpected-success', '''
                import unittest
                class Hot(unittest.TestCase):
                    @unittest.expectedFailure
                    def test_case(self): pass
            ''', False),
            ('fixture-skip', '''
                import unittest
                class Hot(unittest.TestCase):
                    @classmethod
                    def setUpClass(cls): raise unittest.SkipTest('capability')
                    def test_case(self): pass
            ''', True),
        ]
        for name, source, passing in examples:
            with self.subTest(name=name), repository(hot=source) as root:
                result, value = self.run_fixture(root)
                self.assertEqual(result.returncode == 0, passing, result.stderr)
                self.assertEqual(value['status'], 'PASS' if passing else 'FAIL')
                if passing:
                    self.assertEqual(value['skips'], 1)
                    self.assertTrue(value['coverageComplete'])

    def test_clone_objects_are_independent_and_zip_paths_are_bounded(self):
        import_path_before = list(sys.path)
        value = module()
        self.assertEqual(sys.path, import_path_before)
        with repository() as root:
            head = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip()
            clone = root / 'out/clone'
            clone.parent.mkdir()
            value.clone_source(root, clone, head, time.monotonic() + 30)
            original = next(p for p in (root / '.git/objects').glob('*/*') if p.is_file())
            self.assertFalse(original.samefile(clone / original.relative_to(root)))
            with zipfile.ZipFile(clone / 'fixtures/release-2-16-tests.zip', 'w') as stream:
                stream.writestr('../escaped.txt', 'must not write')
            with self.assertRaises(ValueError):
                value.restore_fixture(clone)
            self.assertFalse((clone / 'tasks/escaped.txt').exists())

    def test_timeout_kills_worker_descendants_and_retains_failure_logs(self):
        value = module()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            marker = root / 'survived'
            ready = root / 'descendant-started'
            child = ('import pathlib,time,sys;pathlib.Path(sys.argv[2]).write_text("ready");'
                     'time.sleep(1.5);pathlib.Path(sys.argv[1]).write_text("bad")')
            script = ('import subprocess,sys,time;subprocess.Popen([sys.executable,"-c",'
                      + repr(child) + ',sys.argv[1],sys.argv[2]]);time.sleep(30)')
            real_clock = time.monotonic
            deadline = real_clock() + 20
            # Advance the observed clock only after a real descendant has started.
            # This avoids making slow Windows interpreter startup the assertion.
            def observed_clock():
                return real_clock() + (60 if ready.exists() else 0)

            clock = SimpleNamespace(monotonic=observed_clock, sleep=time.sleep)
            with patch.object(value, 'time', clock), patch('agent_lifecycle.changesets.git_io.time', clock):
                outcomes = value.run_workers(
                    [([sys.executable, '-c', script, str(marker), str(ready)], root, root)], deadline,
                )
            self.assertTrue(ready.exists(), 'a real descendant must start before the simulated deadline')
            self.assertIsNotNone(outcomes[0]['transportError'])
            time.sleep(1.6)
            self.assertFalse(marker.exists())
            self.assertTrue((root / 'stderr.log').exists())

    def test_missing_partial_stale_or_wrong_source_reports_cannot_pass(self):
        value = module()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'report.json'
            for content in [None, '{', json.dumps({'schemaVersion': 'alk-ci-test-timings.v1',
                                                'status': 'RUNNING'})]:
                with self.subTest(content=content):
                    if content is not None:
                        path.write_text(content)
                    with self.assertRaises((ValueError, KeyError, OSError)):
                        value.validate_worker(path, [], dict(exitCode=0, transportError=None), 'a' * 40)
            with path.open('w') as stream, self.assertRaises(ValueError):
                value.write_report(stream, dict(seconds=float('nan')))
        stream = io.StringIO()
        stream.close()
        with self.assertRaises(ValueError):
            value.write_report(stream, dict(status='PASS'))


if __name__ == '__main__':
    unittest.main()
