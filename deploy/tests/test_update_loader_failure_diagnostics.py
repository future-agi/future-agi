"""A failed target loader names its step, exception class and closed reason.

The loader runs in a networkless container and its output is untrusted text, so
only closed values may leave it: an exit code, an OOM flag, a stderr class, a
step from a fixed list, an exception class name and a reason code from a fixed
list. These tests pin that boundary at every hop to the uploaded file.
"""
import ast
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest import mock

from deploy.update.processes import ProcessError, ReasonCode, stderr_class
from scripts import rehearse_update_compatibility as rehearsal
from scripts import update_rehearsal_shipping as shipping

PRIVATE = b'PRIVATE_TOKEN=abc123 /secret/path/to/file.py'
MARKER = b'LOADER_FAILED scope_operations AssertionError opaque_operation_table_scope_unavailable'


def run_program(source, stdin='{}'):
    """The program text exactly as the container runs it: python -I -B -c."""
    return subprocess.run([sys.executable, '-I', '-B', '-c', source], input=stdin.encode(),
                          capture_output=True, timeout=60)


class MarkerParserTests(unittest.TestCase):
    def fields(self, stderr, exit_code=1, oom=False):
        return shipping.loader_failure_from(stderr, exit_code=exit_code, oom_killed=oom)

    def test_the_marker_names_step_exception_and_reason_and_nothing_else(self):
        stderr = b'noise ' + PRIVATE + b'\nTraceback (most recent call last):\n' + MARKER + b'\n'
        result = self.fields(stderr)
        self.assertEqual(result, dict(exit_code=1, oom_killed=False, step='scope_operations',
                                      exception='AssertionError',
                                      reason_code='opaque_operation_table_scope_unavailable'))
        self.assertNotIn('PRIVATE', json.dumps(result))
        self.assertNotIn('/secret', json.dumps(result))

    def test_a_missing_count_is_carried_for_the_subset_step_only(self):
        result = self.fields(b'LOADER_FAILED applied_subset AssertionError missing=2\n')
        self.assertEqual(result['step'], 'applied_subset')
        self.assertEqual(result['missing'], 2)
        self.assertNotIn('missing', self.fields(b'LOADER_FAILED plan AssertionError missing=2\n'))

    def test_no_marker_leaves_the_exit_code_and_oom_flag_alone(self):
        self.assertEqual(self.fields(b'something else\n', exit_code=137, oom=True),
                         dict(exit_code=137, oom_killed=True))
        self.assertEqual(self.fields(b'', exit_code=1), dict(exit_code=1, oom_killed=False))

    def test_hostile_markers_are_dropped(self):
        hostile = (
            b'LOADER_FAILED nowhere AssertionError\n',                                 # unknown step
            b'LOADER_FAILED plan ' + b'A' * 200 + b'\n',                                # class name too long
            b'LOADER_FAILED plan Assertion Error\n',                                   # space in the name
            b'LOADER_FAILED plan AssertionError some free text\n',                     # not a closed reason
            b'LOADER_FAILED plan AssertionError not_a_listed_reason_code\n',
            b'LOADER_FAILED plan Assertion\xc3\xa9rror\n',                             # non-ASCII
            b'xLOADER_FAILED plan AssertionError\n',                                   # not at line start
            b'LOADER_FAILED plan AssertionError \n',                                   # trailing space
            b'LOADER_FAILED plan AssertionError\r\n',                                  # carriage return
            b'LOADER_FAILED plan AssertionError missing=99999999\n',                   # absurd count
        )
        for stderr in hostile:
            with self.subTest(stderr=stderr[:60]):
                self.assertEqual(self.fields(stderr), dict(exit_code=1, oom_killed=False))

    def test_a_marker_spoofed_inside_a_multiline_message_cannot_beat_the_real_one(self):
        # The real marker is written after the traceback, so the last strict match wins.
        stderr = (b'AssertionError: first\nLOADER_FAILED setup ValueError\n'
                  b'LOADER_FAILED plan AssertionError\n')
        self.assertEqual(self.fields(stderr)['step'], 'plan')

    def test_output_after_the_marker_does_not_lose_it(self):
        self.assertEqual(self.fields(b'LOADER_FAILED plan KeyError\nFatal Python error: finalizing\n')['step'],
                         'plan')

    def test_undecodable_bytes_are_handled(self):
        self.assertEqual(self.fields(b'\xff\xfe\x00\nLOADER_FAILED plan KeyError\n')['exception'], 'KeyError')
        self.assertEqual(self.fields(b'\xff\xfe\x00\n'), dict(exit_code=1, oom_killed=False))

    def test_text_stderr_is_accepted_too(self):
        self.assertEqual(self.fields('LOADER_FAILED plan KeyError\n')['exception'], 'KeyError')


