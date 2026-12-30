"""Real product, one opt-in, installed scheduler forward and restore acceptance.

Only the pre-existing explicit Docker opt-in gates this suite. No feature skips,
manual ticks, forged host facts, image fixtures or synthetic proof fallback.
Native CI creates frozen inputs via update_e2e/acceptance.py. Product proof
production must pass before any acceptance stack is installed.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sys
import time
import unittest

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
from deploy.tests.update_e2e import harness as e2e
from deploy.tests.update_e2e.real_automatic import (
    BIN_UPDATE_SECONDS, CRON_PERIOD_SECONDS, FAULT_SEAM, PRE_COLD_SOURCE_OBSERVATIONS, SETUP_PROBE_TIMEOUT_SECONDS,
    acceptance_policy, acceptance_reserve_seconds, policy_cli_arguments,
    pending_migration_names, read_attempt_ledger, read_event_records, scheduler_wait_budget,
    replacement_tolerant, scheduler_history, setup_timeout_seconds,
    data_usage, command_refusal, deactivate_acceptance, require_setup_and_update_budget)
from deploy.tests.update_e2e.admission_diagnostics import (
    collect_admission_diagnostics, completed_admission_block, finish_acceptance)
from deploy.update.baseline import BaselineStore
from deploy.update.contracts import ReasonCode, STANDALONE_SERVICES
from deploy.update.enrollment import AUTOMATIC_UPDATE_DISCLOSURE
from deploy.update.host_facts import selected_store
from deploy.update.scheduler_install import inspect_activation
from deploy.update.enrollment import load_setup_configuration

# The success-path scheduler history sample runs before deactivation. It is
# taken only while the deactivation budget plus this margin still fits.
SUCCESS_HISTORY_RESERVE_SECONDS = BIN_UPDATE_SECONDS + 300


@unittest.skipUnless(os.environ.get("FUTURE_AGI_UPDATE_E2E") == "1", "real E2E opt-in required")
class AutomaticLifecycleE2E(unittest.TestCase):
    def test_one_opt_in_scheduled_A_B_C(self):
        path = os.environ.get('FAGI_UPDATE_ACCEPTANCE_INPUTS')
        self.assertTrue(path, 'native acceptance.py must supply frozen real release inputs')
        inputs = json.loads(Path(path).read_bytes())
        versions = tuple(inputs['versions'])
        if inputs['mode'] == 'a-b-c':
            self.assertEqual(versions, ('v1.53.0', 'v1.54.0', 'v1.55.0'))
        else:
            self.assertEqual(inputs['mode'], 'upgrade')
            self.assertEqual(len(versions), 2)
        # acceptance.py --scenario runs one upgrade scenario per runner. Without
        # it, `scenarios` is absent and every scenario of the mode runs. Check
        # the selection before hours of qualification, and never run zero.
        default = ('forward', 'restore') if inputs['mode'] == 'upgrade' else ('forward',)
        selected = inputs.get('scenarios', list(default))
        self.assertIsInstance(selected, list, 'scenarios must be a list')
        self.assertTrue(selected, 'scenarios must not be empty')
        self.assertTrue(all(isinstance(name, str) for name in selected), 'scenarios must be names')
        self.assertEqual(len(set(selected)), len(selected), 'scenarios must not repeat')
        self.assertLessEqual(set(selected), set(default), 'unknown scenario for this mode')
        # In default order: forward (restore=False) before restore (restore=True).
        restore_flags = tuple(name == 'restore' for name in default if name in selected)
        self.assertTrue(restore_flags)
        h = e2e.Harness(base=Path(inputs['base']))  # DO NOT call fake-image start().
        with h.automatic_publisher(lane='product', versions=versions, retained_layout=versions[0],
                candidates={v: inputs['candidates'][v] for v in versions},
                deployment_dirs=inputs['deployment_dirs'], run_id=inputs['run_id'],
                deadline=inputs['deadline_monotonic'],
                acceptance_reserve_seconds=acceptance_reserve_seconds(inputs['mode'], [name for name in default if name in selected])) as publisher:
            # Qualify the immutable graph ONCE, without any enrolled installation.
            # Repeating full product qualification between cases used up the job
            # deadline without testing any additional installed-scheduler path.
            for version in versions:
                publisher.prepare(version)
            transitions = {target: publisher.transition(source, target)
                           for source, target in zip(versions, versions[1:])}
            policy = acceptance_policy(list(transitions.values()), mode=inputs['mode'])
            for restore in restore_flags:
                cleaned_up = False
                with self.subTest(scenario='failure-after-migration-restore' if restore else 'forward'):
                    # The preceding case must fully deactivate/clean up before
                    # this independent channel view and fresh A installation.
                    publisher.hide_releases()
                    self.exercise(inputs, versions[:2] if restore else versions,
                                  publisher, transitions, policy, restore=restore)
                    cleaned_up = True
                if not cleaned_up:
                    # subTest records the failure but suppresses its exception.
                    # Do not start another stack beside uncertain/pending recovery.
                    return

    def exercise(self, inputs, versions, publisher, transitions, policy, *, restore):
        deadline = inputs['deadline_monotonic']
        def remaining_timeout():
            # Never start a tick whose protected recovery reserve cannot fit in
            # the remaining job allowance. Qualification/boot share this bound.
            return scheduler_wait_budget(policy, deadline)
        publisher.publish(versions[0])
        checkout = publisher.new_checkout('restore' if restore else 'one-opt-in')
        enrolled = False
        failure = None
        store = configuration = row = None
        try:
            boot = checkout.install()
            policy = acceptance_policy([transitions[v] for v in versions[1:]], mode=inputs['mode'],
                                       source_boot_seconds=boot['seconds'])
            verify_data = publisher.seed_and_check(checkout)
            source_images = {c['Config']['Labels']['com.docker.compose.service']: c['Image']
                             for c in checkout.containers()}
            initial_migrations = checkout.migration_inventory()
            destination = checkout.evidence/'backups'
            # --yes acknowledges precisely the displayed A5 disclosure. No
            # scheduler asset is rendered/installed by this test itself.
            remaining_timeout()
            # Setup observes healthy A four times for the full stability period.
            setup_seconds = setup_timeout_seconds(policy)
            remaining = deadline-time.monotonic()
            require_setup_and_update_budget(remaining, setup_seconds, scheduler_wait_budget(policy, deadline))
            checkout.record('acceptance-budgets.json', dict(required_tick_seconds=policy.required_tick_budget_seconds,
                configured_tick_seconds=policy.tick_timeout_seconds, source_first_boot_seconds=boot['seconds'],
                scheduler_delivery_seconds=2*CRON_PERIOD_SECONDS+60, setup_timeout_seconds=setup_seconds,
                cli=list(policy_cli_arguments(policy))))
            setup = checkout.bin_update('setup', '--mode', 'apply', '--yes', '--policy', 'minor',
                '--window', 'always', '--check-interval', '300', '--scheduler', 'cron',
                '--cron-service', 'cron.service', '--docker-context', checkout.context,
                '--release-source', publisher.source, '--public-key', str(publisher.public_key),
                '--ca-file', str(publisher.ca_file), '--backup-destination', str(destination),
                *policy_cli_arguments(policy), timeout=setup_seconds)
            self.assertIn(AUTOMATIC_UPDATE_DISCLOSURE, setup.stdout.decode())
            enrolled = True
            store = selected_store(checkout.root)
            # Operator status reporting: the runner's own public projection is the
            # only record of a preflight refusal (a skipped run writes no event).
            public_dir = checkout.evidence/'public-status'
            # Diagnostics only: a refused reporting init must not cost the journey.
            reporting = checkout.bin_update('reporting', 'init', '--directory', str(public_dir), check=False)
            reporting_refusal = command_refusal(checkout, reporting)
            # Admission scales by each volume's growth while A runs: keep where it grows.
            usage = dict(setup=data_usage(checkout))
            checkout.record('data-usage.json', usage)
            def public_status():
                try:
                    slot = store.read_registration().binding.slot_id
                    return json.loads((public_dir/slot/'status.json').read_bytes())
                except (OSError, ValueError, AttributeError):
                    return None
            # Operator-facing reporting is a product feature: keep its outcome even on success.
            checkout.record('public-status.json', dict(reporting_init_returncode=getattr(reporting, 'returncode', None),
                                                       reporting_init_refusal=reporting_refusal,
                                                       status=public_status()))
            baseline = BaselineStore(store)
            # Cron atomically replaces state.json while we poll it.
            read_state = lambda: replacement_tolerant(store.read_state, [store.path/'state.json'])
            current_head = lambda: replacement_tolerant(baseline.current, [store.path/'state.json'])
            # The activated configuration also checks state.json's baseline head.
            activated = lambda: replacement_tolerant(lambda: load_setup_configuration(store),
                                                     [store.path/'state.json'])
            self.assertEqual(current_head().release.version, versions[0])
            registration = store.read_registration()
            configuration = activated()
            self.assertTrue(inspect_activation(store, configuration.policy, **configuration.scheduler_options).active)
            source_head = current_head()
            runs = set()
            proofs_before = set(destination.rglob('proof.json'))
            previous_migrations = initial_migrations
            previous_app = source_images['app']
            def scheduler_wait(predicate, *, refused=lambda: False, **kwargs):
                def check():
                    value = predicate()
                    if not value and refused():
                        # A restored or latched target is never retried: stop waiting.
                        raise AssertionError('installed scheduler restored, latched or stalled on ' + version
                                             + ' instead of advancing')
                    return value
                return e2e.wait_for(check, **kwargs)
            for position, version in enumerate(versions[1:], 1):
                row = transitions[version]
                timeout = remaining_timeout()
                migration = row['migration_evidence']
                self.assertEqual(previous_migrations['inventory_sha256'], migration['source_inventory_sha256'])
                self.assertEqual(previous_migrations['applied_sha256'], migration['source_applied_set_sha256'])
                # The ONLY update trigger is publisher visibility. We do not
                # call run/apply/retry, rewrite policies or re-enroll.
                published_at = datetime.now(timezone.utc)
                publisher.publish(version)
                if restore:
                    fault = checkout.fail_after_migrations(publisher._prepared[version]['manifest'], timeout=timeout)
                    self.assertFalse(fault['pending'])
                    self.assertEqual(fault['inventory_sha256'], migration['target_inventory_sha256'])
                    self.assertEqual(fault['applied_sha256'], migration['target_applied_set_sha256'])
                    scheduler_wait(lambda: read_state().active_attempt_id is None and
                        current_head().release == source_head.release and any(
                        r.get('kind') == 'restore' and r.get('status') == 'restored'
                        and r.get('target_version') == version for r in checkout.receipts()),
                        timeout=min(timeout, deadline-time.monotonic()), interval=2,
                        what='installed scheduler to restore source after target migration')
                    self.assertEqual(current_head().release, source_head.release)
                    self.assertEqual({c['Config']['Labels']['com.docker.compose.service']: c['Image']
                                      for c in checkout.containers()}, source_images)
                    self.assertEqual(checkout.migration_inventory(), initial_migrations)
                    checkout.verify_candidate_only_absent()
                    outcome = 'restored'
                else:
                    # No attempt within delivery plus a few healthy-source observations
                    # means every tick is refusing; stop waiting and keep the history.
                    published, started = time.monotonic(), []
                    # One run makes up to PRE_COLD_SOURCE_OBSERVATIONS healthy-source
                    # observations before it reserves an attempt; allow two such runs.
                    attempt_start_seconds = (2*CRON_PERIOD_SECONDS + 60 + 600 + 2*PRE_COLD_SOURCE_OBSERVATIONS*(
                        max(policy.probe_timeout_seconds, SETUP_PROBE_TIMEOUT_SECONDS) + policy.stability_period_seconds))
                    def stalled():
                        state = read_state()
                        if state.active_attempt_id is not None:
                            started.append(True)
                        # Same candidate, fresh completed check, and no live lock
                        # owner: an old blocked projection cannot abort active work.
                        refused = (not started and completed_admission_block(public_status() or {}, state, version,
                                   checked_after=published_at, store=store))
                        return refused or state.retry_count >= 3 or (not started
                            and time.monotonic() - published > attempt_start_seconds)
                    scheduler_wait(lambda: current_head().release.version == version and any(
                        r.get('kind') == 'apply' and r.get('status') == 'succeeded' and r.get('target_version') == version
                        for r in checkout.receipts()), timeout=min(timeout, deadline-time.monotonic()), interval=2,
                        what='installed scheduler to advance '+version+' and publish its receipt',
                        refused=lambda: (read_state().failed_target_latch is not None
                                         and read_state().failed_target_latch.version == version) or any(
                            r.get('kind') == 'restore' and r.get('target_version') == version
                            for r in checkout.receipts()) or stalled())
                    outcome = 'succeeded'
                receipts = [r for r in checkout.receipts() if r.get('status') == outcome
                            and r.get('target_version') == version]
                self.assertEqual(len(receipts), 1, 'exactly one terminal receipt per update')
                if not restore:
                    before_names = set(map(tuple, previous_migrations['applied']))
                    previous_migrations = checkout.verify_installed_release(
                        publisher._prepared[version]['manifest'], receipts[0], migration)
                    new_names = set(map(tuple, previous_migrations['applied'])) - before_names
                    pending_names = pending_migration_names(row['migration_measurements'])
                    self.assertEqual(new_names, pending_names,
                        'qualified pending migrations must actually be applied by the target')
                    self.assertEqual(len(new_names), migration['target_pending_plan_count'])
                    if inputs['mode'] == 'a-b-c':
                        self.assertEqual(len(new_names), 0 if position == 1 else 1,
                            'historical A->B adds zero migrations; B->C must execute its one new migration')
                    self.assertNotEqual(receipts[0]['target_image_ids']['app'], previous_app,
                                        'each successor must actually replace the preceding app image')
                    previous_app = receipts[0]['target_image_ids']['app']
                    dependencies = {c['Config']['Labels']['com.docker.compose.service']: c['Image']
                                    for c in checkout.containers()
                                    if c['Config']['Labels']['com.docker.compose.service'] != 'app'}
                    self.assertEqual(dependencies, {s: i for s, i in source_images.items() if s != 'app'},
                                     'the retained dependency images must not change')
                self.assertTrue(receipts[0]['run_id'])
                self.assertNotIn(receipts[0]['run_id'], runs)
                runs.add(receipts[0]['run_id'])
                attempts = [store.read_attempt(p.stem) for p in (store.path/'attempts').glob('*.json')]
                completed = [a for a in attempts if a.target.version == version]
                self.assertEqual(len(completed), 1, 'exactly one reserved forward attempt, not just one success')
                self.assertEqual(completed[0].outcome, outcome)
                ledger, leaves = read_attempt_ledger(destination/completed[0].attempt_id)
                self.assertEqual(ledger['run_id'], receipts[0]['run_id'])
                decision = 'restore-decision.json' if restore else 'success-decision.json'
                self.assertIn(decision, leaves, 'terminal immutable decision must predate acceptance')
                self.assertEqual(ledger['direction'], 'restore_decided' if restore else 'success_decided')
                self.assertIsNone(read_state().active_attempt_id)
                if restore:
                    self.assertEqual(read_state().failed_target_latch, completed[0].target)
                    self.assertEqual(receipts[0]['from_version'], versions[0])
                    self.assertEqual(receipts[0]['target_image_ids'], {'app': source_images['app']})
                    rows = checkout.containers()
                    self.assertEqual(len(rows), len(STANDALONE_SERVICES))
                    self.assertTrue(all(c['State']['Running'] and c['State'].get('Health',{}).get('Status') == 'healthy'
                                        for c in rows), 'restored source must independently be healthy')
                self.assertIsNotNone(completed[0].backup_proof_identity)
                proofs_after = set(destination.rglob('proof.json'))
                self.assertEqual(len(proofs_after-proofs_before), 1, 'exactly one cold backup per automatic update')
                proofs_before = proofs_after
                usage['after-' + version] = data_usage(checkout)
                checkout.record('data-usage.json', usage)
                self.assertEqual(store.read_registration(), registration, 'no re-enrollment')
                self.assertEqual(activated(), configuration, 'no policy/source/key/CA changes')
                verify_data()
                if not restore and position < len(versions)-1:
                    # Only after B's independent installed-image oracle passes.
                    # This checker retains BOTH A and B generations through C.
                    verify_data = checkout.seed_and_check('acceptance-'+version)
                self.assertTrue(inspect_activation(store, configuration.policy, **configuration.scheduler_options).active)
                if restore:
                    # Leave the same release visible and prove a subsequent REAL
                    # cron wake observes the latch rather than launching B again.
                    # Lock-free reads: store.read_events() would contend state.lock.
                    observed_at = completed[0].finished_at
                    e2e.wait_for(lambda: any(event.event.reported_at > observed_at and
                        ReasonCode.FAILED_TARGET_LATCHED in event.event.reason_codes
                        for event in read_event_records(store)),
                        timeout=min(2*CRON_PERIOD_SECONDS + policy.probe_timeout_seconds +
                            policy.stability_period_seconds + 60, deadline-time.monotonic()), interval=2,
                        what='completed real cron wake blocked by restored target latch')
                    state = read_state()
                    self.assertEqual(state.failed_target_latch, completed[0].target)
                    self.assertIsNone(state.active_attempt_id)
                    self.assertEqual(len(list((store.path/'attempts').glob('*.json'))), len(attempts))
                    self.assertEqual(set(destination.rglob('proof.json')), proofs_after)
                    self.assertEqual(current_head().release, source_head.release)
                    verify_data()
                    checkout.record('restored-source.json', dict(status='passed', source_version=versions[0],
                        failed_target_version=version, run_id=receipts[0]['run_id'], images=source_images,
                        fault_seam=FAULT_SEAM, candidate_only_write_absent=True,
                        subsequent_real_cron_tick=True, failed_target_latched=True, witnesses_intact=True))
            self.assertEqual(len(runs), len(versions)-1)
            checkout.record('acceptance-result.json', dict(status='passed', scenario='restore' if restore else 'forward',
                versions=list(versions), scheduler='setup-installed-cron', setup_calls=1, automatic_runs=len(runs),
                backups=len(proofs_before), witness_generations=list(checkout._witness_generations),
                witness_counts={label: len(rows) for label, rows in checkout._witness_generations.items()},
                witness_gaps=checkout.corpus.get('witness_gaps', []),
                witnesses_intact=True, product_acceptance=True))
            # One best-effort history sample on success too, after every wait and
            # while the installation is still active (finish_acceptance below
            # deactivates it). A diagnostic can never turn a passing run red,
            # and it is skipped when it could take time deactivation needs.
            try:
                if deadline-time.monotonic() >= SUCCESS_HISTORY_RESERVE_SECONDS:
                    try:
                        activation = inspect_activation(store, configuration.policy, **configuration.scheduler_options)
                    except Exception:
                        activation = None
                    try:
                        containers = checkout.containers()
                    except Exception:
                        containers = ()
                    history = scheduler_history(store, destination, containers, activation=activation)
                    history['sample'] = 'after_success'
                    checkout.record('scheduler-history.json', history)
            except Exception:
                pass
        except BaseException as error:
            failure = error
            if store is not None and configuration is not None and row is not None:
                # Collect once for ANY failure after selecting the authenticated
                # transition, including the restore seam before scheduler_wait.
                # Independent best-effort samples never replace the original error.
                try:
                    collect_admission_diagnostics(checkout, store, configuration, row)
                except Exception:
                    pass
                try:
                    checkout.record('public-status.json', dict(reporting_init_returncode=getattr(reporting, 'returncode', None),
                        reporting_init_refusal=reporting_refusal, sample='after_failure_not_original_tick',
                        status=public_status()))
                except Exception:
                    pass
                try:
                    try:
                        activation = inspect_activation(store, configuration.policy, **configuration.scheduler_options)
                    except Exception:
                        activation = None
                    try:
                        containers = checkout.containers()
                    except Exception:
                        containers = ()
                    history = scheduler_history(store, destination, containers, activation=activation)
                    history['sample'] = 'after_failure_not_original_tick'
                    checkout.record('scheduler-history.json', history)
                except Exception:
                    pass
                try:
                    usage['diagnosis'] = data_usage(checkout)
                    usage['diagnosis']['sample'] = 'after_failure_not_original_tick'
                    checkout.record('data-usage.json', usage)
                except Exception:
                    pass
            raise
        finally:
            def deactivate():
                if enrolled or selected_store(checkout.root).path.exists():
                    return deactivate_acceptance(checkout, deadline=deadline)
            # A failed deactivation retains the stack/recovery source, while
            # independently recording (never masking) the original failure.
            finish_acceptance(checkout, failure=failure, deactivate=deactivate)


if __name__ == '__main__':
    unittest.main()
