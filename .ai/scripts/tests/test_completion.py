"""Completion consolidates blockers and never fabricates evidence or approval."""
import json
import shutil
import shlex
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import lifecycle
import completion
from test_lifecycle import LifecycleCase


class CompletionTests(LifecycleCase):
    def test_diagnostic_failures_are_reported_together(self):
        self.prepare_adopter()
        real_okf = completion.okf
        for failure in ('error', 'timeout', 'malformed'):
            with self.subTest(failure=failure):
                def failing_okf(root, *args):
                    if args[0] == 'affected':
                        if failure == 'timeout':
                            raise subprocess.TimeoutExpired(args, 60)
                        return subprocess.CompletedProcess(args, 1 if failure == 'error' else 0,
                                                           'invalid json', 'inventory unavailable')
                    if args[0] == 'records':
                        return subprocess.CompletedProcess(args, 1, '', 'records unavailable')
                    return real_okf(root, *args)
                with mock.patch.object(completion, 'okf', side_effect=failing_okf):
                    data = completion.report(self.repo, lifecycle.load(self.repo), [])
                self.assertFalse(data['ready_for_verify'])
                for name in ('affected', 'records'):
                    self.assertTrue(any(name in b for b in data['blockers']), data)
                    self.assertIn({'name': name, 'ok': False}, data['checks'])

    def test_sync_check_errors_are_completion_blockers(self):
        self.prepare_adopter()
        real_okf = completion.okf
        for output in ('', '{"violations": []}'):
            with self.subTest(output=output):
                def failing_okf(root, *args):
                    if args[0] == 'sync-check':
                        return subprocess.CompletedProcess(args, 1, output, 'inventory unavailable')
                    return real_okf(root, *args)
                with mock.patch.object(completion, 'okf', side_effect=failing_okf):
                    data = completion.report(self.repo, lifecycle.load(self.repo), [])
                self.assertFalse(data['ready_for_verify'])
                self.assertTrue(any('inventory unavailable' in b for b in data['blockers']), data)

    def finish(self, *args):
        code, out, err = self.run_cli('finish', '--json', *args)
        self.assertTrue(out.startswith('{'), out + err)
        return code, json.loads(out)

    def test_all_missing_gates_are_reported_together(self):
        self.ok('tier', 'L2', '--reason', 'missing gates')
        code, data = self.finish()
        self.assertEqual(code, 1)
        for text in ('intent', 'plan', 'review', 'retrospective'):
            self.assertTrue(any(text in b for b in data['blockers']), data)
        self.assertFalse(data['verified'])

    def prepare_adopter(self):
        scripts = Path(__file__).resolve().parents[1]
        shutil.copytree(scripts, self.repo / '.ai/scripts', ignore=shutil.ignore_patterns('tests', '__pycache__'))
        def okf(*argv):
            result = subprocess.run([sys.executable, str(self.repo / '.ai/scripts/okf.py'), *argv],
                                    cwd=self.repo, capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        okf('init')
        okf('new', 'capabilities/greeting.md', '--type', 'Capability', '--title', 'Greeting',
            '--description', 'Greeting behavior', '--source', 'app.py')
        self.git('add', '-A')
        self.git('commit', '-qm', 'adopter baseline')
        self.ok('tier', 'L1', '--reason', 'greeting change')
        self.ok('stage', 'intent', '--note', 'change greeting; check actual output; local fixture')
        self.ok('stage', 'plan', '--note', 'change and verify')
        (self.repo / 'app.py').write_text("print('hello')\n")
        doc = self.repo / 'knowledge/capabilities/greeting.md'
        doc.write_text(doc.read_text() + '\nThe greeting prints hello.\n')
        self.ok('run', 'greeting', '--inputs', 'app.py', '--', sys.executable, '-c',
                'import subprocess,sys; assert subprocess.check_output([sys.executable,"app.py"],text=True).strip()=="hello"')
        self.ok('retrospect', '--no-new-lessons', 'fixture')
        return doc, okf

    def test_adopter_metadata_is_refreshed_only_with_explicit_scoped_evidence(self):
        self.prepare_adopter()
        code, data = self.finish()
        self.assertEqual(code, 1)
        self.assertTrue(any('knowledge' in b for b in data['blockers']))
        code, data = self.finish('--apply', '--bind', 'knowledge/capabilities/greeting.md=greeting')
        self.assertEqual(code, 0, data)
        self.assertTrue(data['verified'])
        self.assertEqual(len(lifecycle.load(self.repo)['ledger']), 1)
        self.assertTrue(data['actions'])

    def test_runtime_claim_cannot_be_renewed_by_reassigning_a_label(self):
        doc, okf = self.prepare_adopter()
        okf('set', 'capabilities/greeting.md', 'evidence=validated-runtime',
            'verified={by: "process:python3 .ai/scripts/lifecycle.py reuse greeting", at: "2026-10-27T00:00:00Z"}')
        (self.repo / 'app.py').write_text("print('broken greeting')\n")
        self.ok('run', 'greeting', '--inputs', 'app.py', '--', sys.executable, '-c', 'assert 1 == 1')
        before = doc.read_bytes()
        code, out, err = self.run_cli('finish', '--json', '--apply', '--bind',
                                     'knowledge/capabilities/greeting.md=greeting')
        self.assertEqual(code, 1, out + err)
        self.assertIn('original', out + err)
        self.assertEqual(doc.read_bytes(), before)

    def test_exact_runtime_command_binding_remains_reusable(self):
        doc, okf = self.prepare_adopter()
        command = lifecycle.load(self.repo)['ledger'][-1]['argv']
        okf('stamp', 'verified', 'capabilities/greeting.md', '--run', *command)
        okf('stamp', 'verified', 'capabilities/greeting.md', '--by', 'human:fixture')
        okf('set', 'capabilities/greeting.md', 'evidence=validated-runtime')
        code, data = self.finish('--apply', '--bind', 'knowledge/capabilities/greeting.md=greeting')
        self.assertEqual(code, 0, data)
        result = subprocess.run([sys.executable, str(self.repo / '.ai/scripts/okf.py'),
                                 'show', 'capabilities/greeting.md', '--meta', '--json'],
                                cwd=self.repo, capture_output=True, text=True, check=True)
        history = json.loads(result.stdout)['meta']['verified']
        self.assertEqual(len(history), 3)
        self.assertEqual(history[1]['by'], 'human:fixture')
        tokens = shlex.split(history[-1]['by'].removeprefix('process:'))
        self.assertEqual(shlex.split(tokens[tokens.index('reuse') + 1]), command)

    def test_direct_runtime_command_can_have_a_reuse_argument(self):
        _, okf = self.prepare_adopter()
        command = [*lifecycle.load(self.repo)['ledger'][-1]['argv'], 'reuse', 'receipt']
        self.ok('run', 'greeting', '--inputs', 'app.py', '--', *command)
        okf('stamp', 'verified', 'capabilities/greeting.md', '--run', *command)
        okf('set', 'capabilities/greeting.md', 'evidence=validated-runtime')
        code, data = self.finish('--apply', '--bind', 'knowledge/capabilities/greeting.md=greeting')
        self.assertEqual(code, 0, data)

    def test_completion_accepts_a_changed_in_bundle_source(self):
        _, okf = self.prepare_adopter()
        self.git('restore', 'app.py')
        source = 'knowledge/references/greeting text.txt'
        target = self.repo / source
        target.parent.mkdir()
        target.write_text('hello\n')
        okf('set', 'capabilities/greeting.md', 'sources={resource: /references/greeting%20text.txt}')
        self.ok('run', 'asset', '--inputs', source, '--', sys.executable, '-c',
                'import pathlib,sys; assert pathlib.Path(sys.argv[1]).read_text().strip() == "hello"', source)
        code, data = self.finish('--apply', '--bind', 'knowledge/capabilities/greeting.md=asset')
        self.assertEqual(code, 0, data)

    def test_framework_completion_refuses_without_creating_artifacts(self):
        (self.repo / '.agentic.json').write_text('{"repository_kind":"framework"}')
        before = lifecycle.load(self.repo)
        for options in ((), ('--apply',)):
            with self.subTest(options=options):
                code, out, err = self.run_cli('finish', '--json', *options)
                self.assertEqual(code, 1, out + err)
                self.assertIn('framework source', err)
                self.assertEqual(lifecycle.load(self.repo), before)
        self.assertFalse(lifecycle.state_path(self.repo, write=False).exists())
        self.assertFalse((self.repo / 'knowledge').exists())

    def test_apply_cannot_invent_review_or_green_evidence(self):
        self.ok('tier', 'L2', '--reason', 'not approved')
        code, data = self.finish('--apply')
        self.assertEqual(code, 1)
        self.assertNotIn('review', lifecycle.load(self.repo)['stages'])
        self.assertNotIn('verify', lifecycle.load(self.repo)['stages'])
        self.assertFalse(data['verified'])


if __name__ == '__main__':
    unittest.main()