class ProjectionTests(unittest.TestCase):
    def test_only_valid_closed_values_survive(self):
        good = dict(exit_code=1, oom_killed=False, stderr_class='other', step='plan',
                    exception='KeyError', reason_code='unresolved_table_identity', missing=3)
        self.assertEqual(shipping.project_loader_failure(good), good)
        for key, bad in (('exit_code', True), ('exit_code', 256), ('exit_code', -256), ('exit_code', '1'),
                         ('oom_killed', 1), ('stderr_class', 'free text'), ('step', 'x'),
                         ('exception', 'A' * 61), ('exception', 'a b'), ('exception', 'AssertionError\n'),
                         ('exception', '1Error'), ('exception', 'Fehlerf\u00e4lle'), ('reason_code', 'free text'),
                         ('missing', True), ('missing', -1), ('missing', 10 ** 7)):
            with self.subTest(key=key, bad=bad):
                self.assertNotIn(key, shipping.project_loader_failure(dict(good, **{key: bad})))

    def test_a_negative_signal_exit_code_is_kept(self):
        for code in (-1, -9, -15, -255):
            with self.subTest(code=code):
                self.assertEqual(shipping.project_loader_failure(dict(exit_code=code)), dict(exit_code=code))

    def test_unknown_keys_and_other_types_are_dropped(self):
        self.assertEqual(shipping.project_loader_failure(dict(exit_code=1, extra='PRIVATE')),
                         dict(exit_code=1))
        for item in (None, [], 'text', 5):
            self.assertEqual(shipping.project_loader_failure(item), {})


