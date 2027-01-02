"""CI regression checks for missing tests, skips, and wrong-checkout receipts."""

import hashlib
import json
import runpy
import tempfile
import unittest
from pathlib import Path

coverage = runpy.run_path(str(Path(__file__).with_name('skills-coverage.py')))


def report(*statuses, expected='passed'):
    return {'suites': [{'suites': [{'specs': [{'file': 'flows/skills/j5-campaign-executor.spec.ts',
        'title': 'SKILLS-E2E-051: execute forty targets', 'tests': [{'expectedStatus': expected,
        'status': 'expected', 'results': [{'retry': i, 'status': s} for i, s in enumerate(statuses)]}]}]}]}]}


class RequiredCoverage(unittest.TestCase):
    def test_requires_a_single_real_pass(self):
        passed = coverage['passed']
        self.assertEqual(passed(report('passed'), 'campaign-executor'), ['SKILLS-E2E-051'])
        for bad in ({'suites': []}, report(), report('skipped'), report('failed', expected='failed'),
                    report('failed', 'passed'), report('passed', expected='skipped')):
            with self.assertRaises(ValueError):
                passed(bad, 'campaign-executor')

    def test_missing_discovery_only_blocks_skills(self):
        self.assertIn('SKILLS', coverage['pattern']({'suites': []}, 'ordinary'))
        with self.assertRaisesRegex(ValueError, 'Absent'):
            coverage['pattern']({'suites': []}, 'native')

    def test_registered_wheel_identity(self):
        # The hosted default and the Blacksmith override are both this run's own runner.
        for environment, runner in (
            ("github", "ubuntu-24.04"),
            ("blacksmith", "blacksmith-8vcpu-ubuntu-2404"),
        ):
            with self.subTest(environment=environment):
                self.check_registered_wheel_identity(environment, runner)

    def check_registered_wheel_identity(self, environment, runner):
        commit, sdk = 'a' * 40, 'b' * 40
        pair, wheel, application = 'c' * 64, 'd' * 64, 'e' * 64
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for case in ['056', '057', '058', '059', '063', 'j3', 'j4']:
                journey = case in ('j3', 'j4')
                names = ['cold', 'configured'] if case == 'j4' else ['configured'] if journey else ['guest' if case == '063' else 'campaign']
                records = [dict(name=n, status='completed' if journey else 'registered', product_head=commit, sdk_commit=sdk,
                                environment=environment, runner=runner, run_id='42',
                                package_hashes=[wheel, application] if case == '063' else [wheel]) for n in names]
                path = folder / ('skills-journey-' + case) / (case + '.json')
                path.parent.mkdir()
                path.write_text(json.dumps(dict(case=case, sha=commit, passed=True, count=1, environment=environment,
                                                runner=runner, run_id='42',
                                                pair_sha256=pair, records=records)))
            def check():
                return coverage['registered_passes'](folder, commit, sdk, pair, wheel, application, coverage['required_runs'](), '42')
            self.assertEqual(len(check()), 7)
            for case in ('j3', 'j4'):
                path = folder / f'skills-journey-{case}/{case}.json'
                original = path.read_text()
                data = json.loads(original)
                if case == 'j3':
                    data['records'][0].update(name='fixture', status='fixture')
                else:
                    data['records'].pop()
                path.write_text(json.dumps(data))
                with self.assertRaisesRegex(ValueError, 'Invalid or incomplete'):
                    check()
                path.write_text(original)
            path = folder / 'skills-journey-063/063.json'
            data = json.loads(path.read_text())
            for bad in (['f' * 64, application], [wheel, 'f' * 64]):
                data['records'][0]['package_hashes'] = bad
                path.write_text(json.dumps(data))
                with self.assertRaisesRegex(ValueError, 'Wrong wheel'):
                    check()
            data['records'][0]['package_hashes'] = [wheel, application]
            # Only this run's own runner journeys count; a GCP-labelled, an
            # unknown runner or another run's result is not evidence for this commit.
            for field, bad in (
                ("environment", "gcp"),
                ("run_id", "43"),
                ("runner", "blacksmith-16vcpu-ubuntu-2404"),
                ("runner", "ubuntu-latest"),
                ("runner", "ubuntu-22.04"),
                ("runner", "self-hosted"),
            ):
                path.write_text(json.dumps({**data, field: bad}))
                with self.assertRaisesRegex(ValueError, 'Invalid or incomplete'):
                    check()
                record = {**data['records'][0], field: bad}
                path.write_text(json.dumps({**data, 'records': [record]}))
                with self.assertRaisesRegex(ValueError, 'Invalid or incomplete'):
                    check()
            # Environment and runner are accepted only as one of the two exact pairs,
            # never crossed, and every record must carry its file's own pair.
            crossed = (
                ("github", "blacksmith-8vcpu-ubuntu-2404"),
                ("blacksmith", "ubuntu-24.04"),
            )
            if environment == "github":
                other = ("blacksmith", "blacksmith-8vcpu-ubuntu-2404")
            else:
                other = ("github", "ubuntu-24.04")
            for bad_environment, bad_runner in crossed:
                pairs = dict(environment=bad_environment, runner=bad_runner)
                records = [{**r, **pairs} for r in data["records"]]
                for bad in (
                    {**data, **pairs, "records": records},
                    {**data, **pairs},
                    {**data, "records": records},
                ):
                    path.write_text(json.dumps(bad))
                    with self.assertRaisesRegex(ValueError, "Invalid or incomplete"):
                        check()
            # Each identity is valid alone, but a record must match its own file.
            mixed = dict(environment=other[0], runner=other[1])
            records = [{**r, **mixed} for r in data["records"]]
            for bad in ({**data, "records": records}, {**data, **mixed}):
                path.write_text(json.dumps(bad))
                with self.assertRaisesRegex(ValueError, "Invalid or incomplete"):
                    check()
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, 'Actions run'):
                coverage['registered_passes'](folder, commit, sdk, pair, wheel, application, coverage['required_runs'](), None)
            data['pair_sha256'] = 'f' * 64
            path.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, 'Invalid or incomplete'):
                check()

    def test_only_selected_journeys_are_required_and_others_are_rejected(self):
        commit, sdk = 'a' * 40, 'b' * 40
        pair, wheel, application = 'c' * 64, 'd' * 64, 'e' * 64
        expected = coverage['required_runs']()
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            records = [dict(name='guest', status='registered', product_head=commit, sdk_commit=sdk,
                            environment='blacksmith', runner='blacksmith-8vcpu-ubuntu-2404', run_id='42',
                            package_hashes=[wheel, application])]
            path = folder / 'skills-journey-063' / '063.json'
            path.parent.mkdir()
            path.write_text(json.dumps(dict(case='063', sha=commit, passed=True, count=1, environment='blacksmith',
                                            runner='blacksmith-8vcpu-ubuntu-2404', run_id='42',
                                            pair_sha256=pair, records=records)))
            check = coverage['registered_passes']
            self.assertEqual(len(check(folder, commit, sdk, pair, wheel, application, expected, '42', ['063'])), 1)
            # A result for a journey this change did not select is not silently counted.
            with self.assertRaisesRegex(ValueError, 'Unexpected registered result'):
                check(folder, commit, sdk, pair, wheel, application, expected, '42', ['j3'])
            # Nothing selected and nothing produced is a valid, empty selection.
            self.assertEqual(check(Path(tmp) / 'none', commit, sdk, pair, wheel, application, expected, '42', []), set())
            for bad in ('["063","063"]', '["j9"]', '{"j3": true}'):
                with self.assertRaisesRegex(ValueError, 'journey selection'):
                    check(folder, commit, sdk, pair, wheel, application, expected, '42', bad)

    def test_aggregate_rejects_old_schema_or_missing_provenance_before_counting_passes(self):
        commit, sdk, traceai = ('a' * 40, 'b' * 40, 'c' * 40)
        sources = {'product': commit, 'sdk': sdk, 'traceai': traceai}
        with tempfile.TemporaryDirectory() as tmp:
            pair = Path(tmp)
            for document, error in [
                ({'schema': 1}, 'source revisions'),
                ({'schema': 2}, 'contract provenance'),
                ({'schema': 2, 'contract': {'sync_mode': 'full', 'source': {'backend_commit': sdk}}},
                 'contract provenance'),
                ({'schema': 2, 'sources': {**sources, 'traceai': sdk}}, 'source revisions'),
            ]:
                with self.subTest(document=document):
                    raw = json.dumps({'sources': sources, 'branches': {'sdk': 'dev', 'traceai': 'dev'},
                                      **document}).encode()
                    (pair / 'pair.json').write_bytes(raw)
                    with self.assertRaisesRegex(ValueError, error):
                        coverage['reconcile_verified'](pair / 'passes', pair / 'registered', pair, commit, sdk,
                                                       traceai, hashlib.sha256(raw).hexdigest(), 'd' * 64, 'e' * 64)

    def test_missing_lane_and_wrong_checkout_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            commit = 'a' * 40
            for cohort, entries in json.loads(coverage['MANIFEST'].read_text()).items():
                (folder / f'{cohort}.json').write_text(json.dumps(dict(cohort=cohort, passed=entries, commit=commit)))
            coverage['reconcile'](folder, commit)
            with self.assertRaisesRegex(ValueError, 'Wrong checkout'):
                coverage['reconcile'](folder, 'b' * 40)
            # Host and native must each prove 021; a single receipt cannot satisfy both.
            for cohort in ('native', 'host'):
                path = folder / f'{cohort}.json'
                original = path.read_text()
                receipt = json.loads(original)
                receipt['passed'].remove('SKILLS-E2E-021')
                path.write_text(json.dumps(receipt))
                with self.assertRaisesRegex(ValueError, rf"missing: .*'{cohort}', 'SKILLS-E2E-021'"):
                    coverage['reconcile'](folder, commit)
                path.write_text(original)
            (folder / 'native.json').unlink()
            with self.assertRaisesRegex(ValueError, 'missing'):
                coverage['reconcile'](folder, commit)