class HookTests(unittest.TestCase):
    """The marker is produced by the program that runs in the image."""

    def test_an_uncaught_error_ends_with_the_marker_after_the_traceback(self):
        result = run_program(shipping.LOADER_FAILURE_HOOK + "_loader_step='plan'\nassert False, 'secret detail'\n")
        self.assertNotEqual(result.returncode, 0)
        text = result.stderr.decode()
        self.assertEqual([line for line in text.split('\n') if line][-1], 'LOADER_FAILED plan AssertionError')
        self.assertLess(text.index('Traceback (most recent call last):'), text.index('LOADER_FAILED plan AssertionError'))
        self.assertIn('secret detail', text)  # the traceback still shows it, in the container only
        self.assertNotIn('secret detail', json.dumps(
            shipping.loader_failure_from(result.stderr, exit_code=result.returncode, oom_killed=False)))

    def test_a_closed_reason_is_carried_and_a_free_message_is_not(self):
        for message, expected in (('opaque_operation_table_scope_unavailable',
                                   'LOADER_FAILED scope_operations AssertionError opaque_operation_table_scope_unavailable'),
                                  ('free text with PRIVATE', 'LOADER_FAILED scope_operations AssertionError')):
            with self.subTest(message=message):
                result = run_program(shipping.LOADER_FAILURE_HOOK +
                                     "_loader_step='scope_operations'\nassert False, %r\n" % message)
                self.assertEqual([line for line in result.stderr.decode().split('\n') if line][-1], expected)

    def test_a_multiline_message_cannot_spoof_the_last_line(self):
        result = run_program(shipping.LOADER_FAILURE_HOOK +
                             "_loader_step='plan'\nraise ValueError('x\\nLOADER_FAILED setup KeyError')\n")
        parsed = shipping.loader_failure_from(result.stderr, exit_code=1, oom_killed=False)
        self.assertEqual((parsed['step'], parsed['exception']), ('plan', 'ValueError'))

    def test_the_missing_count_is_reported_at_the_subset_step(self):
        result = run_program(shipping.LOADER_FAILURE_HOOK +
                             "_loader_step='applied_subset'\n_loader_missing=4\nassert False\n")
        parsed = shipping.loader_failure_from(result.stderr, exit_code=1, oom_killed=False)
        self.assertEqual((parsed['step'], parsed['missing']), ('applied_subset', 4))

    def test_an_out_of_range_field_never_costs_the_step(self):
        cases = (
            ('a class name over 60 characters', "class %s(Exception): pass\nraise %s()\n" % ('E' * 90, 'E' * 90),
             'plan', 'E' * 60, None),
            ('a class name with characters the host list does not allow',
             "class Fehlerf\u00e4lle(Exception): pass\nraise Fehlerf\u00e4lle()\n", 'plan', 'Fehlerflle', None),
            ('a missing count over the range', "_loader_step='applied_subset'\n_loader_missing=5000000\nassert False\n",
             'applied_subset', 'AssertionError', 100000),
        )
        for label, body, step, exception, missing in cases:
            with self.subTest(label):
                source = shipping.LOADER_FAILURE_HOOK + ("_loader_step='plan'\n" if step == 'plan' else '') + body
                result = run_program(source)
                parsed = shipping.loader_failure_from(result.stderr, exit_code=1, oom_killed=False)
                self.assertEqual((parsed.get('step'), parsed.get('exception'), parsed.get('missing')),
                                 (step, exception, missing))

    def test_sys_exit_with_a_failure_code_ends_with_the_marker(self):
        # django.setup() reaches settings, which calls sys.exit(1) for a missing secret key.
        for call in ('sys.exit(1)', "sys.exit('refused')", 'sys.exit(3)', 'sys.exit(0.0)', 'sys.exit(True)'):
            with self.subTest(call=call):
                result = run_program(shipping.LOADER_FAILURE_HOOK + 'import sys as _s\n' + call.replace('sys.', '_s.') + '\n')
                self.assertNotEqual(result.returncode, 0)
                parsed = shipping.loader_failure_from(result.stderr, exit_code=result.returncode, oom_killed=False)
                self.assertEqual((parsed['step'], parsed['exception']), ('setup', 'SystemExit'))
                self.assertEqual(parsed['exit_code'], result.returncode)

    def test_a_sys_exit_message_shaped_like_the_marker_cannot_replace_it(self):
        # Python prints a non-int exit code after the exit: the hook prints it first, so the real marker is last.
        message = 'LOADER_FAILED build_graph FakeError'
        result = run_program(shipping.LOADER_FAILURE_HOOK + 'import sys as _s\n_s.exit(%r)\n' % message)
        self.assertEqual(result.returncode, 1)
        self.assertIn(message.encode(), result.stderr)
        parsed = shipping.loader_failure_from(result.stderr, exit_code=1, oom_killed=False)
        self.assertEqual((parsed['step'], parsed['exception']), ('setup', 'SystemExit'))
        self.assertTrue(result.stderr.rstrip().endswith(b'LOADER_FAILED setup SystemExit'))

    def test_sys_exit_without_a_failure_writes_nothing_extra(self):
        for call in ('_s.exit()', '_s.exit(0)', '_s.exit(None)', '_s.exit(False)'):
            with self.subTest(call=call):
                result = run_program(shipping.LOADER_FAILURE_HOOK + 'import sys as _s\n' + call + '\n')
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b'', b''))

    def test_a_negative_missing_count_is_clamped_not_dropped(self):
        result = run_program(shipping.LOADER_FAILURE_HOOK +
                             "_loader_step='applied_subset'\n_loader_missing=-1\nassert False\n")
        parsed = shipping.loader_failure_from(result.stderr, exit_code=1, oom_killed=False)
        self.assertEqual((parsed.get('step'), parsed.get('missing')), ('applied_subset', 0))

    def test_a_successful_program_writes_nothing_extra(self):
        result = run_program(shipping.LOADER_FAILURE_HOOK + "print('ok')\n")
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, b'ok\n', b''))

    def test_the_hook_adds_no_name_the_programs_use(self):
        tree = ast.parse(shipping.LOADER_FAILURE_HOOK)
        names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Store)}
        names |= {node.name for node in tree.body if isinstance(node, ast.FunctionDef)}
        for name in ('a', 'loader', 'plan', 'state', 'kind', 'tables', 'inventory', 'executor', 'schemas'):
            self.assertNotIn(name, names)

    def test_the_real_loader_program_stops_at_setup_when_django_is_missing(self):
        # Under -I, with no Django importable, the first failure is in the prefix.
        result = run_program(shipping.TARGET_LOADER_PLAN, stdin='{"applied": []}')
        self.assertNotEqual(result.returncode, 0)
        parsed = shipping.loader_failure_from(result.stderr, exit_code=result.returncode, oom_killed=False)
        self.assertEqual(parsed['step'], 'setup')
        self.assertIn(parsed['exception'], ('ModuleNotFoundError', 'ImportError'))
        parsed = shipping.loader_failure_from(
            run_program(rehearsal.target_table_scope_probe(), stdin='{}').stderr, exit_code=1, oom_killed=False)
        self.assertEqual(parsed['step'], 'setup')


class ProgramTextTests(unittest.TestCase):
    def test_every_step_label_is_set_by_a_program(self):
        source = shipping.TARGET_LOADER_PLAN + rehearsal.PENDING_TABLE_SCOPE
        used = set(re.findall(r"^_loader_step *= *'([a-z_]+)'", source, re.M))
        self.assertEqual(used | {'setup'}, set(shipping.LOADER_STEPS))

    def test_the_closed_reasons_are_exactly_the_codes_the_scope_asserts_carry(self):
        tree = ast.parse(rehearsal.PENDING_TABLE_SCOPE)
        found = {node.msg.value for node in ast.walk(tree) if isinstance(node, ast.Assert)
                 and isinstance(node.msg, ast.Constant) and isinstance(node.msg.value, str)}
        self.assertEqual(found, set(shipping.LOADER_REASONS))

    def test_the_prefix_and_the_django_prefix_are_untouched_and_the_hook_comes_first(self):
        self.assertTrue(shipping.TARGET_LOADER_PLAN.startswith(shipping.LOADER_FAILURE_HOOK))
        self.assertIn(shipping.OFFLINE_DJANGO_PREFIX, shipping.TARGET_LOADER_PLAN)
        self.assertNotIn('excepthook', shipping.DJANGO_PREFIX + shipping.OFFLINE_DJANGO_PREFIX)

    def test_the_steps_are_plain_top_level_assignments_and_nothing_is_wrapped(self):
        for source in (shipping.TARGET_LOADER_PLAN, rehearsal.PENDING_TABLE_SCOPE):
            tree = ast.parse(source)
            for node in ast.walk(tree):
                if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == '_loader_step'
                                                       for t in node.targets):
                    self.assertIn(node, tree.body)

    def test_the_step_comes_before_the_work_it_labels(self):
        source = shipping.TARGET_LOADER_PLAN
        self.assertLess(source.index("_loader_step = 'build_graph'"), source.index('MigrationLoader(None'))
        self.assertLess(source.index("_loader_step = 'applied_subset'"), source.index("assert set(loader.applied_migrations)"))
        self.assertLess(source.index("_loader_step = 'plan'"), source.index('executor.migration_plan('))

    def test_the_scope_probe_steps_come_before_the_work_they_label(self):
        source = rehearsal.PENDING_TABLE_SCOPE
        self.assertLess(source.index("_loader_step = 'scope_input'"), source.index('from django.db import'))
        self.assertLess(source.index("_loader_step = 'scope_input'"), source.index("a['database_schemas']"))
        self.assertLess(source.index("_loader_step = 'scope_operations'"), source.index('loader.project_state('))
        self.assertLess(source.index("_loader_step = 'scope_output'"), source.index('print(json.dumps('))