class FailureSummaryTests(unittest.TestCase):
    def test_summary_names_cases_and_locations_but_never_messages(self):
        secret = 'Bearer sk-live-should-not-appear'
        report = {'suites': [{'specs': [{
            'title': 'SKILLS-E2E-101: F1 inspect', 'file': 'flows/skills/skill-traces.spec.ts',
            'tests': [{'status': 'unexpected', 'results': [{'status': 'failed', 'errors': [{
                'message': f'TimeoutError: waiting for {secret}',
                'location': {'file': '/runner/e2e/flows/skills/skill-traces.spec.ts', 'line': 42}}]}]}]}]}],
            'errors': [{'message': secret, 'location': {'file': '/runner/e2e/lib/x.ts', 'line': 7}}]}
        lines = coverage['failure_summary'](report)
        self.assertEqual(lines[0], 'SKILLS-E2E-101 | unexpected | failed | TimeoutError skill-traces.spec.ts:42')
        self.assertEqual(lines[1], '(suite) | error | x.ts:7')
        self.assertNotIn('sk-live', '\n'.join(lines))

    def test_summary_keeps_only_a_redacted_playwright_first_line(self):
        token = 'A' * 32
        message = ("TimeoutError: locator.click: Timeout 20000ms exceeded.\n"
                   f"Call log:\n  waiting for getByText('Add custom columns')\n  received {token}")
        report = {'suites': [{'specs': [{'title': 'SKILLS-E2E-117: F17', 'file': 'f.ts', 'tests': [{
            'status': 'unexpected', 'results': [{'status': 'failed', 'errors': [{
                'message': message, 'location': {'file': '/r/f.ts', 'line': 9}}]}]}]}]}]}
        line, = coverage['failure_summary'](report)
        self.assertEqual(line, 'SKILLS-E2E-117 | unexpected | failed | '
                               'TimeoutError [TimeoutError: locator.click: Timeout 20000ms exceeded.] f.ts:9')
        self.assertEqual(coverage['safe_detail'](f'Error: locator.fill: token {token}'),
                         'Error: locator.fill: token [redacted]')
        self.assertEqual(coverage['safe_detail']('Error: request to https://x?key=abc failed'), '')

    def test_detail_names_a_driver_assertion_code_but_not_tokens(self):
        detail = coverage['safe_detail']
        self.assertEqual(detail('j5_public_api_503'), 'j5_public_api_503')
        self.assertEqual(detail('AssertionError [ERR_ASSERTION]: candidate_review_subject_mismatch\n+ actual'),
                         'candidate_review_subject_mismatch')
        self.assertEqual(detail('AssertionError: binding_order'), 'binding_order')
        for unsafe in ('0123456789abcdef0123456789abcdef', 'sk' + '_live_' + '0a1b2c3d' * 4, 'sk' + '_live_' + 'Mixed9Case' * 2,
                       'abc_0123456789abcdef0123456789abcdef', 'Expected values to be strictly equal:', 'plainword'):
            self.assertEqual(detail(unsafe), '', unsafe)

    def test_summary_keeps_native_reason_and_labels_the_runner_location(self):
        for case in ('054', '055'):
            failure = {'message': '\x1b[31mAssertionError [ERR_ASSERTION]: load_check_failed:native_exec_exit_1\x1b[0m\n'
                                  '  + actual private bytes\n    at CampaignJourney.install (/private/j5.mjs:1258:7)',
                       'location': {'file': '/private/j5.mjs', 'line': 1258}}
            result = {'status': 'failed', 'errors': [failure]}
            spec = {'title': f'SKILLS-E2E-{case}: campaign', 'tests': [{'status': 'unexpected', 'results': [result]}]}
            line, = coverage['failure_summary']({'suites': [{'specs': [spec]}]})
            self.assertEqual(line, f'SKILLS-E2E-{case} | unexpected | failed | AssertionError '
                                   '[load_check_failed:native_exec_exit_1] assertNativeCapture (runner j5.mjs:1258)')

    def test_colon_codes_are_bounded_and_never_copy_arbitrary_probe_errors(self):
        detail = coverage['safe_detail']
        for code in ('load_check_failed:no_capture', 'load_check_failed:native_probe_modified_instructions',
                     'load_check_failed:native_exec_spawn_eagain', 'other_check:timeout'):
            self.assertEqual(detail(code), code)
            self.assertEqual(detail(f'AssertionError: {code}\nprivate'), code)
            self.assertEqual(detail(f'Error: {code}'), code)
        for unsafe in ('', 'first_code:next_code', 'Bearer secret', 'Command failed: /private', 'sk_live_short',
                       'abc_0123456789abcdef', 'native_sk_token', 'https://example.test', 'a_' + 'x' * 21):
            self.assertEqual(detail(f'AssertionError: load_check_failed:{unsafe}'), '')
        self.assertEqual(detail('\x1b[31m\x1b[0m'), '')

    def test_observations_print_only_allowlisted_status_lines_pass_or_fail(self):
        note = lambda text: {'type': 'skills-observation', 'description': text}
        report = {'suites': [{'specs': [
            {'title': 'OBS-E2E-070: reconcile', 'file': 'f.ts', 'tests': [{'status': 'expected', 'annotations': [],
             'results': [{'status': 'passed', 'annotations': [note('cohort status=200 code=none elapsed_ms=842')]}]}]},
            {'title': 'OBS-E2E-069: correlate', 'file': 'f.ts', 'tests': [{'status': 'unexpected', 'annotations': [
                note('cohort status=503 code=skills_unavailable elapsed_ms=30001'),
                note('cohort status=503 code=Bearer sk-live-x elapsed_ms=1'),
                {'type': 'other', 'description': 'cohort status=200 code=none elapsed_ms=1'},
                note('token AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA')], 'results': [{'status': 'failed'}]}]}]}]}
        self.assertEqual(coverage['observations'](report), [
            'OBS-E2E-070 | cohort status=200 code=none elapsed_ms=842',
            'OBS-E2E-069 | cohort status=503 code=skills_unavailable elapsed_ms=30001'])

    def test_step_timings_are_allowlisted_too(self):
        note = lambda text: {'type': 'skills-observation', 'description': text}
        report = {'suites': [{'specs': [{'title': 'OBS-E2E-069: correlate', 'file': 'f.ts', 'tests': [{
            'status': 'unexpected', 'results': [{'status': 'timedOut', 'annotations': [
                note('step obs-069.emit elapsed_ms=4210'), note('step obs-069.list-agent-a elapsed_ms=61000'),
                note('step Bearer sk-live-x elapsed_ms=1'), note('step obs-069.emit elapsed_ms=abc')]}]}]}]}]}
        self.assertEqual(coverage['observations'](report), [
            'OBS-E2E-069 | step obs-069.emit elapsed_ms=4210',
            'OBS-E2E-069 | step obs-069.list-agent-a elapsed_ms=61000'])

    def test_trace_list_request_lines_are_allowlisted_without_values(self):
        note = lambda text: {'type': 'skills-observation', 'description': text}
        accepted = [
            'list method=GET filters=skill.version_id/equals/0+skill.agent/equals/1 matched=true '
            'outcome=status-200 elapsed_ms=5210',
            'list method=GET filters=none matched=false outcome=status-200 elapsed_ms=812',
            'list method=GET filters=created_at/between/0 matched=false outcome=failed-net__err_aborted elapsed_ms=40',
            'list method=POST filters=unreadable matched=false outcome=pending elapsed_ms=60000',
            'list endpoint=spans method=GET filters=skill.in_scope/equals/0 matched=true '
            'outcome=failed-net__err_aborted elapsed_ms=30012',
        ]
        rejected = [
            # A filter value (an id) instead of a group.
            'list method=GET filters=skill.version_id/equals/0b6f2c1e4a5d4c3b9e8f matched=true '
            'outcome=status-200 elapsed_ms=1',
            # A long hex run anywhere in the line.
            'list method=GET filters=other/other/0 matched=true outcome=failed-0123456789abcdef0123 elapsed_ms=1',
            # A UUID column id that starts with a letter (no 16-character hex run).
            'list method=POST filters=a1b2c3d4-e5f6-4a7b-8c9d-0e1f2a3b4c5d/equals/0 matched=false '
            'outcome=status-200 elapsed_ms=1',
            'list method=GET filters=skill.version_id/equals/0 matched=maybe outcome=status-200 elapsed_ms=1',
            'list method=GET filters=skill.version_id/equals/0 matched=true outcome=Bearer sk-live-x elapsed_ms=1',
            # Only spans is a known endpoint, and it comes before the method.
            'list endpoint=traces method=GET filters=none matched=false outcome=status-200 elapsed_ms=1',
            'list method=GET endpoint=spans filters=none matched=false outcome=status-200 elapsed_ms=1',
        ]
        report = {'suites': [{'specs': [{'title': 'OBS-E2E-070: reconcile', 'file': 'f.ts', 'tests': [{
            'status': 'unexpected', 'results': [{'status': 'failed', 'annotations': [
                note(text) for text in accepted + rejected]}]}]}]}]}
        self.assertEqual(coverage['observations'](report), [f'OBS-E2E-070 | {text}' for text in accepted])

if __name__ == '__main__':
    unittest.main()