class FailurePathTests(unittest.TestCase):
    def driver(self, directory, stderr, returncode=1, oom=False, program=None, running=False, raises=None,
               container_exit=None, inspect_fails=False):
        from scripts import update_rehearsal_milestone as milestone
        driver = milestone.TargetMilestone(Path(directory), context='colima-fagi-update', boot_timeout=4200)
        driver.root.mkdir()
        driver.source_migrations = {'applied': [['a', '0001']]}
        driver.target_inspection = {'Id': 'sha256:' + 'b' * 64, 'Config': {'Volumes': {}}}
        driver.installation = SimpleNamespace(docker=['docker'], subprocess_env=lambda: {},
            config=lambda **kw: {'services': {'app': {'environment': {'ENV_TYPE': 'local'}}}})
        if program is not None:
            driver.loader_program = lambda: program
        state = {}

        def runner(argv, **kwargs):
            if 'create' in argv:
                name = argv[argv.index('--name') + 1]
                token = argv[argv.index('--label') + 1].split('=', 1)[1]
                state['row'] = dict(Id='c' * 64, Name='/' + name, Image=driver.target_inspection['Id'],
                    Config={'Labels': {'futureagi.rehearsal.measurement': token}},
                    HostConfig={'ReadonlyRootfs': True, 'NetworkMode': 'none', 'RestartPolicy': {'Name': 'no'}},
                    Mounts=[{'Type': 'tmpfs'}], State={'Running': False, 'Status': 'created'})
                return SimpleNamespace(returncode=0, stdout='c' * 64 + '\n', stderr='')
            state['row']['State'].update(ExitCode=returncode if container_exit is None else container_exit,
                                         OOMKilled=oom, Running=running)
            state['started'] = True
            if raises is not None:
                raise raises
            return SimpleNamespace(returncode=returncode, stdout=b'', stderr=stderr)

        def docker_run(*args, **kwargs):
            if args[0] == 'ps':
                value = 'c' * 64 if 'row' in state else ''
            elif args[0] == 'inspect':
                value = json.dumps([state['row']])
            else:
                del state['row']
                value = ''
            return SimpleNamespace(stdout=value)
        driver.runner = runner
        def inspect(*args):
            if inspect_fails and state.get('started'):
                raise RuntimeError('daemon unreachable PRIVATE')
            return [state['row']]
        driver._json = inspect
        return driver, SimpleNamespace(docker_run=docker_run)

    def failure(self, stderr, expected=rehearsal.RehearsalError, **kwargs):
        with tempfile.TemporaryDirectory() as directory:
            driver, cleanup = self.driver(directory, stderr, **kwargs)
            driver._diagnostic_data = dict(product_operations=[])
            with mock.patch('deploy.update.docker_host.bounded_installation', return_value=cleanup):
                with self.assertRaises(expected) as raised:
                    driver.image_plan()
            self.recorded = driver._diagnostic_data['product_operations']
            return raised.exception

    def test_image_plan_attaches_the_closed_fields_and_keeps_the_fixed_message(self):
        exc = self.failure(b'noise ' + PRIVATE + b'\n' + MARKER + b'\n')
        self.assertEqual(str(exc), 'target loader failed')
        self.assertEqual(exc.fixed_assertion_detail, 'target loader failed')
        self.assertEqual(exc.loader_failure, dict(exit_code=1, oom_killed=False, step='scope_operations',
            exception='AssertionError', reason_code='opaque_operation_table_scope_unavailable',
            stderr_class=stderr_class(b'noise ' + PRIVATE + b'\n' + MARKER + b'\n')))
        self.assertNotIn('PRIVATE', json.dumps(exc.loader_failure))

    def test_an_oom_kill_without_a_marker_still_reports_the_exit_code_and_flag(self):
        exc = self.failure(b'', returncode=137, oom=True)
        self.assertEqual((exc.loader_failure['exit_code'], exc.loader_failure['oom_killed']), (137, True))
        self.assertNotIn('step', exc.loader_failure)

    def test_a_docker_start_error_keeps_the_exit_code_the_cli_gave(self):
        # The container never ran: docker start failed (125) and left State.ExitCode at 0.
        exc = self.failure(b'', returncode=125, container_exit=0)
        self.assertEqual(exc.loader_failure['exit_code'], 125)
        self.assertEqual([(entry['operation'], entry['exit_code']) for entry in self.recorded],
                         [('offline_target_loader', 125)])

    def test_a_signal_exit_is_kept_as_a_negative_code(self):
        exc = self.failure(b'', returncode=-9, container_exit=0)
        self.assertEqual(exc.loader_failure['exit_code'], -9)

    def test_a_still_running_container_is_recorded_as_a_loader_failure(self):
        # returncode 0 and ExitCode 0, but the container is still running: refused and recorded.
        exc = self.failure(b'', returncode=0, container_exit=0, running=True)
        self.assertEqual(str(exc), 'target loader failed')
        self.assertEqual([entry['operation'] for entry in self.recorded], ['offline_target_loader'])
        self.assertEqual(exc.loader_failure['exit_code'], 0)

    def test_a_container_exit_code_wins_over_the_cli_when_it_is_not_zero(self):
        exc = self.failure(b'', returncode=1, container_exit=137)
        self.assertEqual(exc.loader_failure['exit_code'], 137)

    def test_an_early_exit_that_cuts_off_the_input_still_names_the_closed_fields(self):
        # ProcessSupervisor raises when the child closes stdin early; its stderr text is gone, the class is not.
        error = ProcessError(ReasonCode.PROCESS_FAILED, uncertain=True, returncode=1, stderr_class='permission_denied')
        exc = self.failure(b'', expected=ProcessError, raises=error, returncode=1)
        self.assertIs(exc, error)
        self.assertEqual(exc.reason_code, ReasonCode.PROCESS_FAILED)
        self.assertEqual(exc.loader_failure, dict(exit_code=1, oom_killed=False, stderr_class='permission_denied'))
        result = rehearsal.failure_diagnostics(exc)
        self.assertEqual(result['loader_failure'], exc.loader_failure)
        self.assertEqual(result['refusal_code'], 'process_failed')

    def test_a_failing_inspect_after_an_early_exit_does_not_replace_the_original_error(self):
        error = ProcessError(ReasonCode.PROCESS_FAILED, uncertain=True, returncode=1, stderr_class='permission_denied')
        exc = self.failure(b'', expected=ProcessError, raises=error, returncode=1, inspect_fails=True)
        self.assertIs(exc, error)
        self.assertEqual(exc.reason_code, ReasonCode.PROCESS_FAILED)
        # The container could not be inspected, so the OOM flag was never observed: it is left out, not False.
        self.assertEqual(exc.loader_failure, dict(exit_code=1, stderr_class='permission_denied'))

    def test_an_unobserved_stderr_class_is_left_out_not_invented(self):
        # No class (output over the limit, or the process never started): not 'none', which means "no stderr".
        error = ProcessError(ReasonCode.PROCESS_FAILED, uncertain=True, returncode=1)
        self.assertIsNone(error.stderr_class)
        exc = self.failure(b'', expected=ProcessError, raises=error, returncode=1)
        self.assertEqual(exc.loader_failure, dict(exit_code=1, oom_killed=False))
        exc = self.failure(b'', expected=ProcessError, raises=error, returncode=1, inspect_fails=True)
        self.assertEqual(exc.loader_failure, dict(exit_code=1))

    def test_a_timeout_is_not_turned_into_a_loader_failure(self):
        error = ProcessError(ReasonCode.OPERATION_TIMEOUT, uncertain=True)
        exc = self.failure(b'', expected=ProcessError, raises=error)
        self.assertIsNone(getattr(exc, 'loader_failure', None))

    def test_the_failure_diagnostics_carry_the_projection_and_never_the_text(self):
        exc = self.failure(b'noise ' + PRIVATE + b'\n' + MARKER + b'\n')
        result = rehearsal.failure_diagnostics(exc)
        self.assertEqual(result['loader_failure']['step'], 'scope_operations')
        self.assertEqual(result['assertion_detail'], 'target loader failed')
        self.assertNotIn('PRIVATE', json.dumps(result))
        self.assertNotIn('/secret', json.dumps(result))

    def test_a_loader_failure_attached_by_hand_is_projected_again(self):
        exc = rehearsal.RehearsalError('target loader failed')
        exc.loader_failure = dict(exit_code=1, step='/secret/path', exception='KeyError', extra='PRIVATE')
        result = rehearsal.failure_diagnostics(exc)
        self.assertEqual(result['loader_failure'], dict(exit_code=1, exception='KeyError'))

    def test_the_milestone_outcome_keeps_valid_fields_and_drops_the_rest(self):
        for loader_failure, expected in (
                (dict(exit_code=1, oom_killed=False, step='plan', exception='KeyError'),
                 dict(exit_code=1, oom_killed=False, step='plan', exception='KeyError')),
                (dict(exit_code=True, step='plan', note='PRIVATE'), dict(step='plan'))):
            with self.subTest(loader_failure=loader_failure), tempfile.TemporaryDirectory() as directory:
                record = dict(status='failed', executed_stages=['a'], cleanup_verified=True,
                              failure=dict(stage='probe_pending_scope', reason='suite_failed',
                                           loader_failure=loader_failure))
                (Path(directory) / 'milestone.json').write_bytes(json.dumps(record).encode())
                outcome = rehearsal._milestone_outcome(Path(directory))
                self.assertEqual(outcome['failure']['loader_failure'], expected)

    def uploaded(self, out):
        output = Path(out).parent / 'qualification'
        output.mkdir(exist_ok=True)
        rehearsal.retain_diagnostics(output, failure=dict(eligible=False,
                                                          milestone_outcome=rehearsal._milestone_outcome(Path(out))))
        return json.loads((output / 'diagnostics.json').read_bytes())

    def test_a_failed_loader_reaches_the_uploaded_file_through_run_qualification(self):
        from scripts import update_rehearsal_qualification as q
        from scripts import update_rehearsal_resources as resources
        error = self.failure(b'noise ' + PRIVATE + b'\n' + MARKER + b'\n')
        with tempfile.TemporaryDirectory(dir=Path.home()) as temporary:
            args = SimpleNamespace(out=Path(temporary) / 'out', dry_run=False,
                platform='linux/amd64', boot_timeout=4200, docker_context='colima-fagi-update',
                source_ref='futureagi/standalone:v1.54.0@sha256:' + 'a' * 64,
                target_ref='futureagi/standalone:v1.55.0@sha256:' + 'b' * 64, row=object(), target={})
            session = object.__new__(rehearsal.QualificationSession)
            session.row, session.target = args.row, args.target
            session.prepare_reference = mock.Mock()
            session.validate_finished = mock.Mock()
            args.qualification = session
            driver = object.__new__(q.QualificationRehearsal)
            driver.sink, driver.deadline = session, time.monotonic() + 30
            driver._diagnostic_data = dict(active_phase='not_started', phase_timings=[])
            driver.assemble = mock.Mock()
            driver.install_and_boot = mock.Mock(side_effect=error)
            driver.cleanup_verified = False
            driver.cleanup = mock.Mock(side_effect=lambda: setattr(driver, 'cleanup_verified', True))
            with mock.patch.object(q, 'QualificationRehearsal', return_value=driver), \
                 mock.patch.object(rehearsal, '_validate_context'), \
                 mock.patch.object(resources, '_native_amd64_actions', return_value=True):
                self.assertEqual(q.run_qualification(args), 2)
            written = self.uploaded(args.out)
        carried = written['failure']['milestone_outcome']['failure']['loader_failure']
        self.assertEqual((carried['step'], carried['exception'], carried['reason_code']),
                         ('scope_operations', 'AssertionError', 'opaque_operation_table_scope_unavailable'))
        self.assertNotIn('PRIVATE', json.dumps(written))
        self.assertNotIn('/secret', json.dumps(written))

    def test_a_failed_loader_reaches_the_uploaded_file_through_a_plain_milestone(self):
        from scripts import update_rehearsal_milestone as milestone
        # An earlier stage and the last one: the failure is carried whichever stage raised it.
        for stage in (milestone.STAGES[1], milestone.STAGES[-1]):
            with self.subTest(stage=stage):
                self.through_a_plain_milestone(milestone, stage)

    def through_a_plain_milestone(self, milestone, stage):
        error = self.failure(b'noise ' + PRIVATE + b'\n' + MARKER + b'\n')
        with tempfile.TemporaryDirectory(dir=str(Path.home())) as temporary:
            out = Path(temporary) / 'evidence'
            driver = SimpleNamespace(deadline=time.monotonic() + 30, cleanup_verified=False,
                _collect_diagnostics=mock.Mock(), diagnostics=lambda: {'qualification_evidence': False})
            for method in ('assemble', 'install_and_boot', 'seed', 'observe_source', 'take_snapshot',
                           'verify_snapshot'):
                setattr(driver, method, mock.Mock())

            def phase(name, operation):
                if name == stage:
                    raise error
                operation()
            driver._phase = phase
            driver.cleanup = lambda: setattr(driver, 'cleanup_verified', True)
            args = SimpleNamespace(out=out, boot_timeout=4200, docker_context='colima-fagi-update', dry_run=False)
            with mock.patch.object(milestone.sys, 'platform', 'linux'), \
                 mock.patch.dict(os.environ, {'GITHUB_ACTIONS': 'true', 'RUNNER_ARCH': 'X64'}), \
                 mock.patch.object(milestone, 'SnapshotMilestone', return_value=driver):
                self.assertEqual(milestone.run(args), 2)
            result = json.loads((out / 'milestone.json').read_bytes())
            self.assertEqual(result['failure']['loader_failure']['reason_code'],
                             'opaque_operation_table_scope_unavailable')
            self.assertEqual(result['failure']['detail'], 'target loader failed')
            self.assertNotIn('PRIVATE', json.dumps(result))
            self.assertEqual(self.uploaded(out)['failure']['milestone_outcome']['failure']['loader_failure'],
                             result['failure']['loader_failure'])


if __name__ == '__main__':
    unittest.main()
