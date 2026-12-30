"""Daemon-free regression oracles. These fixtures are NOT product qualification."""
import copy
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import hashlib
import io
import json
import os
import re
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
import unittest.mock
from unittest.mock import patch

from deploy.tests.test_update_automatic_release import default_v2, fixture, versioned
from deploy.tests.update_e2e import acceptance, real_automatic as real
from deploy.update.manifest import manifest_hash

ROOT = Path(__file__).resolve().parents[3]


class InstalledReleaseOracleTests(unittest.TestCase):
    def setUp(self):
        self.h = real.ProductHarness(Path.home()/'fagi-unit-oracle', ROOT, 'fagi-upd-e2e-real-unit')
        self.h.ports = {'BACKEND_PORT': 12345}
        self.manifest = versioned(default_v2(), 'v1.54.0')
        self.digest = self.manifest['components']['standalone']['digest']
        self.rows = [{'Image': name+'-id', 'State': {'Running': True, 'Health': {'Status':'healthy'}},
                      'Config': {'Labels': {'com.docker.compose.service': name}}}
                     for name in real.STANDALONE_SERVICES]
        self.receipt = dict(kind='apply',status='succeeded',target_version='v1.54.0',run_id='test-run',
                            manifest_hash=manifest_hash(self.manifest),target_image_ids={'app':'app-id'})
        self.migrations = dict(planned=[['app','0002']],applied=[['app','0002']],pending=[],
                               inventory_sha256='a'*64,applied_sha256='b'*64)
        self.evidence = dict(target_inventory_sha256='a'*64,target_applied_set_sha256='b'*64)
        self.image = {'RepoDigests':['docker.io/futureagi/standalone@'+self.digest]}

    def verify(self):
        with patch.object(self.h,'containers',return_value=self.rows), \
             patch.object(self.h,'docker',return_value=SimpleNamespace(stdout=json.dumps([self.image]).encode())), \
             patch.object(self.h,'migration_inventory',return_value=self.migrations), \
             patch.object(self.h,'request',return_value=(200,{})), patch.object(self.h,'record'):
            return self.h.verify_installed_release(self.manifest,self.receipt,self.evidence)

    def test_independent_target_observations_pass_for_each_successor(self):
        for version in ('v1.54.0','v1.55.0'):
            with self.subTest(version=version):
                self.manifest = versioned(self.manifest,version)
                self.receipt.update(target_version=version,manifest_hash=manifest_hash(self.manifest))
                self.assertEqual(self.verify(),self.migrations)

    def test_fabricated_receipt_and_advanced_baseline_cannot_hide_A_image(self):
        self.image['RepoDigests'] = ['docker.io/futureagi/standalone@sha256:'+'c'*64]
        with self.assertRaisesRegex(AssertionError,'signed target image'):
            self.verify()

    def test_receipt_must_bind_manifest_run_and_actual_image(self):
        for field,value in (('manifest_hash','c'*64),('target_image_ids',{'app':'old-A-id'}),
                            ('target_version','v1.53.0'),('kind','restore')):
            with self.subTest(field=field):
                old=copy.deepcopy(self.receipt)
                self.receipt[field]=value
                with self.assertRaisesRegex(AssertionError,'receipt'):
                    self.verify()
                self.receipt=old

    def test_complete_but_wrong_migration_graph_or_sources_cannot_pass(self):
        for field,value in (('inventory_sha256','c'*64),('applied_sha256','c'*64),
                            ('pending',[['app','0003']]),('applied',[['app','0002'],['stale','0001']])):
            with self.subTest(field=field):
                old=copy.deepcopy(self.migrations)
                self.migrations[field]=value
                with self.assertRaisesRegex(AssertionError,'migration inventory'):
                    self.verify()
                self.migrations=old

    def test_unhealthy_actual_target_cannot_pass_on_terminal_receipt(self):
        self.rows[0]['State']['Health']['Status']='unhealthy'
        with self.assertRaisesRegex(AssertionError,'not healthy'):
            self.verify()


class WitnessGenerationTests(unittest.TestCase):
    def test_B_created_records_join_A_inventory_and_must_survive_C(self):
        class Witnesses:
            def __init__(self,driver):
                self.namespaces={}
                self.records={}
            def create(self,label):
                self.namespaces[label]={}
                self.records[label]=[dict(domain=d,identity=label+'-'+d,payload_sha256='a'*64)
                    for d in ('postgres_app','trajectdb','pg_mirror','object_store','temporal')]
                return copy.deepcopy(self.records[label])
            def read(self,label):
                return copy.deepcopy(self.records[label])
        h=real.ProductHarness(Path.home()/'fagi-unit-corpus',ROOT,'fagi-upd-e2e-real-unit')
        migrations=dict(planned=[['app','0001']],applied=[['app','0001']],pending=[])
        with patch('scripts.update_rehearsal_shipping.ProductWitnesses',Witnesses), \
             patch.object(h,'record') as record,patch.object(h,'migration_inventory',return_value=migrations):
            check_a=h.seed_and_check('under-a')
            check_b=h.seed_and_check('under-b')
            self.assertEqual(set(h._witness_generations),{'under-a','under-b'})
            self.assertEqual(set(record.call_args.args[1]['generations']),{'under-a','under-b'})
            check_a(); check_b()
            h._witnesses.records['under-b'][0]['payload_sha256']='c'*64
            # Even the original checker must inspect the expanded corpus.
            for check in (check_a,check_b):
                with self.assertRaisesRegex(AssertionError,'under-b'):
                    check()


class CandidateOnlyRestoreTests(unittest.TestCase):
    def test_real_S3_write_is_read_back_and_only_explicit_absence_passes(self):
        import base64
        h=real.ProductHarness(Path.home()/'fagi-unit-loss-window',ROOT,'fagi-upd-e2e-real-unit')
        def created(code,data):
            self.assertIn('put_object',code)
            return dict(identity=data['bucket']+'/'+data['key'],payload_sha256=hashlib.sha256(
                base64.b64decode(data['body'])).hexdigest())
        with patch.object(h,'app_python',side_effect=created),patch.object(h,'record'):
            witness=h.create_candidate_only_witness()
        self.assertEqual(witness['identity'],h._candidate_only['identity'])
        with patch.object(h,'record'),patch.object(h,'app_python',return_value=dict(identity=witness['identity'],absent=True)):
            h.verify_candidate_only_absent()
        with patch.object(h,'record'),patch.object(h,'app_python',return_value=dict(identity=witness['identity'],absent=False)):
            with self.assertRaisesRegex(AssertionError,'survived snapshot'):
                h.verify_candidate_only_absent()
        with patch.object(h,'app_python',side_effect=RuntimeError('S3 service unavailable')):
            with self.assertRaisesRegex(RuntimeError,'unavailable'):
                h.verify_candidate_only_absent()

    def test_unconfirmed_candidate_write_cannot_be_used_as_loss_evidence(self):
        h=real.ProductHarness(Path.home()/'fagi-unit-loss-window',ROOT,'fagi-upd-e2e-real-unit')
        with patch.object(h,'app_python',return_value={'identity':'not-the-created-object','payload_sha256':'a'*64}), \
             patch.object(h,'record') as record:
            with self.assertRaisesRegex(AssertionError,'read back'):
                h.create_candidate_only_witness()
            self.assertFalse(hasattr(h,'_candidate_only'))
            record.assert_not_called()


class BudgetAndInventoryTests(unittest.TestCase):
    def test_enrollment_budget_is_valid_and_each_measured_timeout_is_explicit(self):
        with tempfile.TemporaryDirectory() as temp:
            *_,proof=fixture(Path(temp)/'evidence')
            policy=real.acceptance_policy(proof['predecessors'],mode='upgrade')
        allowance=real.source_observation_seconds(policy,real.PRE_COLD_SOURCE_OBSERVATIONS)
        self.assertEqual(policy.tick_timeout_seconds,policy.required_tick_budget_seconds+allowance)
        self.assertLess(policy.tick_timeout_seconds,21600)
        flags=real.policy_cli_arguments(policy)
        self.assertEqual(flags[flags.index('--tick-timeout-seconds')+1],str(policy.tick_timeout_seconds))
        for key in ('backup','restore','migration','wait','pull','recovery-startup'):
            self.assertIn('--'+key+'-timeout-seconds',flags)
        self.assertEqual(policy.qualification_policy,'standalone-cold-restore-v1')
        self.assertEqual(policy.estimate_safety_factor,2)
        # Exercise the same configuration parser that originally refused the
        # acceptance flags, not just a separate budget arithmetic assertion.
        from deploy.update.enrollment import configuration
        values={flags[i][2:].replace('-','_'):int(flags[i+1]) for i in range(0,len(flags),2)}
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root=Path(temp)
            store=SimpleNamespace(checkout=root,path=root/'state',selection_hash='a'*64)
            options=SimpleNamespace(mode='apply',policy='minor',window='always',scheduler='cron',
                cron_service='cron.service',backup_destination=str(root/'backups'),check_interval=300,**values)
            config,_,_=configuration(store,options,real.CONTEXT)
            self.assertEqual(config.policy.tick_timeout_seconds,policy.tick_timeout_seconds)
            self.assertEqual(config.policy.required_tick_budget_seconds,policy.required_tick_budget_seconds)

    def test_real_installed_and_producer_executor_closures_match_and_bind_shipping_helper(self):
        from deploy.update.host_facts import executor_implementation_sha256
        from scripts.build_update_compatibility_proof import implementation_inventory,inventory_hash
        inventory=implementation_inventory(ROOT)
        self.assertIn('scripts/update_rehearsal_shipping.py',inventory)
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root=Path(temp)
            for name in inventory:
                target=root/name
                target.parent.mkdir(parents=True,exist_ok=True)
                shutil.copyfile(ROOT/name,target)
            expected=inventory_hash(implementation_inventory(root))
            self.assertEqual(executor_implementation_sha256(root),expected)
            helper=root/'scripts/update_rehearsal_shipping.py'
            helper.write_text(helper.read_text()+'\n# changed test helper\n')
            self.assertNotEqual(executor_implementation_sha256(root),expected)
            self.assertEqual(executor_implementation_sha256(root),inventory_hash(implementation_inventory(root)))
            helper.unlink()
            with self.assertRaises((OSError,RuntimeError)):
                executor_implementation_sha256(root)

    def test_unit_CI_exports_real_cosign_from_SHA_pinned_verified_installer(self):
        workflow=(ROOT/'.github/workflows/update-ci.yml').read_text()
        unit=workflow.split('\n  unit:\n',1)[1].split('\n  compose:\n',1)[0]
        self.assertIn('uses: ./.github/actions/setup-helm-tools',unit)
        self.assertIn('fetch-depth: 0',unit,'historical data regressions need the release tags')
        self.assertIn('filter: blob:none',unit)
        self.assertIn('persist-credentials: false',unit)
        self.assertIn('FUTURE_AGI_UPDATE_TEST_COSIGN=%s',unit)
        self.assertLess(unit.index('FUTURE_AGI_UPDATE_TEST_COSIGN=%s'),unit.index('python -m unittest discover'))
        installer=(ROOT/'.github/actions/setup-helm-tools/action.yml').read_text()
        self.assertRegex(installer,r'sigstore/cosign-installer@[0-9a-f]{40}')
        self.assertRegex(installer,r'cosign-version:\n[^\n]*\n    default: v[3-9]\.')
        self.assertIn('cosign version',installer)


class TransitionRowTests(unittest.TestCase):
    def test_B_to_C_requires_the_exact_B_predecessor_on_retained_A_layout(self):
        from deploy.tests.update_e2e.automatic_publisher import AutomaticPublisher
        from deploy.update.compatibility import PROOF_ASSET
        from deploy.update.manifest import canonical_json
        with tempfile.TemporaryDirectory() as temp:
            a=versioned(default_v2(),'v1.53.0')
            *_,b,bproof=fixture(Path(temp)/'b',previous=a,version='v1.54.0')
            *_,c,cproof=fixture(Path(temp)/'c',previous=b,version='v1.55.0',execution=a['deployment'])
            publisher=AutomaticPublisher(Path(temp)/'publisher',lane='product',versions=tuple(m['version'] for m in (a,b,c)),
                retained_layout=a['version'],candidates={m['version']:m for m in (a,b,c)})
            publisher._prepared={a['version']:dict(manifest=a),
                b['version']:dict(manifest=b,assets={PROOF_ASSET:canonical_json(bproof)}),
                c['version']:dict(manifest=c,assets={PROOF_ASSET:canonical_json(cproof)})}
            row=publisher.transition(b['version'],c['version'])
            self.assertEqual(row['execution_deployment'],a['deployment'])
            self.assertEqual(row['predecessor']['manifest_hash'],manifest_hash(b))
            with self.assertRaisesRegex(RuntimeError,'exact qualified'):
                publisher.transition(a['version'],c['version'])


class HistoricalCandidateTests(unittest.TestCase):
    def test_vendor_backup_plan_is_daemon_free_and_uses_real_opt_in(self):
        result=subprocess.run([__import__('sys').executable,'-I',str(ROOT/'deploy/tests/update_e2e/backup_ci.py'),'--plan'],
            cwd=ROOT,capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr)
        plan=json.loads(result.stdout)
        self.assertFalse(plan['product_qualification'])
        self.assertEqual(plan['opt_in'],'FAGI_UPDATE_BACKUP_E2E=1')
        self.assertNotIn('-I',plan['command'])

    def test_missing_historical_update_assets_are_not_requested_or_fabricated(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root=Path(temp)
            retained=root/'retained'; retained.mkdir()
            (retained/'docker-compose.yml').write_text('historical release data fixture')
            driver=acceptance.NativeAcceptance(root)
            version='v1.53.0'
            metadata=dict(tag_name=version,draft=False,prerelease=False,published_at='2026-10-20T00:00:00Z')
            def registry(ref):
                return 'sha256:'+hashlib.sha256(ref.encode()).hexdigest()
            with patch.object(acceptance,'get_json',return_value=metadata) as get, \
                 patch.object(driver,'command',return_value=b'a'*40+b'\n'), \
                 patch.object(driver,'extract_deployment',return_value=retained), \
                 patch.object(driver,'registry_digest',side_effect=registry) as resolve, \
                 patch.object(driver,'historical_chart',return_value=dict(chart='oci://localhost:12345/futureagi/chart',
                    version='1.53.0',digest='sha256:'+'d'*64)) as chart:
                transport=object()
                manifest,directory=driver.published(version,transport)
            self.assertEqual(directory,retained)
            self.assertEqual(len(get.call_args_list),1)
            self.assertIn('/releases/tags/'+version,get.call_args.args[0])
            self.assertNotIn('/download/',get.call_args.args[0])
            self.assertFalse(manifest['compatibility']['automatic_apply'])
            self.assertIsNone(manifest['compatibility']['validation'])
            self.assertEqual(set(manifest['components']),set(acceptance.COMPONENT_REPOSITORIES))
            self.assertEqual(resolve.call_count,len(acceptance.COMPONENT_REPOSITORIES))
            chart.assert_called_once_with(version,'a'*40,transport)
            self.assertEqual(manifest['deployment']['files'],{'docker-compose.yml':hashlib.sha256(
                (retained/'docker-compose.yml').read_bytes()).hexdigest()})

    def test_historical_chart_is_real_tag_data_on_GET_only_transport(self):
        import io
        import tarfile
        from urllib.request import urlopen,Request
        from urllib.error import HTTPError
        from deploy.tests.update_e2e.oci_registry import OCIRegistry
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp, OCIRegistry() as registry:
            driver=acceptance.NativeAcceptance(Path(temp))
            sha=subprocess.check_output(['git','rev-parse','refs/tags/v1.53.0^{commit}'],cwd=ROOT).decode().strip()
            chart=driver.historical_chart('v1.53.0',sha,registry)
            self.assertTrue(chart['chart'].startswith('oci://localhost:'))
            repository=chart['chart'].split('/',3)[-1]
            base='http://'+registry.host+'/v2/'+repository
            with urlopen(base+'/manifests/1.53.0') as response:
                raw=response.read()
            self.assertEqual('sha256:'+hashlib.sha256(raw).hexdigest(),chart['digest'])
            layer=json.loads(raw)['layers'][0]
            with urlopen(base+'/blobs/'+layer['digest']) as response:
                payload=response.read()
            with tarfile.open(fileobj=io.BytesIO(payload),mode='r:gz') as package:
                data=package.extractfile('futureagi/Chart.yaml').read()
                self.assertEqual(data,subprocess.check_output(['git','show',sha+':deploy/helm/futureagi/Chart.yaml'],cwd=ROOT))
                self.assertFalse(any('/hack/' in m.name or '/ci/' in m.name for m in package))
            with self.assertRaises(HTTPError) as error:
                urlopen(Request(base+'/blobs/uploads/',data=b'x',method='POST'))
            self.assertEqual(error.exception.code,501)

    def test_registry_resolution_selects_native_leaf_not_first_leaf_or_index(self):
        media='application/vnd.oci.image.manifest.v1+json'
        arm=dict(mediaType=media,digest='sha256:'+'a'*64,platform={'os':'linux','architecture':'arm64'})
        native=dict(mediaType=media,digest='sha256:'+'b'*64,platform={'os':'linux','architecture':'amd64'})
        unknown=dict(mediaType=media,digest='sha256:'+'c'*64,platform={'os':'unknown','architecture':'unknown'})
        index=dict(schemaVersion=2,manifests=[arm,unknown,native])
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver=acceptance.NativeAcceptance(Path(temp))
            with patch.object(driver,'command',return_value=json.dumps(index).encode()) as command:
                self.assertEqual(driver.registry_digest('docker.io/futureagi/standalone:v1.55.0'),native['digest'])
            self.assertEqual(command.call_args.args[0],['docker','--context',real.CONTEXT,'manifest','inspect',
                'docker.io/futureagi/standalone:v1.55.0'])
            observed=json.loads((Path(temp)/'platform-images.json').read_bytes())
            self.assertEqual(observed['docker.io/futureagi/standalone:v1.55.0']['descriptor'],native)
            for bad in ([arm], [native,native], [dict(native,mediaType='application/vnd.oci.image.index.v1+json')]):
                with self.subTest(bad=bad), patch.object(driver,'command',return_value=json.dumps({'manifests':bad}).encode()):
                    with self.assertRaisesRegex(ValueError,'native'):
                        driver.registry_digest('docker.io/futureagi/standalone:v1.55.0')

    def test_single_manifest_requires_real_verbose_native_descriptor(self):
        descriptor=dict(mediaType='application/vnd.docker.distribution.manifest.v2+json',
            digest='sha256:'+'b'*64,platform={'os':'linux','architecture':'amd64'})
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver=acceptance.NativeAcceptance(Path(temp))
            with patch.object(driver,'command',side_effect=[b'{"schemaVersion":2}',
                    json.dumps({'Descriptor':descriptor}).encode()]) as command:
                self.assertEqual(driver.registry_digest('docker.io/futureagi/standalone:v1.55.0'),descriptor['digest'])
            self.assertIn('--verbose',command.call_args.args[0])

    def test_absent_registry_descriptor_fails_without_making_a_candidate(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver=acceptance.NativeAcceptance(Path(temp))
            with patch.object(driver,'command',return_value=b'<no value>\n'):
                with self.assertRaisesRegex(ValueError,'immutable descriptor'):
                    driver.registry_digest('docker.io/futureagi/standalone:v1.53.0')
            self.assertFalse(list(Path(temp).glob('test-candidate-*')))

    def test_extract_real_historical_deployment_is_data_only_and_tolerates_new_missing_paths(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver=acceptance.NativeAcceptance(Path(temp))
            sha=subprocess.check_output(['git','rev-parse','refs/tags/v1.53.0^{commit}'],cwd=ROOT).decode().strip()
            retained=driver.extract_deployment('v1.53.0',sha,
                ['docker-compose.yml','agentcc-gateway/config.example.yaml','deploy/docker-compose.host-status.standalone.yml'])
            self.assertTrue((retained/'docker-compose.yml').is_file())
            self.assertTrue((retained/'agentcc-gateway/config.example.yaml').is_file())
            self.assertFalse((retained/'deploy/docker-compose.host-status.standalone.yml').exists())
            self.assertFalse((retained/'bin/update').exists())
            self.assertEqual((retained/'docker-compose.yml').read_bytes(),subprocess.check_output(
                ['git','show',sha+':docker-compose.yml'],cwd=ROOT))


class AcceptanceSequenceTests(unittest.TestCase):
    def test_fixed_historical_graph_is_qualified_once_then_reused_for_fresh_scenarios(self):
        from contextlib import nullcontext
        from unittest.mock import Mock
        from deploy.tests import test_update_e2e_automatic as automatic
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            versions = ('v1.53.0', 'v1.54.0', 'v1.55.0')
            inputs = dict(mode='a-b-c', versions=versions, base=temp, candidates={v: {} for v in versions},
                          deployment_dirs={}, run_id=123, deadline_monotonic=9999999999)
            path = Path(temp)/'inputs.json'
            path.write_text(json.dumps(inputs))
            publisher = Mock()
            publisher.transition.side_effect = ['measured-A-B', 'measured-B-C']
            harness = Mock()
            harness.automatic_publisher.return_value = nullcontext(publisher)
            case = automatic.AutomaticLifecycleE2E('test_one_opt_in_scheduled_A_B_C')
            with patch.dict(os.environ, {'FAGI_UPDATE_ACCEPTANCE_INPUTS': str(path)}), \
                 patch.object(automatic.e2e, 'Harness', return_value=harness), \
                 patch.object(automatic, 'acceptance_policy', return_value='measured-policy') as policy, \
                 patch.object(case, 'exercise') as exercise:
                case.test_one_opt_in_scheduled_A_B_C()
            self.assertEqual([c.args for c in publisher.prepare.call_args_list], [(v,) for v in versions])
            self.assertEqual(publisher.hide_releases.call_count, 1)
            self.assertEqual([c.args[1] for c in exercise.call_args_list], [versions])
            self.assertEqual([c.kwargs['restore'] for c in exercise.call_args_list], [False])
            self.assertEqual(harness.automatic_publisher.call_args.kwargs['deadline'],inputs['deadline_monotonic'])
            self.assertEqual(harness.automatic_publisher.call_args.kwargs['acceptance_reserve_seconds'],
                             real.acceptance_reserve_seconds('a-b-c'))
            policy.assert_called_once_with(['measured-A-B', 'measured-B-C'], mode='a-b-c')

    def test_actual_forward_acceptance_checks_B_then_C_and_preserves_B_generation(self):
        """Finite orchestration fixture only, not product qualification evidence."""
        self._exercise_forward_fixture()
        with self.assertRaisesRegex(AssertionError, 'signed target image'):
            self._exercise_forward_fixture(leave_running_A=True)

    def _exercise_forward_fixture(self, *, leave_running_A=False):
        import time
        from unittest.mock import Mock
        from deploy.tests import test_update_e2e_automatic as automatic
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root = Path(temp)
            versions = ('v1.53.0', 'v1.54.0', 'v1.55.0')
            manifests, inventories, rows = {}, {}, {}
            for index, version in enumerate(versions, 1):
                manifest = versioned(default_v2(), version)
                manifest['components']['standalone']['digest'] = 'sha256:'+str(index)*64
                manifests[version] = manifest
                count = 1 if index < 3 else 2
                names = [['app', '000'+str(n)] for n in range(1, count+1)]
                inventories[version] = dict(planned=names, applied=names, pending=[],
                    inventory_sha256=str(index)*64, applied_sha256=str(index+3)*64)
                if index > 1:
                    before = inventories[versions[index-2]]
                    rows[version] = dict(migration_evidence=dict(source_inventory_sha256=before['inventory_sha256'],
                        source_applied_set_sha256=before['applied_sha256'], target_inventory_sha256=str(index)*64,
                        target_applied_set_sha256=str(index+3)*64, target_pending_plan_count=0 if index == 2 else 1),
                        migration_measurements=[] if index == 2 else [dict(app_label='app', name='0002')])
            current = [versions[0]]
            receipts, attempts = [], {}
            state_path = root/'state'
            (state_path/'attempts').mkdir(parents=True)
            h = real.ProductHarness(root, ROOT, 'fagi-upd-e2e-real-unit')
            h.ports = {'BACKEND_PORT': 1234}
            h._witness_generations = {}
            h.corpus = {}
            verified_generations = []
            def seed(generation='acceptance-a'):
                h._witness_generations[generation] = []
                def verify():
                    verified_generations.append((current[0], set(h._witness_generations)))
                verify()
                return verify
            def containers():
                return [dict(Image='app-'+(versions[0] if leave_running_A else current[0]) if name == 'app' else name+'-id',
                    State={'Running': True, 'Health': {'Status': 'healthy'}},
                    Config={'Labels': {'com.docker.compose.service': name}}) for name in real.STANDALONE_SERVICES]
            def image(*args, **kwargs):
                version = versions[0] if leave_running_A else current[0]
                return SimpleNamespace(stdout=json.dumps([{'RepoDigests': ['docker.io/futureagi/standalone@'+
                    manifests[version]['components']['standalone']['digest']]}]).encode())
            def publish(version):
                current[0] = version
                if version == versions[0]:
                    return
                attempt = 'attempt-'+version
                proof = root/'backups'/attempt/'proof.json'
                proof.parent.mkdir(parents=True)
                proof.write_text('synthetic component backup identity')
                (state_path/'attempts'/(attempt+'.json')).write_text('{}')
                attempts[attempt] = SimpleNamespace(attempt_id=attempt, target=SimpleNamespace(version=version), outcome='succeeded',
                    backup_proof_identity='a'*64)
                receipts.append(dict(kind='apply', status='succeeded', target_version=version, run_id='run-'+version,
                    manifest_hash=manifest_hash(manifests[version]), target_image_ids={'app': 'app-'+version}))
            h.install, h.record, h.collect_logs, h.collect_diagnostics, h.cleanup = (Mock() for _ in range(5))
            h.install.return_value = {'seconds': 280}
            h.bin_update = Mock(return_value=SimpleNamespace(stdout=automatic.AUTOMATIC_UPDATE_DISCLOSURE.encode()))
            h.containers, h.docker, h.seed_and_check = containers, image, seed
            h.migration_inventory = lambda: inventories[current[0]]
            h.request = lambda *a, **kw: (200, {})
            h.receipts = lambda: receipts
            publisher = Mock()
            publisher.publish.side_effect = publish
            publisher.new_checkout.return_value = h
            publisher.seed_and_check.side_effect = lambda checkout: checkout.seed_and_check()
            publisher._prepared = {v: {'manifest': m} for v, m in manifests.items()}
            store = Mock(path=state_path)
            store.read_registration.return_value = 'unchanged-registration'
            store.read_state.return_value = SimpleNamespace(active_attempt_id=None)
            store.read_attempt.side_effect = lambda key: attempts[key]
            baseline = Mock()
            baseline.current.side_effect = lambda: SimpleNamespace(release=SimpleNamespace(version=current[0]))
            config = SimpleNamespace(policy='unchanged-policy', scheduler_options={})
            case = automatic.AutomaticLifecycleE2E('test_one_opt_in_scheduled_A_B_C')
            with patch.object(automatic, 'selected_store', return_value=store), \
                 patch.object(automatic, 'BaselineStore', return_value=baseline), \
                 patch.object(automatic, 'load_setup_configuration', return_value=config), \
                 patch.object(automatic, 'inspect_activation', return_value=SimpleNamespace(active=True)), \
                 patch.object(automatic, 'read_attempt_ledger', side_effect=lambda path: (
                     {'run_id': 'run-'+current[0], 'direction': 'success_decided'}, {'success-decision.json'})), \
                 patch.object(automatic, 'acceptance_policy', return_value=SimpleNamespace(
                     tick_timeout_seconds=1200, check_interval_seconds=300, required_tick_budget_seconds=1200,
                     probe_timeout_seconds=90, stability_period_seconds=180)), \
                 patch.object(automatic, 'policy_cli_arguments', return_value=()), \
                 patch.object(h, 'verify_installed_release', wraps=h.verify_installed_release) as installed:
                case.exercise(dict(mode='a-b-c', deadline_monotonic=time.monotonic()+100000), versions, publisher, rows,
                    SimpleNamespace(tick_timeout_seconds=1200, check_interval_seconds=300, required_tick_budget_seconds=1200,
                     probe_timeout_seconds=90, stability_period_seconds=180),
                    restore=False)
            self.assertEqual([c.args[0]['version'] for c in installed.call_args_list], list(versions[1:]))
            self.assertIn((versions[2], {'acceptance-a', 'acceptance-'+versions[1]}), verified_generations)
            # One setup, its status reporting, one deactivation; never a driven run/tick/apply.
            self.assertEqual([c.args[:2] for c in h.bin_update.call_args_list],
                             [('setup', '--mode'), ('reporting', 'init'), ('setup', '--deactivate')])
            h.cleanup.assert_called_once()

    def test_ledger_oracle_never_runs_recovery_or_reconciles_a_stale_checkpoint(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            directory = Path(temp)/('a'*32)
            directory.mkdir(mode=0o700)
            checkpoint = dict(schema_version=2, attempt_id=directory.name, direction='forward_pending')
            for name, value in (('recovery.json', checkpoint), ('success-decision.json', {'immutable': 'decision'})):
                path = directory/name
                path.write_text(json.dumps(value))
                path.chmod(0o600)
            before = {p.name: p.read_bytes() for p in directory.iterdir()}
            with patch('deploy.update.recovery.RecoveryLedger.open', side_effect=AssertionError('test must not recover')):
                data, leaves = real.read_attempt_ledger(directory)
            self.assertEqual(data, checkpoint)
            self.assertIn('success-decision.json', leaves)
            self.assertEqual(before, {p.name: p.read_bytes() for p in directory.iterdir()})

    def test_forward_fault_must_still_belong_to_the_exact_pre_success_transaction(self):
        from unittest.mock import Mock
        h = real.ProductHarness(Path.home()/'fagi-unit-fault', ROOT, 'fagi-upd-e2e-real-unit')
        manifest = versioned(default_v2(), 'v1.54.0')
        attempt = SimpleNamespace(attempt_id='a'*32, operation_token='b'*32,
                                  target=SimpleNamespace(manifest_hash=manifest_hash(manifest)))
        store = Mock()
        store.read_state.return_value = SimpleNamespace(active_attempt_id=attempt.attempt_id)
        store.read_attempt.return_value = attempt
        ledger = dict(direction='forward_pending', run_id='run', operation_token=attempt.operation_token,
                      expectation={'target_manifest_hash': manifest_hash(manifest)})
        leaves = set()
        with patch('deploy.update.host_facts.selected_store', return_value=store), \
             patch('deploy.update.enrollment.load_setup_configuration', return_value=SimpleNamespace(backup_destination=Path.home()/'backups')), \
             patch.object(real, 'read_attempt_ledger', return_value=(ledger, leaves)):
            self.assertEqual(h.pending_forward_attempt(manifest), 'run')
            for direction in ('success_decided', 'restore_decided'):
                ledger['direction'] = direction
                with self.assertRaisesRegex(AssertionError, 'exact pending target'):
                    h.pending_forward_attempt(manifest)
            ledger['direction'] = 'forward_pending'
            for decision in ('success-decision.json', 'restore-decision.json'):
                leaves.add(decision)
                with self.assertRaisesRegex(AssertionError, 'exact pending target'):
                    h.pending_forward_attempt(manifest)
                leaves.clear()
            ledger['operation_token'] = 'wrong-attempt'
            with self.assertRaisesRegex(AssertionError, 'exact pending target'):
                h.pending_forward_attempt(manifest)
            store.read_state.return_value.active_attempt_id = None
            with self.assertRaisesRegex(AssertionError, 'no active pre-success'):
                h.pending_forward_attempt(manifest)


class NativeFixturePermissionTests(unittest.TestCase):
    def test_retained_product_binds_keep_their_release_bytes_and_open_no_mode(self):
        from deploy.update import standalone_backup as backup
        from deploy.update.manifest import hash_path
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root = Path(temp)
            source = root/'source'
            source.mkdir(mode=0o700)
            for name in backup.CONFIG_FILES[1:]:
                path = source/name
                path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                shutil.copyfile(ROOT/name, path)
                path.chmod(0o600)  # the historical-data extractor's private modes
            manifest = default_v2()
            manifest['deployment'] = {'files': {name: hash_path(source, name) for name in backup.CONFIG_FILES[1:]}}
            evidence = root/'evidence'
            evidence.mkdir(mode=0o700)
            h = real.ProductHarness(evidence, ROOT, 'fagi-upd-e2e-real-unit')
            h.retain_deployment(source, manifest)
            # No container reads them as another user any more, so no mode is opened up.
            for name in manifest['deployment']['files']:
                self.assertEqual((h.root/name).stat().st_mode & 0o022, 0, name)
            self.assertFalse((h.root/'.env').exists(), 'retention must never copy source credentials')
            self.assertEqual(evidence.stat().st_mode & 0o777, 0o700)
            self.assertTrue(all(hash_path(h.root, name) == digest
                                for name, digest in manifest['deployment']['files'].items()))

    def test_shipped_bind_bytes_are_container_readable_but_env_and_evidence_stay_private(self):
        from deploy.tests.test_update_e2e_backup import prepare_fixture_configuration
        from deploy.update import standalone_backup as backup
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root = Path(temp)
            prepare_fixture_configuration(root)
            self.assertEqual(root.stat().st_mode & 0o777, 0o700)
            for name in backup.CONFIG_FILES:
                path = root/name
                self.assertEqual(path.stat().st_mode & 0o777, 0o600 if name == '.env' else 0o644)
                if name not in ('.env', 'docker-compose.yml'):
                    self.assertEqual(path.read_bytes(), (ROOT/name).read_bytes())
            # The shipping configuration guard still authenticates every byte;
            # no permissive backup implementation or root vendor user is needed.
            self.assertEqual(set(backup._files(root)), set(backup.CONFIG_FILES))


class CIDiagnosticTests(unittest.TestCase):
    def test_failed_native_build_retains_only_operation_and_error_status(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp, \
             patch.dict(os.environ, {'EXAMPLE_API_KEY': 'generated-secret-for-test'}):
            driver = acceptance.NativeAcceptance(Path(temp))
            def fail(argv, **kwargs):
                kwargs['stderr'].write(b'ERROR build failed generated-secret-for-test Bearer abc.def.secret\n')
                return subprocess.CompletedProcess(argv, 7, b'private stdout not for upload')
            with patch.object(acceptance.subprocess, 'run', side_effect=fail):
                with self.assertRaisesRegex(RuntimeError, 'command 1 failed'):
                    driver.command(['docker', '--context', real.CONTEXT, 'buildx', 'build', '--secret', 'private-argv'])
            path = Path(temp)/'command-diagnostics.json'
            data = json.loads(path.read_bytes())
            row = data['commands'][0]
            self.assertEqual((row['operation'], row['exit_code']), ('build', 7))
            self.assertEqual(row['stderr_class'], 'other')
            self.assertNotIn('ERROR build failed', path.read_text())
            self.assertNotIn('generated-secret-for-test', path.read_text())
            self.assertNotIn('abc.def.secret', path.read_text())
            self.assertNotIn('private-argv', path.read_text())
            self.assertNotIn('private stdout', path.read_text())
            self.assertFalse(data['qualification_evidence'])

    def test_acceptance_diagnostics_drop_credential_lines_and_skip_other_tools(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver = acceptance.NativeAcceptance(Path(temp))
            def fail(argv, **kwargs):
                kwargs['stderr'].write(b'ENV FOO_SECRET=abc\n'
                                       b'pulling https://u:p@host/repo\n'
                                       b'Error: manifest unknown\n')
                return subprocess.CompletedProcess(argv, 1, b'')
            with patch.object(acceptance.subprocess, 'run', side_effect=fail):
                with self.assertRaises(RuntimeError):
                    driver.command(['docker', '--context', real.CONTEXT, 'manifest', 'inspect', 'x'])
                # git and other tools are not docker tools: no tail at all.
                with self.assertRaises(RuntimeError):
                    driver.command(['git', 'rev-parse', 'HEAD'])
                # Registry inspection and pulls use the same error classes.
                with self.assertRaises(RuntimeError):
                    driver.command(['docker', '--context', real.CONTEXT, 'pull', 'x'])
            path = Path(temp)/'command-diagnostics.json'
            text = path.read_text()
            docker_row, git_row, pull_row = json.loads(text)['commands']
            self.assertEqual(docker_row['stderr_class'], 'manifest_unknown')
            self.assertEqual(pull_row['stderr_class'], 'manifest_unknown')
            self.assertNotIn('Error: manifest unknown', text)
            for leaked in ('FOO_SECRET', 'abc', 'u:p@', 'https://u:p@host'):
                self.assertNotIn(leaked, text)
            self.assertEqual((git_row['operation'], git_row['exit_code']), ('rev-parse', 1))
            self.assertNotIn('stderr_tail', git_row)

    def test_product_diagnostics_are_bounded_read_only_owned_and_scrub_generated_credentials(self):
        temp = tempfile.TemporaryDirectory(dir=Path.home())
        self.addCleanup(temp.cleanup)
        h = real.ProductHarness(Path(temp.name), ROOT, 'fagi-upd-e2e-real-unit')
        h._secret_values.add('actual-generated-secret')
        user_id = 'acceptance-signup-user-id'
        signup = json.dumps(dict(event='signup_auto_login', user_id=user_id)).encode()
        pending_id = 'unregistered-witness-user-id'
        failed_login = json.dumps(
            dict(event='login_infrastructure_unavailable', user_id=pending_id)
        ).encode()
        account_event = ("request_failed user_id=" + pending_id).encode()
        sentinel = b"runner-only-plain-stderr"
        services = {"b" * 64: "postgres", "a" * 64: "app"}

        def read(argv, **kwargs):
            command = argv[3:]
            if command[0] == "ps":
                stdout = "\n".join(services).encode()
            elif command[0] == "inspect":
                row = {
                    "Config": {
                        "Env": ["SECRET_KEY=actual-generated-secret"],
                        "Labels": {
                            "com.docker.compose.project": h.project,
                            "com.docker.compose.service": services[command[-1]],
                        },
                    },
                    "State": {
                        "Status": "running",
                        "Health": {"Status": "unhealthy"},
                        "ExitCode": 0,
                        "OOMKilled": False,
                    },
                    "RestartCount": 2,
                }
                stdout = json.dumps([row]).encode()
            else:
                self.assertEqual(command[:2], ["logs", "--timestamps"])
                if services[command[-1]] == "postgres":
                    return subprocess.CompletedProcess(argv, 1, signup, sentinel)
                stderr = (b"Bearer api.token.value", signup, account_event, sentinel)
                return subprocess.CompletedProcess(
                    argv,
                    0,
                    b"failure actual-generated-secret\n" + failed_login,
                    b"\n".join(stderr),
                )
            return subprocess.CompletedProcess(argv, 0, stdout, b'')
        with patch('deploy.update.processes.ProcessSupervisor') as supervisor:
            supervisor.return_value.side_effect = read
            h.collect_diagnostics(RuntimeError('arbitrary exception text'))
        encoded = (h.evidence / 'acceptance-diagnostics.json').read_text()
        data = json.loads(encoded)
        self.assertNotIn(sentinel.decode(), encoded)
        self.assertEqual(data["collection_errors"], ["log_read_failed"])
        self.assertEqual(
            data["services"]["postgres"]["logs"],
            {"events": {"signup_auto_login": 1}, "dropped_lines": 1},
        )
        self.assertEqual(
            data["services"]["app"]["logs"],
            {
                "events": {
                    "signup_auto_login": 1,
                    "login_infrastructure_unavailable": 1,
                },
                "dropped_lines": 4,
            },
        )
        self.assertNotIn(pending_id, encoded)
        self.assertNotIn(user_id, encoded)
        self.assertNotIn('actual-generated-secret', encoded)
        self.assertNotIn('api.token.value', encoded)
        self.assertNotIn('SECRET_KEY', encoded)
        self.assertNotIn('arbitrary exception', encoded)
        self.assertEqual(data['services']['app']['restart_count'], 2)
        self.assertEqual(data['exception_type'], 'RuntimeError')
        self.assertFalse(data['qualification_evidence'])
        self.assertEqual(supervisor.call_args.kwargs['output_limit'], 65536)

    def test_artifact_paths_are_an_explicit_safe_diagnostic_allowlist(self):
        text = (ROOT/'.github/workflows/update-ci.yml').read_text()
        for mode in ('upgrade', 'abc'):
            paths = [line.strip() for line in text.splitlines() if line.strip().startswith('~/fagi-upd-e2e-real-'+mode)]
            self.assertTrue(any('/qualification/diagnostics.json' in path for path in paths))
            self.assertTrue(any(path.endswith('/installed-releases.json') for path in paths))
            for path in paths:
                self.assertFalse(path.endswith(('/', '**', '*', '.env', '.key', '.tar', '.private.json')), path)
                self.assertNotIn('witness-', path)
                # Report names are exact: only the directories may be patterns.
                self.assertNotIn('*', path.rsplit('/', 1)[1], path)
        unit = text.split('\n  unit:\n', 1)[1].split('\n  compose:\n', 1)[0]
        self.assertIn('timeout-minutes: 30', unit)
        self.assertNotIn('pr-mirror-probe', ''.join(
            line for line in text.splitlines() if 'upload' in line or line.strip().startswith('${{ runner.temp }}')))

    def test_upload_selectors_choose_only_the_intended_reports(self):
        import glob
        text = (ROOT/'.github/workflows/update-ci.yml').read_text()
        for mode, collector in (('upgrade', ('collector-identity-forward.json', 'collector-identity-restore.json')),
                                ('abc', ())):
            intended = {'installed-releases.json', *collector}
            private = {'installed-v1.2.3.json', 'installed-v1.private.json', 'collector-identity-other.json',
                       'collector-identity-forward.private.json'}
            with tempfile.TemporaryDirectory() as temp:
                home, runner = Path(temp)/'home', Path(temp)/'runner'
                evidence = home/('fagi-upd-e2e-real-%s-1-1' % mode)/'acceptance'/'fagi-upd-e2e-real-x'
                evidence.mkdir(parents=True)
                runner.mkdir()
                for name in intended | private:
                    (evidence/name).write_text('{}')
                (runner/'pr-mirror-probe.json').write_text('SENTINEL-RAW-IMAGE-INSPECT')
                selectors = [line.strip().replace('${{ github.run_id }}', '1').replace('${{ github.run_attempt }}', '1')
                             .replace('${{ runner.temp }}', str(runner)).replace('~', str(home), 1)
                             for line in text.splitlines()
                             if line.strip().startswith(('~/fagi-upd-e2e-real-' + mode, '${{ runner.temp }}/'))]
                chosen = {Path(match).name for pattern in selectors for match in glob.glob(pattern)}
                self.assertEqual(chosen, intended)

    def test_cron_delivery_counts_export_only_fixed_counts(self):
        import textwrap
        text = (ROOT/'.github/workflows/update-ci.yml').read_text()
        marker = "python3 -I -c '\n"
        pieces = text.split(marker)[1:]
        self.assertEqual(len(pieces), 2)
        journal = ('2026-12-10T01:02:03+0000 host CRON[1]: (runner) CMD (umask 077; '
                   '/bin/bash -- /home/runner/bin/update run --env-file /x/.env '
                   '</dev/null >/dev/null 2>&1)\n'
                   '2026-12-10T01:02:04+0000 host other[2]: PRIVATE-FIELD-VALUE\n'
                   # A cron line for a different command is dropped, not counted.
                   '2026-12-10T01:02:05+0000 host CRON[3]: (runner) CMD '
                   '(/home/runner/bin/update status)\n')
        for piece in pieces:
            code = textwrap.dedent(piece.split("\n          ' > ", 1)[0])
            result = subprocess.run([sys.executable, '-I', '-c', code], input=journal.encode(),
                                    capture_output=True, check=True)
            self.assertEqual(json.loads(result.stdout), {
                'schema_version': 1, 'events': {'cron_delivery': 1}, 'dropped_lines': 2})
            self.assertNotIn(b'2026-12-10', result.stdout)
            self.assertNotIn(b'PRIVATE', result.stdout)


class ProgressObservabilityTests(unittest.TestCase):
    """Job-log markers and success-path timings: closed tokens and numbers only."""

    SNAPSHOT = ('acceptance/fagi-upd-e2e-real-publisher-unit/v1.55.1/qualification/'
                'milestones/qualification/%s/diagnostics.json')

    def test_package_result_keeps_only_closed_qualification_phase_fields(self):
        from deploy.tests.update_e2e import automatic_publisher as publisher
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            qualified = Path(temp)/'qualification'
            self.assertEqual(publisher.qualification_phase_timings(qualified), [])
            (qualified/'rows').mkdir(parents=True)
            path = qualified/'rows'/'diagnostics.json'
            timings = [
                dict(phase='source_first_boot', outcome='passed', duration_seconds=12.345,
                     refusal='NEVER-ECHO-REFUSAL', log_tail='NEVER-ECHO-LOG'),
                dict(phase='target_migrations', outcome='failed', duration_seconds=7),
                dict(phase='Bad-Phase', outcome='passed', duration_seconds=1.0),
                dict(phase='x'*65, outcome='passed', duration_seconds=1.0),
                dict(phase='', outcome='passed', duration_seconds=1.0),
                dict(phase='interrupted_phase', outcome='interrupted', duration_seconds=1.0),
                dict(phase='negative', outcome='passed', duration_seconds=-0.5),
                dict(phase='boolean', outcome='passed', duration_seconds=True),
                dict(phase='text', outcome='passed', duration_seconds='3'),
                dict(phase=['list'], outcome=['passed'], duration_seconds=1.0),
                dict(outcome='passed', duration_seconds=1.0),
                'NEVER-ECHO-ROW']
            path.write_text(json.dumps(dict(schema_version=1, assertion_timings={'NEVER-ECHO-CASE': 1},
                product=dict(active_phase='cleanup', phase_timings=timings,
                             product_logs={'app': {'stderr': 'NEVER-ECHO-LOGS'}}))))
            projected = publisher.qualification_phase_timings(qualified)
            self.assertEqual(projected, [
                dict(phase='source_first_boot', outcome='passed', duration_seconds=12.3),
                dict(phase='target_migrations', outcome='failed', duration_seconds=7.0)])
            self.assertNotIn('NEVER-ECHO', json.dumps(projected))
            # Oversized, truncated, duplicated or misplaced input: empty, never an exception.
            with patch.object(publisher.rehearsal, 'MAX_EVIDENCE_BYTES', 16):
                self.assertEqual(publisher.qualification_phase_timings(qualified), [])
            for raw in ('{"product":', '[]', '{"product":[]}', '{"product":{"phase_timings":{}}}',
                        '{"phase_timings":[]}', '{"product":{"phase_timings":[]},"product":{}}'):
                with self.subTest(raw=raw):
                    path.write_text(raw)
                    self.assertEqual(publisher.qualification_phase_timings(qualified), [])
        source = Path(publisher.__file__).read_text()
        self.assertIn("qualification_phases=qualification_phase_timings(output/'qualification')", source)

    def test_heartbeat_phase_is_a_closed_token_from_the_newest_snapshot(self):
        import time
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            out = Path(temp)
            self.assertEqual(acceptance.active_phase(out), 'running')
            older, newer = out/(self.SNAPSHOT % 'primary'), out/(self.SNAPSHOT % 'integrity')
            for path in (older, newer):
                path.parent.mkdir(parents=True)
            now = time.time()
            def write(path, raw, age):
                path.write_text(raw)
                os.utime(path, (now-age, now-age))
            write(older, json.dumps(dict(active_phase='source_first_boot')), 20)
            write(newer, json.dumps(dict(active_phase='backup_integrity', product_logs='NEVER-ECHO')), 10)
            self.assertEqual(acceptance.active_phase(out), 'backup_integrity')
            with patch.object(acceptance, 'PHASE_READ_BYTES', 8):
                self.assertEqual(acceptance.active_phase(out), 'running')
            # A string outside the known vocabulary is never printed.
            for value in ('target_migrations', 'Bad Phase!', 'x'*65, '', 'NEVER-ECHO-PHASE'):
                with self.subTest(value=value):
                    write(newer, json.dumps(dict(active_phase=value)), 10)
                    self.assertEqual(acceptance.active_phase(out), 'other')
            for value in (7, None, ['backup_integrity'], {'phase': 'backup_integrity'}):
                with self.subTest(value=value):
                    write(newer, json.dumps(dict(active_phase=value)), 10)
                    self.assertEqual(acceptance.active_phase(out), 'running')
            # Snapshots are rewritten in place while qualification runs.
            for raw in ('{"active_phase":"backup_integ', '', '[]'):
                with self.subTest(raw=raw):
                    write(newer, raw, 10)
                    self.assertEqual(acceptance.active_phase(out), 'running')

    def test_heartbeat_phase_from_a_stale_snapshot_is_running(self):
        import time
        self.assertEqual(acceptance.PHASE_STALE_SECONDS, 2*acceptance.HEARTBEAT_SECONDS)
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            out = Path(temp)
            path = out/(self.SNAPSHOT % 'primary')
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(dict(active_phase='source_first_boot')))
            now = time.time()
            for age, expected in ((10, 'source_first_boot'),
                                  (acceptance.PHASE_STALE_SECONDS-60, 'source_first_boot'),
                                  (acceptance.PHASE_STALE_SECONDS+60, 'running'),
                                  (24*60*60, 'running')):
                with self.subTest(age=age):
                    os.utime(path, (now-age, now-age))
                    self.assertEqual(acceptance.active_phase(out), expected)

    def test_heartbeat_phase_reads_the_deeper_interruption_snapshots(self):
        import time
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            out = Path(temp)
            primary = out/(self.SNAPSHOT % 'primary')
            deeper = out/(self.SNAPSHOT % 'interruptions/interruption-backup_sealed')
            for path in (primary, deeper):
                path.parent.mkdir(parents=True)
            primary.write_text(json.dumps(dict(active_phase='source_assertions')))
            deeper.write_text(json.dumps(dict(active_phase='interruption_restore')))
            now = time.time()
            os.utime(primary, (now-30, now-30))
            os.utime(deeper, (now-5, now-5))
            self.assertEqual(acceptance.active_phase(out), 'interruption_restore')
            # Newest across both depths wins, in either order.
            os.utime(primary, (now-1, now-1))
            self.assertEqual(acceptance.active_phase(out), 'source_assertions')
            # Only the fixed depths are read, never an arbitrary deeper file.
            primary.unlink()
            deeper.unlink()
            stray = out/(self.SNAPSHOT % 'interruptions/interruption-backup_sealed/nested')
            stray.parent.mkdir(parents=True)
            stray.write_text(json.dumps(dict(active_phase='interruption_restore')))
            self.assertEqual(acceptance.active_phase(out), 'running')

    def test_known_phases_match_the_rehearsal_sources(self):
        import re
        scripts = ROOT/'scripts'
        qualification = (scripts/'update_rehearsal_qualification.py').read_text()
        operations = qualification.split('    def execute(self):\n', 1)[1].split(
            '        for name, operation in operations:', 1)[0]
        found = re.findall(r"\('([a-z_]+)', ", operations)
        self.assertEqual(len(found), 15, found)
        milestone = (scripts/'update_rehearsal_milestone.py').read_text()
        for constant, count in (('STAGES', 6), ('BOUNDED_MILESTONES', 5)):
            literal = re.search(r'^'+constant+r' = \(([^)]*)\)', milestone, re.M)
            self.assertIsNotNone(literal, constant)
            names = re.findall(r"'([a-z_]+)'", literal.group(1))
            self.assertEqual(len(names), count, names)
            found.extend(names)
        shipping = re.findall(r"self\._phase\('([a-z_]+)'", (scripts/'update_rehearsal_shipping.py').read_text())
        self.assertEqual(len(shipping), 3, shipping)
        found.extend(shipping)
        self.assertIsInstance(acceptance.KNOWN_PHASES, frozenset)
        self.assertEqual(set(found), acceptance.KNOWN_PHASES)
        for name in acceptance.KNOWN_PHASES:
            self.assertTrue(re.fullmatch(r'[a-z_]{1,64}', name), name)

    def test_acceptance_markers_are_closed_and_the_heartbeat_stops(self):
        import io
        import re
        import threading
        import time
        start = re.compile(r'update-e2e: acceptance start mode=(a-b-c|upgrade)')
        beat = re.compile(r'update-e2e: \+[0-9]+s phase=[a-z_]{1,64}')
        end = re.compile(r'update-e2e: acceptance end rc=-?[0-9]+ seconds=[0-9]+')
        for outcome in ('returned', 'timed_out'):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory(dir=Path.home()) as temp:
                out = Path(temp)
                snapshot = out/(self.SNAPSHOT % 'primary')
                snapshot.parent.mkdir(parents=True)
                # A fresh snapshot: staleness is PHASE_STALE_SECONDS, which the
                # shortened HEARTBEAT_SECONDS below does not change.
                snapshot.write_text(json.dumps(dict(active_phase='source_first_boot',
                                                    product_logs='NEVER-ECHO-LOG')))
                driver = acceptance.NativeAcceptance(out)
                stderr = io.StringIO()
                def run(argv, **kwargs):
                    # Bounded wait until the heartbeat has printed at least once.
                    deadline = time.monotonic()+10
                    while 'phase=' not in stderr.getvalue() and time.monotonic() < deadline:
                        time.sleep(0.01)
                    kwargs['stdout'].write(b'NEVER-ECHO-CHILD-OUTPUT\n')
                    if outcome == 'timed_out':
                        raise subprocess.TimeoutExpired(argv, 1)
                    return subprocess.CompletedProcess(argv, 1)
                with patch.object(driver, 'published', return_value=({}, out)), \
                     patch.object(acceptance, 'HEARTBEAT_SECONDS', 0.01), \
                     patch.object(acceptance.subprocess, 'run', side_effect=run), \
                     patch.dict(os.environ, {'GITHUB_RUN_ID': '123'}), \
                     patch.object(acceptance.sys, 'stderr', stderr):
                    if outcome == 'timed_out':
                        with self.assertRaises(subprocess.TimeoutExpired):
                            driver.run_tests('a-b-c', None)
                    else:
                        self.assertEqual(driver.run_tests('a-b-c', None), 1)
                self.assertFalse(any(t.name == 'update-e2e-heartbeat' and t.is_alive()
                                     for t in threading.enumerate()))
                lines = stderr.getvalue().splitlines()
                self.assertTrue(start.fullmatch(lines[0]), lines)
                self.assertTrue(end.fullmatch(lines[-1]), lines)
                self.assertEqual(lines[-1].split()[3], 'rc=1' if outcome == 'returned' else 'rc=-1')
                beats = lines[1:-1]
                self.assertTrue(beats, lines)
                for line in beats:
                    self.assertTrue(beat.fullmatch(line), line)
                self.assertIn('phase=source_first_boot', beats[0])
                self.assertNotIn('NEVER-ECHO', stderr.getvalue())
                self.assertNotIn(temp, stderr.getvalue())

    def test_each_external_command_prints_one_closed_line(self):
        import io
        import re
        line = re.compile(r'update-e2e: command index=[0-9]+ tool=[a-z0-9_.-]{1,32} '
                          r'outcome=(passed|failed) seconds=[0-9]+\.[0-9]')
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp, \
             patch.dict(os.environ, {'EXAMPLE_API_KEY': 'generated-secret-for-test'}):
            driver = acceptance.NativeAcceptance(Path(temp))
            def run(argv, **kwargs):
                kwargs['stderr'].write(b'NEVER-ECHO-STDERR generated-secret-for-test\n')
                if argv[-1] == 'hang':
                    raise subprocess.TimeoutExpired(argv, 1)
                return subprocess.CompletedProcess(argv, 0 if argv[-1] == 'ok' else 3, b'NEVER-ECHO-STDOUT')
            stderr = io.StringIO()
            with patch.object(acceptance.subprocess, 'run', side_effect=run), \
                 patch.object(acceptance.sys, 'stderr', stderr):
                driver.command(['/usr/bin/git', 'rev-parse', '--private-argv', 'ok'])
                with self.assertRaises(RuntimeError):
                    driver.command(['docker', '--build-arg', 'TOKEN=private-argv', 'fail'])
                with self.assertRaises(subprocess.TimeoutExpired):
                    driver.command(['/opt/Private Tool/Run Me', 'hang'])
            lines = stderr.getvalue().splitlines()
            self.assertEqual(len(lines), 3, lines)
            for text in lines:
                self.assertTrue(line.fullmatch(text), text)
            self.assertEqual([text.split()[2:5] for text in lines], [
                ['index=1', 'tool=git', 'outcome=passed'],
                ['index=2', 'tool=docker', 'outcome=failed'],
                ['index=3', 'tool=other', 'outcome=failed']])
            for secret in ('NEVER-ECHO', 'private-argv', 'generated-secret-for-test', 'Private Tool', temp):
                self.assertNotIn(secret, stderr.getvalue())
            # The diagnostics file keeps its own bounded record per command.
            self.assertEqual(len(json.loads((Path(temp)/'command-diagnostics.json').read_bytes())['commands']), 3)


class RestoreSequenceTests(unittest.TestCase):
    """Restore branch of exercise() against REAL runner/contract record shapes.

    Finite orchestration fixture only, not product qualification evidence. The
    scheduler is simulated with the exact records the shipped restore path
    writes (apply.py restore receipt, baseline.commit_restore latch/attempt,
    runner._finish event), never a synthetic acceptance shortcut.
    """

    def _exercise_restore_fixture(self, *, latch_event=True, extra_proof=False, latch=True,
                                  history_reserve=None, history_error=False):
        import time
        from datetime import datetime, timedelta, timezone
        from unittest.mock import Mock
        from deploy.tests import test_update_e2e_automatic as automatic
        from deploy.tests.update_e2e import harness as e2e
        from deploy.update.contracts import InstallationBinding, OperationEvent, ReasonCode
        from deploy.update.runner_state import AttemptRecord, EventRecord, RunnerState, RunnerStateStore, TargetIdentity
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root = Path(temp)
            versions = ('v1.55.0', 'v1.55.1')
            manifests, inventories = {}, {}
            for index, version in enumerate(versions, 1):
                manifest = versioned(default_v2(), version)
                manifest['components']['standalone']['digest'] = 'sha256:'+str(index)*64
                manifests[version] = manifest
                names = [['app', '000'+str(n)] for n in range(1, index+1)]
                inventories[version] = dict(planned=names, applied=names, pending=[],
                    inventory_sha256=str(index)*64, applied_sha256=str(index+3)*64)
            rows = {versions[1]: dict(migration_evidence=dict(
                source_inventory_sha256=inventories[versions[0]]['inventory_sha256'],
                source_applied_set_sha256=inventories[versions[0]]['applied_sha256'],
                target_inventory_sha256=inventories[versions[1]]['inventory_sha256'],
                target_applied_set_sha256=inventories[versions[1]]['applied_sha256'], target_pending_plan_count=1),
                migration_measurements=[dict(app_label='app', name='0002')])}
            target = TargetIdentity(versions[1], manifest_hash(manifests[versions[1]]))
            binding = InstallationBinding('1'*32, 'a'*64, '2'*64, root, root/'.env', root/'.env', 'standalone',
                False, 'fagi-upd-e2e-real-unit', (root/'docker-compose.yml',), (), real.CONTEXT, 'daemon', os.geteuid())
            state_path = root/'state'
            (state_path/'attempts').mkdir(parents=True)
            state, receipts, attempts = [RunnerState()], [], {}
            reserved = datetime(2026, 10, 29, 22, tzinfo=timezone.utc)
            finished = reserved+timedelta(minutes=14)
            h = real.ProductHarness(root, ROOT, 'fagi-upd-e2e-real-unit')
            h.ports = {'BACKEND_PORT': 1234}
            h._witness_generations = {}
            h.corpus = {'witness_gaps': [{'domain': 'shared_files'}]}
            verified = []
            def seed(generation='acceptance-a'):
                h._witness_generations[generation] = [{'domain': 'postgres_app'}]
                def verify():
                    verified.append(sorted(h._witness_generations))
                verify()
                return verify
            def containers():
                return [dict(Image=name+'-'+versions[0], State={'Running': True, 'Health': {'Status': 'healthy'}},
                             Config={'Labels': {'com.docker.compose.service': name}})
                        for name in real.STANDALONE_SERVICES]
            def scheduler_restores(manifest, *, timeout):
                # What ONE installed-scheduler forward tick leaves after the
                # target migrated, then failed, then was restored.
                self.assertEqual(manifest['version'], versions[1])
                self.assertGreater(timeout, 0)
                attempt = AttemptRecord(1, 'b'*32, 'c'*32, binding, target, 'always', reserved, 'restored',
                                        finished, 'd'*64, 'e'*64)
                attempts[attempt.attempt_id] = attempt
                (state_path/'attempts'/(attempt.attempt_id+'.json')).write_text('{}')
                for number in range(2 if extra_proof else 1):
                    proof = root/'backups'/(attempt.attempt_id+str(number or ''))/'proof.json'
                    proof.parent.mkdir(parents=True)
                    proof.write_text('component backup identity')
                receipts.append(dict(kind='apply', status='failed_during_rollout', target_version=versions[1],
                                     run_id='run-B', from_version=versions[0]))
                receipts.append(dict(kind='restore', status='restored', stage='rollout', run_id='run-B',
                                     from_version=versions[0], target_version=versions[1],
                                     manifest_hash=target.manifest_hash, target_image_ids={'app': 'app-'+versions[0]}))
                state[0] = RunnerState(failed_target_latch=target if latch else None)
                leaves = [EventRecord(1, 0, OperationEvent('restored', 'restore', 'rollout', finished, 'c'*32,
                    (ReasonCode.RESTORED_AFTER_UPDATE_FAILURE,)), target)]
                if latch_event:
                    # runner._finish after the next due/not-due tick refuses B.
                    leaves.append(EventRecord(1, 1, OperationEvent('blocked', 'check', None,
                        finished+timedelta(minutes=5), 'f'*32, (ReasonCode.FAILED_TARGET_LATCHED,)), target))
                # Written by the store's own atomic writer, read back lock-free.
                (state_path/'events').mkdir(mode=0o700)
                fd = os.open(str(state_path/'events'), os.O_RDONLY)
                try:
                    for record in leaves:
                        RunnerStateStore._write(fd, '%020d.json' % record.sequence, record)
                finally:
                    os.close(fd)
                return inventories[versions[1]]
            h.install, h.record, h.collect_logs, h.collect_diagnostics, h.cleanup = (Mock() for _ in range(5))
            h.install.return_value = {'seconds': 280}
            h.verify_candidate_only_absent = Mock()
            h.fail_after_migrations = Mock(side_effect=scheduler_restores)
            h.bin_update = Mock(return_value=SimpleNamespace(stdout=automatic.AUTOMATIC_UPDATE_DISCLOSURE.encode()))
            h.containers, h.seed_and_check = containers, seed
            h.migration_inventory = lambda: inventories[versions[0]]
            h.receipts = lambda: receipts
            publisher = Mock()
            publisher.new_checkout.return_value = h
            publisher.seed_and_check.side_effect = lambda checkout: checkout.seed_and_check()
            publisher._prepared = {v: {'manifest': m} for v, m in manifests.items()}
            store = Mock(path=state_path)
            store.read_registration.return_value = 'unchanged-registration'
            store.read_state.side_effect = lambda: state[0]
            store.read_events.side_effect = AssertionError('state.lock reader would contend with the updater')
            store.read_attempt.side_effect = lambda key: attempts[key]
            source_head = SimpleNamespace(release=SimpleNamespace(version=versions[0], manifest_hash='a'*64))
            baseline = Mock()
            baseline.current.return_value = source_head
            config = SimpleNamespace(policy='unchanged-policy', scheduler_options={})
            policy = SimpleNamespace(tick_timeout_seconds=1200, check_interval_seconds=300,
                required_tick_budget_seconds=1200, probe_timeout_seconds=30, stability_period_seconds=180)
            wait = e2e.wait_for
            sampled = []
            def history(store_, destination_, containers_, *, activation):
                # Sampled while the installation is still active, before deactivation.
                self.assertNotIn(('setup', '--deactivate'), [c.args[:2] for c in h.bin_update.call_args_list])
                sampled.append(True)
                if history_error:
                    raise RuntimeError('history sample failed')
                return {'schema_version': 1, 'qualification_evidence': False}
            reserve = automatic.SUCCESS_HISTORY_RESERVE_SECONDS if history_reserve is None else history_reserve
            case = automatic.AutomaticLifecycleE2E('test_one_opt_in_scheduled_A_B_C')
            with patch.object(automatic, 'scheduler_history', side_effect=history), \
                 patch.object(automatic, 'SUCCESS_HISTORY_RESERVE_SECONDS', reserve), \
                 patch.object(automatic, 'selected_store', return_value=store), \
                 patch.object(automatic, 'BaselineStore', return_value=baseline), \
                 patch.object(automatic, 'load_setup_configuration', return_value=config), \
                 patch.object(automatic, 'inspect_activation', return_value=SimpleNamespace(active=True)), \
                 patch.object(automatic, 'read_attempt_ledger', return_value=(
                     {'run_id': 'run-B', 'direction': 'restore_decided'}, {'restore-decision.json', 'recovery.json'})), \
                 patch.object(automatic, 'acceptance_policy', return_value=policy), \
                 patch.object(automatic, 'policy_cli_arguments', return_value=()), \
                 patch.object(automatic.e2e, 'wait_for', side_effect=lambda predicate, *, timeout, interval, what:
                              wait(predicate, timeout=min(timeout, .2), interval=.01, what=what)):
                case.exercise(dict(mode='upgrade', deadline_monotonic=time.monotonic()+100000), versions,
                              publisher, rows, policy, restore=True)
            self.assertEqual(h.fail_after_migrations.call_count, 1)
            h.verify_candidate_only_absent.assert_called_once_with()
            # One setup, its status reporting, one deactivation; never a driven run/tick/apply.
            self.assertEqual([c.args[:2] for c in h.bin_update.call_args_list],
                             [('setup', '--mode'), ('reporting', 'init'), ('setup', '--deactivate')])
            self.assertEqual(verified[-1], ['acceptance-a'])
            recorded = {c.args[0]: c.args[1] for c in h.record.call_args_list}
            restored = recorded['restored-source.json']
            self.assertEqual((restored['source_version'], restored['failed_target_version']), versions)
            self.assertEqual(restored['fault_seam'], real.FAULT_SEAM)
            self.assertTrue(restored['failed_target_latched'] and restored['subsequent_real_cron_tick'])
            result = recorded['acceptance-result.json']
            self.assertEqual((result['scenario'], result['automatic_runs'], result['backups']), ('restore', 1, 1))
            self.assertEqual(result['witness_gaps'], [{'domain': 'shared_files'}])
            if history_reserve is None and not history_error:
                self.assertEqual(sampled, [True])
                self.assertEqual(recorded['scheduler-history.json']['sample'], 'after_success')
            else:
                # Skipped or failed: nothing recorded, and the run still passes.
                self.assertEqual(sampled, [] if history_reserve is not None else [True])
                self.assertNotIn('scheduler-history.json', recorded)
            h.cleanup.assert_called_once()

    def test_restore_branch_accepts_only_the_real_restore_records_and_a_later_latched_cron_wake(self):
        self._exercise_restore_fixture()

    def test_success_history_sample_reserves_the_deactivation_budget(self):
        self.assertEqual(real.BIN_UPDATE_SECONDS, 600)
        from deploy.tests import test_update_e2e_automatic as automatic
        self.assertEqual(automatic.SUCCESS_HISTORY_RESERVE_SECONDS, real.BIN_UPDATE_SECONDS+300)

    def test_success_history_sample_is_skipped_when_the_deadline_is_near(self):
        # The fixture deadline is 100000 s away: a larger reserve leaves no room.
        self._exercise_restore_fixture(history_reserve=200000)

    def test_success_history_sample_failure_never_fails_the_run(self):
        self._exercise_restore_fixture(history_error=True)

    def test_restore_without_a_later_latched_wake_is_not_accepted(self):
        with self.assertRaisesRegex(AssertionError, 'blocked by restored target latch'):
            self._exercise_restore_fixture(latch_event=False)

    def test_restore_without_the_failed_target_latch_is_not_accepted(self):
        with self.assertRaises(AssertionError):
            self._exercise_restore_fixture(latch=False)

    def test_event_oracle_reads_atomic_leaves_without_taking_state_lock(self):
        import fcntl
        from datetime import datetime, timezone
        from deploy.update.contracts import OperationEvent, ReasonCode
        from deploy.update.runner_state import EventRecord, RunnerStateStore, StoreError, TargetIdentity
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            store = SimpleNamespace(path=Path(temp))
            self.assertEqual(real.read_event_records(store), ())
            events = Path(temp)/'events'; events.mkdir(mode=0o700)
            record = EventRecord(1, 7, OperationEvent('blocked', 'check', None, datetime(2026, 10, 29, tzinfo=timezone.utc),
                'f'*32, (ReasonCode.FAILED_TARGET_LATCHED,)), TargetIdentity('v1.55.1', 'a'*64))
            fd = os.open(str(events), os.O_RDONLY)
            try:
                RunnerStateStore._write(fd, '%020d.json' % 7, record)
            finally:
                os.close(fd)
            (events/'.00000000000000000008.json.0123.tmp').write_text('partial')
            lock = os.open(str(Path(temp)/'state.lock'), os.O_RDWR | os.O_CREAT, 0o600)
            try:
                # The real updater holds state.lock: the oracle must still read.
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertEqual(real.read_event_records(store), (record,))
            finally:
                os.close(lock)
            os.rename(events/('%020d.json' % 7), events/('%020d.json' % 9))
            with self.assertRaisesRegex(AssertionError, 'identity differs'):
                real.read_event_records(store)
            (events/('%020d.json' % 9)).write_text('{"schema_version":1,"sequence":9,"sequence":9}')
            with self.assertRaises(StoreError):
                real.read_event_records(store)

    def test_restore_must_take_exactly_one_cold_backup(self):
        with self.assertRaisesRegex(AssertionError, 'exactly one cold backup'):
            self._exercise_restore_fixture(extra_proof=True)


class OracleReplacementRaceTests(unittest.TestCase):
    """Real RunnerStateStore/RecoveryLedger writers publish (temp+rename) while
    the acceptance oracle is between open and read of the old leaf."""

    def replace_during_read(self, reader, writer, leaf, point='open'):
        # The stores open leaves relative to a directory fd: match the leaf name.
        import threading
        opened, published = threading.Event(), threading.Event()
        main, state = threading.current_thread(), {'used': False, 'fd': None}
        real_open, real_read = os.open, os.read
        results = {}

        def worker():
            try:
                self.assertTrue(opened.wait(10))
                writer()
                results['published'] = True
            finally:
                published.set()

        def barrier(fd):
            opened.set()
            self.assertTrue(published.wait(10))
            results.setdefault('old_inode_links', os.fstat(fd).st_nlink)

        def hooked_open(path, *args, **kwargs):
            fd = real_open(path, *args, **kwargs)
            if threading.current_thread() is main and os.fsdecode(path) == leaf and not state['used']:
                state.update(used=True, fd=fd)
                if point == 'open':
                    barrier(fd)
            return fd

        def hooked_read(fd, count):
            if threading.current_thread() is main and fd == state['fd'] and not opened.is_set():
                barrier(fd)
            return real_read(fd, count)

        thread = threading.Thread(target=worker)
        thread.start()
        try:
            with patch.object(os, 'open', hooked_open), patch.object(os, 'read', hooked_read):
                value = reader()
        finally:
            opened.set()
            thread.join(10)
        self.assertTrue(results.get('published'))
        self.assertEqual(results['old_inode_links'], 0, 'the race was not actually exercised')
        return value

    def setUp(self):
        import dataclasses
        from deploy.tests.test_update_runner_state import registration
        from deploy.update.baseline import BaselineHead, BaselineStore, ReleaseReference
        from deploy.update.runner_state import RunnerStateStore
        temporary = tempfile.TemporaryDirectory(dir=Path.home())
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        root = self.base / 'checkout'
        root.mkdir(mode=0o700)
        (root / '.env').write_text('FIXTURE=metadata-only\n')
        self.store = RunnerStateStore(root, root / '.env')
        self.store.register(registration(self.store))
        ref = ReleaseReference('v1.53.0', '1'*64, '2'*64, None, '3'*64, '4'*64, 'future-agi/future-agi', '5'*64)
        head = BaselineHead(1, 0, self.store.read_registration().binding.installation_fingerprint,
                            ref, '6'*64, '7'*64, '8'*64, '9'*64, 'a'*64, None, None, None)
        with self.store._lock('state.lock') as fd:
            with self.store._directory(create=True, child='baselines') as heads:
                self.store._write(heads, head.identity + '.json', head)
            self.store._write(fd, 'state.json', dataclasses.replace(self.store.read_state(), baseline_head=head.identity))
        self.baseline, self.head = BaselineStore(self.store), head

    def test_polled_state_and_baseline_survive_a_concurrent_state_publication(self):
        import dataclasses
        from datetime import datetime, timezone
        state_leaf = self.store.path / 'state.json'
        def publish():
            old = self.store.read_state()
            self.store.save_state(dataclasses.replace(old, last_tick_at=datetime.now(timezone.utc)),
                                  expected_generation=old.generation)
        current = lambda: real.replacement_tolerant(self.baseline.current, [state_leaf])
        self.assertEqual(self.replace_during_read(current, publish, 'state.json'), self.head)
        state = lambda: real.replacement_tolerant(self.store.read_state, [state_leaf])
        self.assertIsNotNone(self.replace_during_read(state, publish, 'state.json').last_tick_at)

    def test_activated_configuration_read_survives_a_concurrent_state_publication(self):
        import dataclasses
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from deploy.update import enrollment
        state_leaf = self.store.path / 'state.json'
        def publish():
            old = self.store.read_state()
            self.store.save_state(dataclasses.replace(old, last_tick_at=datetime.now(timezone.utc)),
                                  expected_generation=old.generation)
        # Real load_setup_configuration and real registration/state reads; only
        # the setup documents (never replaced by a scheduled tick) are fixed.
        config = SimpleNamespace(policy='fixture')
        progress = SimpleNamespace(configuration_sha256='config', phase='activated', registration_sha256='binding')
        with patch.object(enrollment, 'read_setup_configuration', return_value=config), \
                patch.object(enrollment, '_read', return_value=progress), \
                patch.object(enrollment, '_identity', side_effect=lambda v: 'config' if v is config else 'binding'):
            activated = lambda: real.replacement_tolerant(lambda: enrollment.load_setup_configuration(self.store),
                                                          [state_leaf])
            self.assertIs(self.replace_during_read(activated, publish, 'state.json'), config)

    def test_terminal_ledger_read_survives_a_concurrent_checkpoint_at_open_and_read(self):
        from deploy.tests.test_update_recovery_ledger import expected, seal_for
        from deploy.update.recovery import RecoveryLedger
        for point in ('open', 'read'):
            with self.subTest(point=point):
                destination = self.base / ('backups-' + point)
                destination.mkdir(mode=0o700)
                ledger = RecoveryLedger.reserve(destination, expected(), operation_token='token',
                    run_id='fixture-run', binding_sha256='8'*64, old_head=self.head.identity)
                ledger.seal_backup(seal_for(ledger))
                ledger.decide_success({'run_id': 'fixture-run', 'fixture': 'interleaving-only'})
                document, leaves = self.replace_during_read(lambda: real.read_attempt_ledger(ledger.directory),
                    lambda: ledger.checkpoint('success_metadata_committed'),
                    'recovery.json', point=point)
                self.assertEqual(document['phase'], 'success_metadata_committed')
                self.assertIn('success-decision.json', leaves)

    def test_scheduler_history_keeps_tick_outcomes_but_never_operation_tokens(self):
        from datetime import datetime, timezone
        from deploy.update.contracts import OperationEvent, ReasonCode
        from deploy.update.runner_state import TargetIdentity
        token = 'secret-operation-token-' + 'f' * 16
        self.store.append_event(OperationEvent('blocked', 'apply', None, datetime(2026, 10, 30, tzinfo=timezone.utc),
                                               token, (ReasonCode.RESTORE_CAPACITY_UNKNOWN,)),
                                TargetIdentity('v1.54.0', 'b' * 64))
        container = {'Config': {'Labels': {'com.docker.compose.service': 'app',
                                           'org.opencontainers.image.version': 'v1.53.0'}},
                     'State': {'Running': True, 'Health': {'Status': 'healthy'}}}
        history = real.scheduler_history(self.store, self.base / 'no-backups', [container])
        self.assertNotIn(token, json.dumps(history))
        self.assertEqual(history['events'][-1], dict(sequence=0, target='v1.54.0', state='blocked', kind='apply',
            stage=None, phase=None, reported_at='2026-10-30T00:00:00+00:00', reason_codes=['restore_capacity_unknown']))
        self.assertEqual(history['baseline_version'], 'v1.53.0')
        self.assertFalse(history['state']['active_attempt'])
        self.assertEqual(history['running'], {'app': dict(version='v1.53.0', running=True, health='healthy')})
        self.assertEqual((history['attempts'], history['errors']), ([], []))
        self.assertIs(history['qualification_evidence'], False)

    def test_diagnostic_replay_names_the_refusing_frames_with_closed_tokens_only(self):
        # A stand-in package with bin/update's loader contract: HostRunner._refusal
        # receives the live exception; main prints the CLI's JSON summary line.
        package = self.base / 'replay-root' / 'deploy' / 'update'
        package.mkdir(parents=True)
        (package / '__init__.py').write_text('')
        (package / 'runner.py').write_text(
            'class Refused(RuntimeError):\n'
            '    def __init__(self, code):\n'
            '        self.reason_code = type("Code", (), {"value": code})()\n'
            '        super().__init__("PRIVATE /home/runner/secret")\n'
            'class HostRunner:\n'
            '    @staticmethod\n'
            '    def _refusal(exc):\n'
            '        return exc.reason_code.value\n'
            '    def tick(self):\n'
            '        try:\n'
            '            self.select()\n'
            '        except Exception as exc:\n'
            '            return self._refusal(exc)\n'
            '    def select(self):\n'
            '        prepared = type("Prepared", (), {"plan": {"decision": "blocked", "missing_env_keys": ["NEW_KEY"],\n'
            '                        "deployment_drift": {"docker-compose.yml": "x", "/etc/passwd": "y"},\n'
            '                        "reasons": ["PRIVATE /home/runner/text"]}})()\n'
            '        raise Refused("configuration_changed")\n')
        (package / '__main__.py').write_text(
            'import json\n'
            'from .runner import HostRunner\n'
            'def main(argv):\n'
            '    HostRunner().tick()\n'
            '    print(json.dumps({"disposition": "blocked", "reason_codes": ["configuration_changed", "/home/x"]}))\n'
            '    return 3\n')
        root = str(package.parent.parent)
        done = subprocess.run([sys.executable, '-I', '-c', real.REPLAY, root, '--root', root, 'run'],
                              capture_output=True, text=True, timeout=30)
        result = real.closed_replay_result(done.returncode, done.stdout + done.stderr)
        self.assertEqual(result['exit_code'], 3)
        self.assertEqual(result['disposition'], 'blocked')
        self.assertEqual(result['reason_codes'], ['configuration_changed'])
        self.assertEqual(len(result['refusals']), 1)
        refusal = result['refusals'][0]
        self.assertEqual((refusal['reason_code'], refusal['exception_type']), ('configuration_changed', 'Refused'))
        self.assertEqual([(name, function) for name, _, function in refusal['frames']],
                         [('runner.py', 'tick'), ('runner.py', 'select')])
        self.assertEqual(refusal['facts'], {'plan': dict(decision='blocked', resume=False, reasons=1,
            missing_env_keys=['NEW_KEY'], deployment_drift=['docker-compose.yml'])})
        self.assertNotIn('/home', json.dumps(result))
        self.assertNotIn('PRIVATE', json.dumps(result))

    def test_unchanged_corrupt_or_unsafe_leaf_still_fails_without_retrying(self):
        from deploy.update.runner_state import StoreError
        state_leaf = self.store.path / 'state.json'
        calls = []
        def read():
            calls.append(1)
            return self.store.read_state()
        os.chmod(state_leaf, 0o644)  # wrong mode, NOT a replacement
        with self.assertRaises(StoreError):
            real.replacement_tolerant(read, [state_leaf])
        self.assertEqual(len(calls), 1)
        os.chmod(state_leaf, 0o600)
        state_leaf.write_bytes(b'{"not": "state"}')  # in-place corruption keeps the inode
        calls.clear()
        with self.assertRaises(StoreError):
            real.replacement_tolerant(read, [state_leaf])
        self.assertEqual(len(calls), 1)


class NativeBoundaryTests(unittest.TestCase):
    def test_source_prepare_is_installer_shaped_and_real_normalization_accepts_it(self):
        from deploy.update import enrollment as en
        from deploy.update.envfile import read_env
        from deploy.update.runner_state import RunnerStateStore
        from deploy.tests.update_e2e.test_real_automatic_harness import model
        manifest=versioned(default_v2(),'v1.53.0')
        component=manifest['components']['standalone']
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            root=Path(temp)
            h=real.ProductHarness(root,ROOT,'fagi-upd-e2e-real-unit')
            h.root.mkdir(mode=0o700)
            (h.root/'docker-compose.yml').write_text('retained data fixture, no daemon')
            resolved=model(h.project)
            resolved['services']['app']['image']=component['image']
            with patch.object(h,'install_updater'),patch.object(h,'docker',return_value=SimpleNamespace(stdout=b'')), \
                 patch.object(h,'dc',return_value=SimpleNamespace(stdout=json.dumps(resolved).encode())),patch.object(h,'record'):
                h.prepare(component['digest'],version=manifest['version'])
            env=read_env(h.root/'.env')
            self.assertEqual(env['FUTURE_AGI_VERSION'],manifest['version'])
            store=RunnerStateStore(h.root,h.root/'.env')
            image_id='sha256:'+'d'*64
            installation=SimpleNamespace(env=env,env_file=h.root/'.env',
                futureagi_services=lambda:[dict(service='app',component='standalone',image=component['image'],buildable=False)],
                containers=lambda:[dict(service='app',status='running',image_id=image_id)],
                image=lambda ref:dict(id=image_id,repo_digests=[component['image'].split(':v')[0]+'@'+component['digest']]))
            before=installation.env_file.read_bytes()
            fingerprint=hashlib.sha256(before).hexdigest()
            release=SimpleNamespace(version=manifest['version'],manifest=manifest,manifest_sha256=manifest_hash(manifest))
            self.assertEqual(en.normalize_pins(store,installation,release,
                render_config=lambda installation,raw:hashlib.sha256(raw).hexdigest()),fingerprint)
            self.assertEqual(installation.env_file.read_bytes(),before,'setup must not undo or change source installation data')

    def test_source_install_pulls_native_pin_then_aliases_without_plain_app_pull(self):
        manifest=versioned(default_v2(),'v1.53.0')
        component=manifest['components']['standalone']
        h=real.ProductHarness(Path.home()/'fagi-unit-source-install',ROOT,'fagi-upd-e2e-real-unit')
        h.source_manifest=manifest
        h.model={'services':{'app':{'image':component['image']},'postgres':{'image':'postgres:17'},
                            'trajectdb':{'image':'ghcr.io/future-agi/trajectdb:v1.14.2'}}}
        image=dict(Id='sha256:'+'d'*64,Os='linux',Architecture='amd64',
                   RepoDigests=[component['image'].split(':v')[0]+'@'+component['digest']])
        def docker(*args,**kwargs):
            return SimpleNamespace(stdout=json.dumps([image]).encode() if args[:2] == ('image','inspect') else b'')
        with patch.object(h,'prepare'),patch.object(h,'docker',side_effect=docker) as command, \
             patch.object(h,'boot_source',return_value={'seconds':280}):
            self.assertEqual(h.install(),{'seconds':280})
        calls=[c.args for c in command.call_args_list]
        pinned=component['image']+'@'+component['digest']
        self.assertEqual(calls[0],('pull','--platform','linux/amd64',pinned))
        self.assertIn(('image','tag',pinned,component['image']),calls)
        self.assertNotIn(('pull',component['image']),calls)
        self.assertEqual(sum(c[0] == 'pull' for c in calls),3)
        image['Architecture']='arm64'
        with patch.object(h,'prepare'),patch.object(h,'docker',side_effect=docker) as command,patch.object(h,'boot_source') as boot:
            with self.assertRaisesRegex(AssertionError,'frozen native RepoDigest'):
                h.install()
            boot.assert_not_called()
            self.assertFalse(any(c.args[:2] == ('image','tag') for c in command.call_args_list))

    def test_source_install_pulls_locked_dependencies_by_digest_under_their_compose_tag(self):
        manifest=versioned(default_v2(),'v1.53.0')
        component=manifest['components']['standalone']
        locked='sha256:'+'4'*64
        h=real.ProductHarness(Path.home()/'fagi-unit-source-install',ROOT,'fagi-upd-e2e-real-unit')
        h.source_manifest=manifest
        h.model={'services':{'app':{'image':component['image']},'postgres':{'image':'postgres:16'},
                            'trajectdb':{'image':'ghcr.io/future-agi/trajectdb:v1.14.2'}}}
        # Only postgres is locked here; trajectdb keeps the ordinary tag pull.
        h.dependency_lock=(dict(service='postgres',image='docker.io/library/postgres:16',digest=locked),)
        image=dict(Id='sha256:'+'d'*64,Os='linux',Architecture='amd64',
                   RepoDigests=[component['image'].split(':v')[0]+'@'+component['digest']])
        def docker(*args,**kwargs):
            return SimpleNamespace(stdout=json.dumps([image]).encode() if args[:2] == ('image','inspect') else b'')
        with patch.object(h,'prepare'),patch.object(h,'docker',side_effect=docker) as command, \
             patch.object(h,'boot_source',return_value={'seconds':280}):
            self.assertEqual(h.install(),{'seconds':280})
        calls=[c.args for c in command.call_args_list]
        pin='docker.io/library/postgres@'+locked
        self.assertIn(('pull','--platform','linux/amd64',pin),calls)
        self.assertLess(calls.index(('pull','--platform','linux/amd64',pin)),calls.index(('image','tag',pin,'postgres:16')))
        self.assertNotIn(('pull','postgres:16'),calls)
        self.assertIn(('pull','ghcr.io/future-agi/trajectdb:v1.14.2'),calls)
        # A lock row for another tag is not applied; the updater's admission refuses that host.
        h.dependency_lock=(dict(service='postgres',image='docker.io/library/postgres:17',digest=locked),)
        with patch.object(h,'prepare'),patch.object(h,'docker',side_effect=docker) as command, \
             patch.object(h,'boot_source',return_value={'seconds':280}):
            h.install()
        calls=[c.args for c in command.call_args_list]
        self.assertIn(('pull','postgres:16'),calls)
        self.assertFalse([c for c in calls if c[:2] == ('image','tag') and c[-1] == 'postgres:16'])

    def test_new_checkout_installs_at_the_first_hop_dependency_lock(self):
        from deploy.tests.update_e2e.automatic_publisher import AutomaticPublisher
        lock=[dict(service='postgres',image='docker.io/library/postgres:16',digest='sha256:'+'4'*64)]
        versions=('v1.53.0','v1.54.0','v1.55.0')
        publisher=SimpleNamespace(lane='product',product_factory=lambda pub,name:SimpleNamespace(),
            versions=versions,_prepared={v:{} for v in versions},
            transition=unittest.mock.Mock(return_value=dict(dependencies=lock)))
        checkout=AutomaticPublisher.new_checkout(publisher,'one-opt-in')
        publisher.transition.assert_called_once_with('v1.53.0','v1.54.0')
        self.assertEqual(checkout.dependency_lock,tuple(lock))
        publisher.versions=('v1.53.0',); publisher._prepared={'v1.53.0':{}}
        self.assertFalse(hasattr(AutomaticPublisher.new_checkout(publisher,'one-opt-in'),'dependency_lock'))

    def test_measured_source_boot_sizes_bounded_waits_with_real_policy_and_clock_rules(self):
        from datetime import datetime,timezone
        from deploy.update.schedule import successful_check_deadline
        with tempfile.TemporaryDirectory() as temp:
            *_,proof=fixture(Path(temp)/'measurements')
            policy=real.acceptance_policy(proof['predecessors'],mode='upgrade',source_boot_seconds=280)
            self.assertEqual(policy.wait_timeout_seconds,620)
            self.assertEqual(policy.recovery_startup_timeout_seconds,620)
            self.assertEqual(policy.pull_timeout_seconds,300)
            self.assertGreaterEqual(policy.stability_period_seconds,180)
            # The tick must still hold the FULL cold budget at apply's pre-stop
            # gate after pull plus seven bounded healthy-source observations.
            observation=max(policy.probe_timeout_seconds,90)+policy.stability_period_seconds
            self.assertEqual(policy.tick_timeout_seconds,policy.required_tick_budget_seconds+7*observation)
            self.assertGreaterEqual(policy.tick_timeout_seconds-policy.pull_timeout_seconds-7*observation,
                                    policy.required_cold_budget_seconds)
            self.assertGreaterEqual(real.setup_timeout_seconds(policy),4*observation+600)
            self.assertGreater(real.setup_timeout_seconds(policy),4*policy.stability_period_seconds)
            required=real.scheduler_wait_budget(policy,100000,now=1)
            self.assertEqual(required,policy.tick_timeout_seconds+660)
            with self.assertRaises(TimeoutError) as refused:
                real.scheduler_wait_budget(policy,required,now=1)
            self.assertEqual(str(refused.exception),
                'measured acceptance budgets exceed remaining native job time: remaining=%.0fs, '
                'tick_timeout_seconds=%ds, scheduler_delivery_seconds=660s, scheduler_wait_budget=%ds'
                % (required-1,policy.tick_timeout_seconds,required))
            start=datetime(2026,10,29,tzinfo=timezone.utc)
            # Positive-only production jitter can defer a nominal five-minute
            # check to the SECOND cron delivery. Cover the real due function.
            due=successful_check_deadline(policy,start,'native-acceptance')
            self.assertLessEqual((due-start).total_seconds(),330)
            self.assertLess(2*real.CRON_PERIOD_SECONDS+60,required)
            for value in (0,-1,float('nan'),float('inf'),True,4201):
                with self.subTest(value=value),self.assertRaisesRegex(ValueError,'source boot measurement'):
                    real.acceptance_policy(proof['predecessors'],mode='upgrade',source_boot_seconds=value)

    def test_scheduler_wait_refusal_names_remaining_time_and_budget_terms(self):
        policy=SimpleNamespace(tick_timeout_seconds=1800)
        delivery=2*real.CRON_PERIOD_SECONDS+60
        required=1800+delivery
        self.assertEqual(real.scheduler_wait_budget(policy,100+required+1,now=100),required)
        # Exactly the budget left is still refused; the message carries every term.
        for remaining in (required,required-500):
            with self.subTest(remaining=remaining):
                with self.assertRaises(TimeoutError) as refused:
                    real.scheduler_wait_budget(policy,100+remaining,now=100)
                message=str(refused.exception)
                self.assertTrue(message.startswith('measured acceptance budgets exceed remaining native job time: '))
                for term in ('remaining=%ds'%remaining,'tick_timeout_seconds=1800s',
                             'scheduler_delivery_seconds=%ds'%delivery,'scheduler_wait_budget=%ds'%required):
                    self.assertIn(term,message)

    def test_measured_source_boot_clamps_at_startup_policy_boundary(self):
        from deploy.update.contracts import AUTOMATIC_POLICY_BOUNDS, POLICY_BOUNDS
        startup_limit=min(POLICY_BOUNDS['wait_timeout_seconds'][1],
                          AUTOMATIC_POLICY_BOUNDS['recovery_startup_timeout_seconds'][1])
        source_at_limit=(startup_limit-60)/2
        with tempfile.TemporaryDirectory() as temp:
            *_,proof=fixture(Path(temp)/'measurements')
            for source_boot_seconds in (source_at_limit,source_at_limit+.5):
                with self.subTest(source_boot_seconds=source_boot_seconds):
                    policy=real.acceptance_policy(proof['predecessors'],mode='upgrade',
                                                  source_boot_seconds=source_boot_seconds)
                    self.assertEqual(policy.wait_timeout_seconds,startup_limit)
                    self.assertEqual(policy.recovery_startup_timeout_seconds,startup_limit)

    def test_one_opt_in_waits_out_a_shorter_stability_period_than_the_upgrade_legs(self):
        # a-b-c waits out 120 s per healthy-source observation; the upgrade legs
        # keep 180 s. Every observation must still outlast the 90 s probe window.
        self.assertEqual(real.stability_seconds('a-b-c'),120)
        self.assertEqual(real.stability_seconds('upgrade'),real.STABILITY_SECONDS)
        self.assertEqual(real.STABILITY_SECONDS,180)
        self.assertGreater(real.stability_seconds('a-b-c'),real.SETUP_PROBE_TIMEOUT_SECONDS)
        for mode in ('restore','A-B-C','',None):
            with self.subTest(mode=mode),self.assertRaisesRegex(ValueError,'unknown acceptance mode'):
                real.stability_seconds(mode)
        with tempfile.TemporaryDirectory() as temp:
            *_,proof=fixture(Path(temp)/'measurements')
            # mode is required: a caller that forgets it never gets a default period.
            with self.assertRaises(TypeError):
                real.acceptance_policy(proof['predecessors'])
            with self.assertRaisesRegex(ValueError,'unknown acceptance mode'):
                real.acceptance_policy(proof['predecessors'],mode='restore')
            abc=real.acceptance_policy(proof['predecessors'],mode='a-b-c',source_boot_seconds=280)
            upgrade=real.acceptance_policy(proof['predecessors'],mode='upgrade',source_boot_seconds=280)
        self.assertEqual(abc.stability_period_seconds,120)
        self.assertEqual(upgrade.stability_period_seconds,180)
        # The same tick and setup identities hold at the a-b-c period.
        observation=max(abc.probe_timeout_seconds,90)+abc.stability_period_seconds
        self.assertEqual(abc.tick_timeout_seconds,abc.required_tick_budget_seconds+7*observation)
        self.assertGreaterEqual(abc.tick_timeout_seconds-abc.pull_timeout_seconds-7*observation,
                                abc.required_cold_budget_seconds)
        self.assertGreaterEqual(real.setup_timeout_seconds(abc),4*observation+600)
        # Only the stability period differs; every measured timeout is shared.
        for field in ('wait_timeout_seconds','recovery_startup_timeout_seconds','migration_timeout_seconds',
                      'backup_timeout_seconds','restore_timeout_seconds','pull_timeout_seconds',
                      'check_interval_seconds'):
            self.assertEqual(getattr(abc,field),getattr(upgrade,field),field)
        self.assertLess(abc.tick_timeout_seconds,upgrade.tick_timeout_seconds)

    def test_actual_cron_install_inspect_and_remove_use_real_renderer_with_fake_OS_only(self):
        from deploy.tests.test_update_scheduler_install import ActivationTests
        from deploy.update import scheduler_install as si
        case=ActivationTests('test_renderer_and_enable_flag_are_not_activation')
        case.setUp()
        try:
            before=case.manager.tab
            result=case.call(si.install_scheduler,backend='cron',cron_service='cron.service')
            self.assertTrue(result.active,result)
            tab=case.manager.tab.decode('utf-8',errors='replace')
            owned=[line for line in tab.splitlines() if line.startswith('*/5 ')]
            self.assertEqual(len(owned),1)
            self.assertLess(len(owned[0].encode()),1000)
            self.assertIn('/usr/bin/env -i',owned[0])
            self.assertIn('DOCKER_CONTEXT='+case.reg.binding.docker_context,owned[0])
            self.assertIn(' run --env-file ',owned[0])
            self.assertTrue(case.call(si.inspect_activation,backend='cron').active)
            self.assertEqual(case.call(si.remove_scheduler,backend='cron').state,'removed')
            self.assertEqual(case.manager.tab,before)
            self.assertEqual(case.manager.effects,['crontab','crontab'])
        finally:
            case.doCleanups()

    def test_real_cron_renderer_fits_CI_shaped_paths_with_margin(self):
        """The real renderer with the LONGEST native-CI path shapes, not fake-OS ones.

        Only the host filesystem/pwd checks are replaced (these paths exist on the
        runner, not here); the registration/launcher contract checks still run.
        """
        from datetime import datetime, timezone
        from deploy.update import scheduler_assets
        from deploy.update.contracts import AutomationPolicy, InstallationBinding
        from deploy.update.runner_state import LauncherConfig, Registration
        home = Path('/home/runner')
        checkout = (home/'fagi-upd-e2e-real-upgrade-99999999999-99'/'acceptance'/
                    ('fagi-upd-e2e-real-one-opt-in-'+'f'*12)/'installation')
        # native_launcher_path order: compose wrapper dir, docker dir, cosign dir
        # (cosign-installer's default $HOME/.cosign), then fixed system dirs.
        path = ':'.join(['/home/runner/fagi-upd-e2e-real-tools.AbCdEf', '/usr/bin', '/home/runner/.cosign',
                         '/bin', '/usr/sbin', '/sbin'])
        python = Path('/opt/hostedtoolcache/Python/3.12.12/x64/bin/python3')
        binding = InstallationBinding('1'*32, 'a'*64, '2'*64, checkout, checkout/'.env', checkout/'.env',
            'standalone', False, 'fagi-upd-e2e-real-one-opt-in-'+'f'*12, (checkout/'docker-compose.yml',), (),
            real.CONTEXT, 'daemon', os.geteuid())
        registration = Registration(1, binding, LauncherConfig(python, home, path, 'runner'),
                                    datetime(2026, 10, 29, tzinfo=timezone.utc))
        def contract_only(value):
            value.__post_init__()
            value.launcher.__post_init__()
        store = SimpleNamespace(read_registration=lambda: registration)
        with patch.object(scheduler_assets, '_validate', side_effect=contract_only) as validate:
            assets = scheduler_assets.render_scheduler(store, AutomationPolicy(), backend='cron')
        validate.assert_called_once_with(registration)
        (content,) = assets.files.values()
        (line,) = [row for row in content.splitlines() if row.startswith('*/5 ')]
        self.assertLess(len(line.encode()), 1000-200, 'cron entry must keep margin under the 1000-byte bound')
        for value in ('HOME=/home/runner', 'PATH='+path, 'PYTHON='+str(python), 'DOCKER_CONTEXT='+real.CONTEXT,
                      str(checkout/'bin/update')+' run --env-file '+str(checkout/'.env')):
            self.assertIn(value, line)

    def test_acceptance_reserve_is_derived_from_measured_boot_cron_and_stability(self):
        start=2*real.MEASURED_FIRST_BOOT_SECONDS+60
        def terms(stability):
            boot=start+4*stability  # fresh A plus four setup stability passes
            update=2*real.CRON_PERIOD_SECONDS+60+start+stability+7*stability
            return boot,update
        # Each mode's reserve uses that mode's stability period.
        boot,update=terms(real.stability_seconds('a-b-c'))
        self.assertEqual(real.acceptance_reserve_seconds('a-b-c'),boot+2*update)
        boot,update=terms(real.stability_seconds('upgrade'))
        self.assertEqual(real.acceptance_reserve_seconds('upgrade'),2*(boot+update)+start+2*real.CRON_PERIOD_SECONDS+60)
        # Including setup and pre-stop observations, acceptance must leave at
        # least half the job for qualification (and PR builds in upgrade mode).
        # The reserve bounds qualification; it is not a guard on acceptance.
        for mode in ('a-b-c','upgrade'):
            self.assertLess(real.acceptance_reserve_seconds(mode),acceptance.JOB_SECONDS//2)
        with self.assertRaises(ValueError):
            real.acceptance_reserve_seconds('restore')

    def test_a_single_scenario_job_reserves_time_for_its_own_scenario_only(self):
        start=2*real.MEASURED_FIRST_BOOT_SECONDS+60
        boot=start+4*real.STABILITY_SECONDS
        update=2*real.CRON_PERIOD_SECONDS+60+start+real.STABILITY_SECONDS+7*real.STABILITY_SECONDS
        forward=boot+update
        restore=boot+update+start+2*real.CRON_PERIOD_SECONDS+60
        self.assertEqual(real.acceptance_reserve_seconds('upgrade',['forward']),forward)
        self.assertEqual(real.acceptance_reserve_seconds('upgrade',['restore']),restore)
        # Both scenarios, named or by default, keep the reserve as before.
        for scenarios in (None,['forward','restore']):
            self.assertEqual(real.acceptance_reserve_seconds('upgrade',scenarios),forward+restore)
        self.assertEqual(real.acceptance_reserve_seconds('a-b-c',['forward']),real.acceptance_reserve_seconds('a-b-c'))
        for mode,scenarios in (('upgrade',[]),('upgrade',['forward','forward']),('upgrade',['other']),
                               ('a-b-c',['restore'])):
            with self.subTest(mode=mode,scenarios=scenarios), self.assertRaises(ValueError):
                real.acceptance_reserve_seconds(mode,scenarios)

    def test_restore_only_reserve_is_a_lower_bound_so_the_setup_guard_refuses_at_it(self):
        # The reserve only bounds qualification and is a LOWER bound: it never
        # covers setup plus one measured scheduled update, so a leg left with
        # just the reserve is refused by the setup guard, which names every
        # term. Asserted as that property so moved constants keep it valid.
        with tempfile.TemporaryDirectory() as temp:
            *_,proof=fixture(Path(temp)/'measurements')
            policy=real.acceptance_policy(proof['predecessors'],mode='upgrade',
                                          source_boot_seconds=real.MEASURED_FIRST_BOOT_SECONDS)
        setup=real.setup_timeout_seconds(policy)
        now=1
        reserve=real.acceptance_reserve_seconds('upgrade',['restore'])
        self.assertLess(reserve,real.acceptance_reserve_seconds('upgrade'))
        wait=real.scheduler_wait_budget(policy,100000,now=now)
        self.assertLessEqual(reserve,setup+wait)
        # The setup guard's own boundary: the first second past setup plus one update.
        real.require_setup_and_update_budget(setup+wait+1,setup,wait)
        for remaining in (reserve,setup+wait,wait+1):
            with self.subTest(remaining=remaining):
                with self.assertRaises(TimeoutError) as raised:
                    real.require_setup_and_update_budget(remaining,setup,wait)
                self.assertEqual(str(raised.exception),
                    'setup and one scheduled update exceed remaining native job time: '
                    'remaining=%ds, setup_timeout_seconds=%ds, scheduler_wait_budget=%ds'%(remaining,setup,wait))

    def test_product_operations_use_the_runner_proven_isolated_invocation(self):
        h=real.ProductHarness(Path.home()/'fagi-unit-app-python',ROOT,'fagi-upd-e2e-real-unit')
        output=b'Django startup log line\n{"identity":"bucket/key","payload_sha256":"'+b'a'*64+b'"}\n'
        with patch.object(h,'service_id',return_value='c'*64), \
             patch.object(h,'docker',return_value=SimpleNamespace(stdout=output)) as docker:
            self.assertEqual(h.app_python('print(1)',{'k':'v'}),{'identity':'bucket/key','payload_sha256':'a'*64})
        self.assertEqual(docker.call_args.args,('exec','-i','c'*64,'python','-I','-B','-cprint(1)'))
        self.assertEqual(docker.call_args.kwargs['input'],b'{"k":"v"}')
        self.assertNotIn('-c',docker.call_args.args)
        with patch.object(h,'service_id',return_value='c'*64), \
             patch.object(h,'docker',return_value=SimpleNamespace(stdout=b'{"a":1,"a":2}\n')):
            with self.assertRaises(Exception):
                h.app_python('print(1)',{})

    def test_native_PATH_drops_ambient_entries_but_keeps_actual_host_tools(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            directory=Path(temp)
            for name in ('docker-compose','docker','cosign'):
                path=directory/name
                path.write_text('#!/bin/sh\nexit 99\n')
                path.chmod(0o700)
            path=real.native_launcher_path({'PATH':str(directory)+':/untrusted/irrelevant/path'})
            self.assertEqual(path,str(directory)+':/usr/bin:/bin:/usr/sbin:/sbin')
            self.assertNotIn('untrusted',path)
            (directory/'cosign').unlink()
            with self.assertRaisesRegex(ValueError,'cosign'):
                real.native_launcher_path({'PATH':str(directory)})

    def test_upgrade_qualifies_once_and_reuses_exact_candidate_for_fresh_forward_and_restore(self):
        from contextlib import nullcontext
        from unittest.mock import Mock
        from deploy.tests import test_update_e2e_automatic as automatic
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            versions=('v1.55.0','v1.55.1')
            inputs=dict(mode='upgrade',versions=versions,base=temp,candidates={v:{} for v in versions},
                deployment_dirs={},run_id=123,deadline_monotonic=9999999999)
            path=Path(temp)/'inputs.json'; path.write_text(json.dumps(inputs))
            publisher=Mock()
            publisher.transition.return_value='measured-stable-pr'
            harness=Mock()
            harness.automatic_publisher.return_value=nullcontext(publisher)
            case=automatic.AutomaticLifecycleE2E('test_one_opt_in_scheduled_A_B_C')
            with patch.dict(os.environ,{'FAGI_UPDATE_ACCEPTANCE_INPUTS':str(path)}), \
                 patch.object(automatic.e2e,'Harness',return_value=harness), \
                 patch.object(automatic,'acceptance_policy',return_value='measured-policy'),patch.object(case,'exercise') as exercise:
                case.test_one_opt_in_scheduled_A_B_C()
            self.assertEqual([c.args for c in publisher.prepare.call_args_list],[(v,) for v in versions])
            self.assertEqual([c.kwargs['restore'] for c in exercise.call_args_list],[False,True])
            self.assertEqual([c.args[1] for c in exercise.call_args_list],[versions,versions])
            self.assertEqual(publisher.hide_releases.call_count,2)

    def run_scenario_selection(self,mode,**selection):
        """Runs the automatic test method on mocks; `scenarios` is set only when given."""
        from contextlib import nullcontext
        from unittest.mock import Mock
        from deploy.tests import test_update_e2e_automatic as automatic
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            versions=('v1.53.0','v1.54.0','v1.55.0') if mode == 'a-b-c' else ('v1.55.0','v1.55.1')
            inputs=dict(mode=mode,versions=versions,base=temp,candidates={v:{} for v in versions},
                deployment_dirs={},run_id=123,deadline_monotonic=9999999999,**selection)
            path=Path(temp)/'inputs.json'; path.write_text(json.dumps(inputs))
            publisher=Mock()
            publisher.transition.return_value='measured'
            harness=Mock()
            harness.automatic_publisher.return_value=nullcontext(publisher)
            case=automatic.AutomaticLifecycleE2E('test_one_opt_in_scheduled_A_B_C')
            with patch.dict(os.environ,{'FAGI_UPDATE_ACCEPTANCE_INPUTS':str(path)}), \
                 patch.object(automatic.e2e,'Harness',return_value=harness), \
                 patch.object(automatic,'acceptance_policy',return_value='measured-policy'), \
                 patch.object(case,'exercise') as exercise:
                try:
                    case.test_one_opt_in_scheduled_A_B_C()
                    error=None
                except AssertionError as raised:
                    error=raised
            return error,versions,publisher,harness,exercise

    def test_one_upgrade_scenario_runs_alone_after_the_same_single_qualification(self):
        for scenario,restore in (('forward',False),('restore',True)):
            with self.subTest(scenario=scenario):
                error,versions,publisher,harness,exercise=self.run_scenario_selection('upgrade',scenarios=[scenario])
                self.assertIsNone(error)
                self.assertEqual([c.args for c in publisher.prepare.call_args_list],[(v,) for v in versions])
                self.assertEqual([c.kwargs['restore'] for c in exercise.call_args_list],[restore])
                self.assertEqual([c.args[1] for c in exercise.call_args_list],[versions])
                self.assertEqual(publisher.hide_releases.call_count,1)
        # Both named, in either order, runs forward then restore, as the default does.
        for both in (['forward','restore'],['restore','forward']):
            error,versions,publisher,harness,exercise=self.run_scenario_selection('upgrade',scenarios=both)
            self.assertIsNone(error)
            self.assertEqual([c.kwargs['restore'] for c in exercise.call_args_list],[False,True])
        # No `scenarios` key: every scenario of the mode, unchanged.
        for mode,expected in (('upgrade',[False,True]),('a-b-c',[False])):
            error,versions,publisher,harness,exercise=self.run_scenario_selection(mode)
            self.assertIsNone(error)
            self.assertEqual([c.kwargs['restore'] for c in exercise.call_args_list],expected)

    def test_a_bad_scenario_selection_fails_before_any_qualification(self):
        for mode,scenarios in (('upgrade',[]),('upgrade',['forward','forward']),('upgrade',['both']),
                               ('upgrade',['Forward']),('upgrade',['one-opt-in']),('upgrade','forward'),
                               ('upgrade',None),('upgrade',[None]),('upgrade',{'forward':True}),
                               ('a-b-c',['restore']),('a-b-c',['forward','restore']),('a-b-c',[])):
            with self.subTest(mode=mode,scenarios=scenarios):
                error,versions,publisher,harness,exercise=self.run_scenario_selection(mode,scenarios=scenarios)
                self.assertIsInstance(error,AssertionError)
                harness.automatic_publisher.assert_not_called()
                publisher.prepare.assert_not_called()
                exercise.assert_not_called()

    def test_test_only_fault_stops_only_exact_pre_success_candidate_after_migrations(self):
        h=real.ProductHarness(Path.home()/'fagi-unit-fixed-fault',ROOT,'fagi-upd-e2e-real-unit')
        h.ports={'BACKEND_PORT':1234}
        manifest=versioned(default_v2(),'v1.54.0')
        component=manifest['components']['standalone']
        container=dict(Id='a'*64,Image='sha256:'+'d'*64,State={'Running':True},Config={'Labels':{
            'com.docker.compose.project':h.project,'com.docker.compose.service':'app'}})
        image=dict(RepoDigests=[component['image'].split(':v')[0]+'@'+component['digest']])
        migrations=dict(planned=[['app','0002']],applied=[['app','0002']],pending=[])
        def docker(*args,**kwargs):
            return SimpleNamespace(stdout=json.dumps([image if args[0]=='image' else container]).encode())
        for foreign in (False,True):
            with self.subTest(foreign=foreign),patch.object(h,'containers',return_value=[container]), \
                 patch.object(h,'docker',side_effect=docker) as command,patch.object(h,'request',return_value=(200,{})), \
                 patch.object(h,'migration_inventory',return_value=migrations),patch.object(h,'pending_forward_attempt',return_value='run'), \
                 patch.object(h,'create_candidate_only_witness',return_value={'identity':'S3-private'}),patch.object(h,'record') as record:
                container['Config']['Labels']['com.docker.compose.project']='foreign' if foreign else h.project
                if foreign:
                    with self.assertRaisesRegex(AssertionError,'identity changed'):
                        h.fail_after_migrations(manifest,timeout=2)
                    self.assertFalse(any(c.args[0]=='stop' for c in command.call_args_list))
                else:
                    self.assertEqual(h.fail_after_migrations(manifest,timeout=2),migrations)
                    self.assertEqual(command.call_args.args,('stop','--time','10',container['Id']))
                    self.assertEqual(record.call_args.args[1]['fault_seam'],real.FAULT_SEAM)
        from scripts.build_update_compatibility_proof import implementation_inventory
        self.assertTrue(all(real.FAULT_SEAM not in (ROOT/name).read_text() for name in implementation_inventory()))


# The MinIO-to-launcher crossing: a Real automatic leg ends "manual by design".
# While the source release runs MinIO as its object store and the candidate
# runs the launcher (deploy/standalone/bin/objects-store), the candidate's
# health check cannot pass until deploy/standalone/migrate-object-store runs,
# which no automatic update does (INSTALLATION.md, Upgrading). A refused leg
# ends in the named outcome only when the refusal has that exact shape.
MINIO_CONF = """\
[program:redis]
command=redis-server /etc/futureagi/secrets/redis.conf

[program:objects]
command=minio server /data/objects --address 127.0.0.1:9007 --console-address 127.0.0.1:9006 --quiet
user=objects
"""

LAUNCHER_CONF = """\
[program:objects]
command=/opt/futureagi/bin/objects-store versitygw --port 127.0.0.1:9007 --allow-any-region --health /minio/health/live --quiet posix --sidecar /data/objects-meta --versioning-dir /data/objects-versions /data/objects
autorestart=true
"""


class ObjectStoreProgramTests(unittest.TestCase):
    def test_minio_and_the_launcher_are_told_apart_by_the_program_run(self):
        self.assertEqual(acceptance.object_store_program(MINIO_CONF), "minio")
        # The launcher's own arguments name /minio/health/live: not MinIO.
        self.assertEqual(acceptance.object_store_program(LAUNCHER_CONF), "launcher")

    def test_anything_else_is_unknown(self):
        for text in (
            None,
            b"[program:objects]\ncommand=minio server /data\n",
            "",
            "[program:redis]\ncommand=redis-server\n",
            "[program:objects]\nuser=objects\n",
            "[program:objects]\ncommand=\n",
            "[program:objects]\ncommand=/usr/bin/minio-wrapper server /data\n",
            "[program:objects]\ncommand=minio gateway s3\n",
            "[program:objects]\ncommand=/opt/other/bin/objects-store versitygw /data\n",
            "[program:objects]\ncommand='unbalanced\n",
            "[program:objects\ncommand=minio server /data\n",
        ):
            with self.subTest(text=text):
                self.assertIsNone(acceptance.object_store_program(text))

    def test_this_checkout_runs_the_launcher(self):
        conf = (ROOT / "deploy/standalone/supervisord.conf").read_text()
        self.assertEqual(acceptance.object_store_program(conf), "launcher")


class CrossingSwitchTests(unittest.TestCase):
    def test_the_switch_holds_only_from_minio_to_the_launcher(self):
        self.assertTrue(acceptance.minio_crossing(MINIO_CONF, LAUNCHER_CONF))
        for source, candidate in (
            (LAUNCHER_CONF, LAUNCHER_CONF),
            (MINIO_CONF, MINIO_CONF),
            (LAUNCHER_CONF, MINIO_CONF),
            (None, LAUNCHER_CONF),
            (MINIO_CONF, None),
            ("", ""),
        ):
            with self.subTest(source=source, candidate=candidate):
                self.assertFalse(acceptance.minio_crossing(source, candidate))


# The forward leg's qualification refusal on a PR containing the launcher,
# upgrading from v1.68.0 (Update CI run 50651334720): only the fields the
# checks read, container ids replaced by synthetic ones.
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "minio-crossing-refusal.json"


def refusal():
    return json.loads(FIXTURE.read_text())


def product(diagnostic):
    return diagnostic["product"]["product"]


def candidate_samples(diagnostic):
    """The samples whose containers are neither the source's nor the restored ones."""
    resources = product(diagnostic)["resources"]
    first = {row["ID"] for row in resources[0]["stats"]}
    last = {row["ID"] for row in resources[-1]["stats"]}
    return [
        r for r in resources if {row["ID"] for row in r["stats"]} not in (first, last)
    ]


class ManualByDesignTests(unittest.TestCase):
    def assertRed(self, diagnostic):
        self.assertFalse(acceptance.manual_by_design(diagnostic))

    def test_the_observed_refusal_is_manual_by_design(self):
        self.assertTrue(acceptance.manual_by_design(refusal()))

    def test_any_other_refusal_stays_red(self):
        for key, value in (
            ("refusal_code", "migration_stalled"),
            ("refusal_code", None),
            ("stage", "install_and_boot_source"),
        ):
            with self.subTest(key=key, value=value):
                diagnostic = refusal()
                diagnostic["failure"][key] = value
                self.assertRed(diagnostic)

    def test_a_candidate_that_never_reached_ready_stays_red(self):
        diagnostic = refusal()
        for sample in candidate_samples(diagnostic):
            if sample.get("bootstrap", {}).get("phase") == "ready":
                sample["bootstrap"]["phase"] = "api"
        self.assertRed(diagnostic)

    def test_a_candidate_app_that_restarted_exited_or_was_killed_stays_red(self):
        for field, value in (
            ("restart_count", 1),
            ("exit_code", 137),
            ("oom_killed", True),
            ("status", "exited"),
            ("status", "restarting"),
            ("health", "healthy"),
            ("health", "unhealthy"),
        ):
            with self.subTest(field=field, value=value):
                diagnostic = refusal()
                candidate_samples(diagnostic)[-1]["containers"]["app"][field] = value
                self.assertRed(diagnostic)

    def test_a_database_that_was_not_healthy_under_the_candidate_stays_red(self):
        for service in ("postgres", "clickhouse"):
            for field, value in (
                ("health", "unhealthy"),
                ("restart_count", 2),
                ("status", "exited"),
            ):
                with self.subTest(service=service, field=field):
                    diagnostic = refusal()
                    candidate_samples(diagnostic)[0]["containers"][service][field] = (
                        value
                    )
                    self.assertRed(diagnostic)

    def test_a_candidate_sample_missing_a_container_stays_red(self):
        for service in ("app", "postgres", "clickhouse"):
            with self.subTest(service=service):
                diagnostic = refusal()
                del candidate_samples(diagnostic)[2]["containers"][service]
                self.assertRed(diagnostic)

    def test_an_unfinished_restore_stays_red(self):
        for key, value in (
            ("phase", "restoring"),
            ("direction", "forward_pending"),
            ("sealed", False),
            ("pending_operation", "volume_restore"),
        ):
            with self.subTest(key=key):
                diagnostic = refusal()
                product(diagnostic)["backup_checkpoint"][key] = value
                self.assertRed(diagnostic)

    def test_a_source_not_back_healthy_stays_red(self):
        for service in ("app", "postgres", "clickhouse"):
            for change in (
                lambda row: row.update(HealthStatus="starting"),
                lambda row: row.update(RestartCount=1),
                lambda row: row["State"].update(Status="exited"),
            ):
                with self.subTest(service=service):
                    diagnostic = refusal()
                    change(product(diagnostic)["stack_inspect"][service])
                    self.assertRed(diagnostic)
        diagnostic = refusal()
        for row in product(diagnostic)["resources"][-1]["containers"].values():
            row["health"] = "starting"
        self.assertRed(diagnostic)

    def test_samples_that_do_not_end_on_the_restored_containers_stay_red(self):
        diagnostic = refusal()
        restored = product(diagnostic)["resources"][-1]
        product(diagnostic)["resources"].remove(restored)
        self.assertRed(diagnostic)
        diagnostic = refusal()
        product(diagnostic)["stack_inspect"]["app"]["Id"] = "f" * 64
        self.assertRed(diagnostic)

    def test_without_a_separate_candidate_window_it_stays_red(self):
        diagnostic = refusal()
        resources = product(diagnostic)["resources"]
        product(diagnostic)["resources"] = [
            r for r in resources if r not in candidate_samples(diagnostic)
        ]
        self.assertRed(diagnostic)
        # Candidate samples cut off by the 128-sample cap: no source group first.
        diagnostic = refusal()
        resources = product(diagnostic)["resources"]
        first = {row["ID"] for row in resources[0]["stats"]}
        product(diagnostic)["resources"] = [
            r for r in resources if {row["ID"] for row in r["stats"]} != first
        ]
        self.assertRed(diagnostic)

    def test_a_shape_it_cannot_read_stays_red(self):
        for change in (
            lambda d: d.clear(),
            lambda d: d.pop("product"),
            lambda d: product(d).pop("resources"),
            lambda d: product(d).update(resources=[]),
            lambda d: product(d)["resources"][3].pop("stats"),
            lambda d: product(d)["resources"][3].update(stats=[]),
            lambda d: product(d)["resources"][3].update(containers=[]),
            lambda d: product(d).pop("stack_inspect"),
            lambda d: product(d).pop("backup_checkpoint"),
            lambda d: d["failure"].update(refusal_code=["readiness_failed"]),
        ):
            with self.subTest(change=change):
                diagnostic = refusal()
                change(diagnostic)
                self.assertRed(diagnostic)
        for value in (None, [], "readiness_failed", 7):
            self.assertRed(value)

    def test_a_candidate_that_left_ready_stays_red(self):
        # A crash after "ready" shows as a later sample that no longer reads it.
        for index in (-1, -5):
            for change in (
                lambda sample: sample["bootstrap"].update(phase="api"),
                lambda sample: sample["bootstrap"].update(phase="retrying"),
                lambda sample: sample["bootstrap"].update(phase="failed"),
                lambda sample: sample.pop("bootstrap"),
                lambda sample: sample.update(bootstrap=None),
            ):
                with self.subTest(index=index, change=change):
                    diagnostic = refusal()
                    change(candidate_samples(diagnostic)[index])
                    self.assertRed(diagnostic)

    def cut_candidate(self, keep):
        """The refusal with only the first `keep` candidate samples."""
        diagnostic = refusal()
        dropped = candidate_samples(diagnostic)[keep:]
        product(diagnostic)["resources"] = [
            r for r in product(diagnostic)["resources"] if r not in dropped
        ]
        return diagnostic

    def test_a_candidate_watched_for_less_than_the_readiness_wait_stays_red(self):
        # The producer's readiness wait is 600 s (restore_policy); less two
        # sample gaps of 45 s, the candidate's samples from the first
        # post-migration one (api, 7462.2) must span 510 s. A leg cut short
        # after one "ready" sample, or a crash between two samples, is red.
        self.assertRed(self.cut_candidate(6))  # 7462.2..7504.6, one ready
        self.assertRed(self.cut_candidate(17))  # 7462.2..7937.7, 475.5 s
        self.assertTrue(acceptance.manual_by_design(self.cut_candidate(18)))  # 516.0 s

    def test_the_span_follows_the_producers_readiness_wait(self):
        from dataclasses import replace

        from scripts import update_rehearsal_milestone as milestone

        policy = milestone.restore_policy()
        self.assertEqual(policy.wait_timeout_seconds, 600)
        # The observed refusal spans 555 s: named under a 600 s wait, red
        # under a 700 s one, and red when the wait cannot be read.
        for wait, named in (
            (600, True),
            (645, True),  # exactly 555 s: the boundary is named
            (650, False),
            (700, False),
        ):
            with self.subTest(wait=wait), patch.object(
                milestone,
                "restore_policy",
                return_value=replace(policy, wait_timeout_seconds=wait),
            ):
                self.assertIs(acceptance.manual_by_design(refusal()), named)
        for broken in (
            {"side_effect": ImportError("no producer")},
            {"return_value": SimpleNamespace(wait_timeout_seconds=None)},
            {"return_value": SimpleNamespace(wait_timeout_seconds=True)},
            {"return_value": SimpleNamespace()},
            # A wait no longer than two sample gaps would ask for no span.
            {"return_value": replace(policy, wait_timeout_seconds=90)},
            {"return_value": replace(policy, wait_timeout_seconds=60)},
        ):
            with self.subTest(broken=broken), patch.object(
                milestone, "restore_policy", **broken
            ):
                self.assertRed(refusal())

    def test_boot_phases_before_api_do_not_count_toward_the_wait(self):
        # The readiness wait starts at api or ready (deploy/update/readiness.py);
        # until then the candidate is still migrating. Long clickhouse,
        # schedules or cdc phases then a crash soon after "ready" stay red.
        for phase in ("clickhouse", "schedules", "cdc"):
            with self.subTest(phase=phase):
                diagnostic = refusal()
                candidate = candidate_samples(diagnostic)
                for sample in candidate[:16]:  # 7309.9..7898.1
                    sample["bootstrap"]["phase"] = phase
                candidate[16]["bootstrap"]["phase"] = "api"  # 7937.7
                for sample in candidate[17:]:  # ready, to 8017.2: 79.5 s in all
                    sample["bootstrap"]["phase"] = "ready"
                self.assertRed(diagnostic)

    def test_samples_out_of_time_order_stay_red(self):
        for value in (
            float("nan"),
            float("inf"),
            None,
            True,
            "7600.0",
            7000.0,  # before the sample ahead of it
        ):
            with self.subTest(value=value):
                diagnostic = refusal()
                candidate_samples(diagnostic)[8]["monotonic"] = value
                self.assertRed(diagnostic)
        diagnostic = refusal()
        product(diagnostic)["resources"][-1]["monotonic"] = 8000.0
        self.assertRed(diagnostic)

    def test_a_fourth_set_of_containers_stays_red(self):
        # Another set of containers before the source or before the candidate.
        for at, copied in ((0, 0), (5, 4)):
            with self.subTest(at=at):
                diagnostic = refusal()
                resources = product(diagnostic)["resources"]
                extra = copy.deepcopy(resources[copied])
                for n, row in enumerate(extra["stats"]):
                    row["ID"] = f"abc{n}" * 4
                resources.insert(at, extra)
                self.assertRed(diagnostic)

    def test_restored_containers_must_be_three_distinct_ids(self):
        # Two services naming one container, two short IDs that both prefix it.
        diagnostic = refusal()
        inspect = product(diagnostic)["stack_inspect"]
        shared, old = inspect["app"]["Id"], inspect["postgres"]["Id"]
        inspect["postgres"]["Id"] = shared
        for row in product(diagnostic)["resources"][-1]["stats"]:
            if old.startswith(row["ID"]):
                row["ID"] = shared[:13]
        self.assertRed(diagnostic)

    def test_restored_counts_that_are_not_integers_stay_red(self):
        for field, value in (
            ("RestartCount", False),
            ("RestartCount", 0.0),
            ("ExitCode", False),
            ("ExitCode", 0.0),
        ):
            with self.subTest(field=field, value=value):
                diagnostic = refusal()
                row = product(diagnostic)["stack_inspect"]["clickhouse"]
                (row if field == "RestartCount" else row["State"])[field] = value
                self.assertRed(diagnostic)

    def test_a_failed_assertion_or_other_suite_states_stay_red(self):
        for change in (
            lambda f: f.update(failed_assertion="target_readiness"),
            lambda f: f.update(failed_assertion=""),
            lambda f: f.pop("failed_assertion"),
            lambda f: f["suites"].update(source_snapshot="failed"),
            lambda f: f["suites"].update(migration_forward="passed"),
            lambda f: f["suites"].update(target_readiness="incomplete"),
            lambda f: f["suites"].pop("backup_integrity"),
            lambda f: f["suites"].update(extra_suite="unrun"),
            lambda f: f.update(suites=None),
            lambda f: f.pop("suites"),
        ):
            with self.subTest(change=change):
                diagnostic = refusal()
                change(diagnostic["failure"])
                self.assertRed(diagnostic)


SOURCE_SHA = "0123456789abcdef0123456789abcdef01234567"


class ReleaseFileTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(dir=Path.home())
        self.addCleanup(directory.cleanup)
        self.driver = acceptance.NativeAcceptance(Path(directory.name))

    def read(self, sha, **command):
        with patch.object(self.driver, "command", **command) as git:
            return self.driver.release_file(sha, acceptance.OBJECT_STORE_CONF), git

    def test_a_release_file_is_read_from_its_commit(self):
        text, git = self.read(SOURCE_SHA, return_value=MINIO_CONF.encode())
        self.assertEqual(text, MINIO_CONF)
        git.assert_called_once_with(
            ["git", "show", SOURCE_SHA + ":deploy/standalone/supervisord.conf"]
        )

    def test_only_a_full_commit_id_reaches_git(self):
        for sha in (None, "", "abc123", SOURCE_SHA.upper(), SOURCE_SHA + "0",
                    "-" + SOURCE_SHA[1:], "HEAD", 7, [SOURCE_SHA]):
            with self.subTest(sha=sha):
                text, git = self.read(sha, return_value=b"x")
                self.assertIsNone(text)
                git.assert_not_called()

    def test_a_file_git_cannot_give_is_none(self):
        for command in (
            {"side_effect": RuntimeError("git show failed")},
            {"side_effect": subprocess.TimeoutExpired(["git"], 1)},
            {"side_effect": FileNotFoundError("git")},
            {"side_effect": OSError("io")},
            {"return_value": b"\xff\xfe"},
        ):
            with self.subTest(command=command):
                text, _ = self.read(SOURCE_SHA, **command)
                self.assertIsNone(text)


class CrossingWiringTests(unittest.TestCase):
    """run_tests takes the switch from the source release and this checkout."""

    def run_leg(self, mode, source_conf, root=None):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver = acceptance.NativeAcceptance(Path(temp))

            def published(version, registry):
                return {"version": version, "source_sha": SOURCE_SHA}, Path(temp)

            mocks = {}
            with ExitStack() as stack:
                for target, name, value in (
                    (acceptance, "get_json", {"return_value": {"tag_name": "v1.68.0"}}),
                    (driver, "images_published", {"return_value": True}),
                    (driver, "published", {"side_effect": published}),
                    (driver, "build_pr", {"return_value": {"version": "v1.68.1"}}),
                    (driver, "release_file", {"return_value": source_conf}),
                    (
                        acceptance.subprocess,
                        "run",
                        {"return_value": subprocess.CompletedProcess([], 1)},
                    ),
                    (acceptance, "report_qualification_refusal", {"return_value": 1}),
                ):
                    mocks[name] = stack.enter_context(patch.object(target, name, **value))
                stack.enter_context(patch.dict(os.environ, {"GITHUB_RUN_ID": "123"}))
                if root is not None:
                    stack.enter_context(patch.object(acceptance, "ROOT", root))
                self.assertEqual(driver.run_tests(mode, object()), 1)
        report = mocks["report_qualification_refusal"]
        report.assert_called_once()
        return mocks["release_file"], report.call_args.kwargs["crossing"]

    def test_an_upgrade_from_minio_to_this_checkout_holds_the_switch(self):
        read, crossing = self.run_leg("upgrade", MINIO_CONF)
        read.assert_called_once_with(SOURCE_SHA, "deploy/standalone/supervisord.conf")
        self.assertIs(crossing, True)

    def test_an_upgrade_from_a_source_without_minio_does_not(self):
        for source in (LAUNCHER_CONF, None):
            with self.subTest(source=source):
                _, crossing = self.run_leg("upgrade", source)
                self.assertIs(crossing, False)

    def test_the_three_release_run_never_reads_a_release_file(self):
        read, crossing = self.run_leg("a-b-c", MINIO_CONF)
        read.assert_not_called()
        self.assertIs(crossing, False)

    def test_an_unreadable_candidate_file_leaves_the_switch_off(self):
        for content in (None, b"[program:objects]\ncommand=\xff\n"):
            with self.subTest(content=content), tempfile.TemporaryDirectory() as root:
                if content is not None:
                    conf = Path(root) / acceptance.OBJECT_STORE_CONF
                    conf.parent.mkdir(parents=True)
                    conf.write_bytes(content)
                _, crossing = self.run_leg("upgrade", MINIO_CONF, root=Path(root))
                self.assertIs(crossing, False)


TRAJECTDB_COMPOSE = "services:\n  app:\n    image: fixture\n  trajectdb:\n    image: fixture\n"
CLICKHOUSE_COMPOSE = TRAJECTDB_COMPOSE.replace("trajectdb", "clickhouse")
CROSSING_FAILURE = Path(__file__).with_name("fixtures") / "trajectdb-crossing-refusal.json"


class TrajectDBCrossingTests(unittest.TestCase):
    """A leg that would start from a ClickHouse release ends at once, red and named."""

    def test_service_names_are_read_from_our_compose_files_alone(self):
        services = acceptance.compose_services((ROOT / "docker-compose.yml").read_text())
        self.assertLessEqual({"app", "postgres", "trajectdb", "trajectdb-pg-mirror"}, services)
        self.assertNotIn("clickhouse", services)
        for text, expected in (
            (CLICKHOUSE_COMPOSE, {"app", "clickhouse"}),
            ("x-a:\n  clickhouse: 1\nservices: # ours\n  app: # one\n    b:\n\n# c\n  db.1:\nvolumes:\n  v:\n", {"app", "db.1"}),
            ("volumes:\n  clickhouse:\n", set()),
            ("", set()),
            (None, set()),
        ):
            with self.subTest(text=text):
                self.assertEqual(acceptance.compose_services(text), expected)

    def test_only_clickhouse_to_trajectdb_crosses(self):
        for source, candidate, crosses in (
            (CLICKHOUSE_COMPOSE, TRAJECTDB_COMPOSE, True),
            (TRAJECTDB_COMPOSE, TRAJECTDB_COMPOSE, False),
            (CLICKHOUSE_COMPOSE, CLICKHOUSE_COMPOSE, False),
            (None, TRAJECTDB_COMPOSE, False),
            (CLICKHOUSE_COMPOSE, None, False),
        ):
            with self.subTest(source=source, candidate=candidate):
                self.assertIs(acceptance.trajectdb_crossing(source, candidate), crosses)

    def run_crossing(self, mode, source_compose):
        """The real run_tests up to the crossing; what would start afterwards is recorded."""
        with tempfile.TemporaryDirectory(dir=Path.home()) as directory:
            out, source = Path(directory) / "out", Path(directory) / "source"
            out.mkdir(), source.mkdir()
            (source / "docker-compose.yml").write_text(source_compose)
            driver = acceptance.NativeAcceptance(out)
            stdout = FlushedOutput()
            with ExitStack() as stack:
                stack.enter_context(redirect_stdout(stdout))
                stack.enter_context(patch.object(acceptance, "get_json", return_value={"tag_name": "v1.68.0"}))
                stack.enter_context(patch.object(driver, "images_published", return_value=True))
                published = stack.enter_context(patch.object(
                    driver, "published", side_effect=lambda version, registry: ({"source_sha": SOURCE_SHA}, source)))
                stack.enter_context(patch.object(driver, "release_file", return_value=None))
                stack.enter_context(patch.dict(os.environ, {"GITHUB_RUN_ID": "123"}))
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
                build = stack.enter_context(patch.object(driver, "build_pr", return_value={"version": "v1.68.1"}))
                run = stack.enter_context(patch.object(
                    acceptance.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)))
                status = driver.run_tests(mode, object())
            failure = out / "failure.json"
            return (status, json.loads(failure.read_bytes()) if failure.exists() else None, stdout,
                    published.call_count, build.called, run.called)

    def test_a_clickhouse_source_ends_both_modes_before_any_build_or_install(self):
        for mode, version in (("upgrade", "v1.68.0"), ("a-b-c", "v1.53.0")):
            with self.subTest(mode=mode):
                status, failure, stdout, published, built, started = self.run_crossing(mode, CLICKHOUSE_COMPOSE)
                self.assertIsInstance(status, acceptance.ManualByDesign)
                self.assertEqual(status, 1)  # never a pass
                self.assertEqual((published, built, started), (1, False, False))
                self.assertEqual(failure, dict(json.loads(CROSSING_FAILURE.read_bytes()), source_version=version))
                self.assertTrue(stdout.flushed)
                text = stdout.getvalue()
                self.assertTrue(text.startswith(
                    "::warning title=Manual by design (expected while the source runs ClickHouse)::" + version))
                self.assertEqual(text.count("\n"), 1)
                for words in ("docs/MIGRATION_TRAJECTDB.md", "futureagi-migrate-to-trajectdb", "red by design"):
                    self.assertIn(words, text)

    def test_a_trajectdb_source_runs_the_ordinary_legs(self):
        for mode, count in (("upgrade", 1), ("a-b-c", 3)):
            with self.subTest(mode=mode):
                status, failure, stdout, published, _, started = self.run_crossing(mode, TRAJECTDB_COMPOSE)
                self.assertNotIsInstance(status, acceptance.ManualByDesign)
                self.assertEqual((published, started), (count, True))
                self.assertIsNone(failure)
                self.assertNotIn("Manual by design", stdout.getvalue())

    def test_the_summary_names_this_crossing_and_claims_no_acceptance(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as directory:
            out = Path(directory) / "out"
            crossing = acceptance.ManualByDesign(1, guide=acceptance.GUIDE, crossing=acceptance.CROSSING)
            with patch.object(acceptance, "native_ci", return_value=True), \
                 patch.object(acceptance.NativeAcceptance, "command", return_value=b"x86_64"), \
                 patch.object(acceptance.NativeAcceptance, "cron_environment_probe"), \
                 patch.object(acceptance, "OCIRegistry"), \
                 patch.object(acceptance.NativeAcceptance, "run_tests", return_value=crossing):
                code = acceptance.main(["--mode", "upgrade", "--out", str(out)])
            summary = json.loads((out / "summary.json").read_bytes())
        self.assertEqual((type(code), code), (int, 1))
        self.assertEqual(summary, dict(schema_version=1, mode="upgrade", status="manual_by_design",
            product_acceptance_passed=False, phase_1_complete=False, automatic_case_ran=False,
            guide="docs/MIGRATION_TRAJECTDB.md", crossing="trajectdb_crossing"))

    def test_the_distributed_trials_stop_before_the_first_install(self):
        script = (ROOT / "deploy/tests/update_e2e/distributed_trials_upgrade.sh").read_text()
        guard, install = script.index("Manual by design (expected while the source runs ClickHouse)"), script.index("./bin/install")
        self.assertLess(guard, install)
        self.assertIn("exit 1", script[guard:install])
        # The harness for the Distributed files: the same two service names decide, from the two commits.
        stores = re.search(r"^stores\(\).*$", script, re.M)[0]
        condition = re.search(r"^if \[\[ \$from .*$", script, re.M)[0]
        for source, target, crosses in ((CLICKHOUSE_COMPOSE, TRAJECTDB_COMPOSE, True),
                                        (TRAJECTDB_COMPOSE, TRAJECTDB_COMPOSE, False),
                                        (CLICKHOUSE_COMPOSE, CLICKHOUSE_COMPOSE, False)):
            with self.subTest(source=source, target=target), tempfile.TemporaryDirectory() as directory:
                fake = Path(directory) / "git"
                fake.write_text('#!/bin/sh\ncat "$FILES/${2%%:*}"\n')
                fake.chmod(0o755)
                (Path(directory) / "source").write_text(source)
                (Path(directory) / "head").write_text(target)
                done = subprocess.run(["bash", "-euo", "pipefail", "-c",
                    stores + "\nfrom=$(stores source) to=$(stores head)\n" + condition + " echo crosses; fi"],
                    env={"PATH": directory + ":/usr/bin:/bin", "FILES": directory}, capture_output=True, text=True, timeout=30)
                self.assertEqual((done.returncode, done.stdout.strip()), (0, "crosses" if crosses else ""), done.stderr)


def write_refusal(out, diagnostic):
    path = (
        out
        / "acceptance"
        / "fagi-upd-e2e-real-publisher-0123"
        / "v1.68.1"
        / "qualification"
        / "diagnostics.json"
    )
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(diagnostic))


class FlushedOutput(io.StringIO):
    """stdout that records whether it was flushed after the last write."""

    flushed = True

    def write(self, text):
        self.flushed = False
        return super().write(text)

    def flush(self):
        self.flushed = True
        super().flush()


class RefusalOutcomeTests(unittest.TestCase):
    def report(self, diagnostic, crossing, returncode=1, step_summary=None):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            write_refusal(out, diagnostic)
            stdout, stderr = FlushedOutput(), io.StringIO()
            environment = {} if step_summary is None else {
                "GITHUB_STEP_SUMMARY": str(step_summary)
            }
            with redirect_stdout(stdout), redirect_stderr(stderr), patch.dict(
                os.environ, environment
            ):
                if step_summary is None:
                    os.environ.pop("GITHUB_STEP_SUMMARY", None)
                status = acceptance.report_qualification_refusal(
                    out, returncode, crossing=crossing
                )
            self.assertTrue(stdout.flushed)
            return (
                status,
                json.loads((out / "failure.json").read_text()),
                stdout.getvalue(),
                stderr.getvalue(),
            )

    def test_while_the_switch_holds_the_observed_refusal_is_named(self):
        status, failure, stdout, stderr = self.report(refusal(), crossing=True)
        # Red with the refusal's own code, never 0 and never the name itself.
        self.assertEqual(status, 1)
        self.assertIsInstance(status, acceptance.ManualByDesign)
        self.assertEqual(failure["status"], "manual_by_design")
        self.assertEqual(failure["reason"], "readiness_failed")
        self.assertIs(failure["qualification_evidence"], False)
        self.assertIs(failure["automatic_case_ran"], False)
        self.assertEqual(failure["guide"], "INSTALLATION.md \u203a Upgrading")
        self.assertEqual(
            failure["hidden_probes"], ["api", "collector", "gateway", "ui"]
        )
        # A workflow command on stdout, flushed, titled as the driver's others are.
        self.assertTrue(
            stdout.startswith(
                "::warning title=Manual by design (expected while the source "
                "bundles MinIO)::"
            )
        )
        self.assertEqual(stdout.count("\n"), 1)
        self.assertIn("INSTALLATION.md \u203a Upgrading", stdout)
        self.assertIn("api, collector, gateway, ui", stdout)
        self.assertIn("did not run", stdout)
        self.assertEqual(stderr, "")

    def test_any_refusal_code_is_kept(self):
        status, _, _, _ = self.report(refusal(), crossing=True, returncode=3)
        self.assertEqual(status, 3)
        self.assertIsInstance(status, acceptance.ManualByDesign)

    def test_the_named_refusal_is_added_to_the_job_summary(self):
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "step-summary.md"
            summary.write_text("earlier step\n")
            self.report(refusal(), crossing=True, step_summary=summary)
            text = summary.read_text()
        self.assertTrue(text.startswith("earlier step\n"))
        for words in (
            "manual by design",
            "expected while the source bundles MinIO",
            "INSTALLATION.md \u203a Upgrading",
            "api, collector, gateway, ui",
            "did not run",
        ):
            self.assertIn(words, text)

    def test_a_job_summary_it_cannot_write_changes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            status, failure, _, _ = self.report(
                refusal(), crossing=True, step_summary=Path(directory)
            )
        self.assertEqual((status, failure["status"]), (1, "manual_by_design"))

    def test_without_the_switch_the_same_refusal_stays_red(self):
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory) / "step-summary.md"
            status, failure, stdout, stderr = self.report(
                refusal(), crossing=False, step_summary=summary
            )
            self.assertFalse(summary.exists())
        self.assertEqual(status, 1)
        self.assertNotIsInstance(status, acceptance.ManualByDesign)
        self.assertEqual(failure["status"], "failed")
        self.assertNotIn("guide", failure)
        self.assertIn("refused by qualification: readiness_failed", stderr)
        self.assertNotIn("::warning", stdout + stderr)

    def test_with_the_switch_any_other_refusal_stays_red(self):
        diagnostic = refusal()
        diagnostic["failure"]["refusal_code"] = "migration_stalled"
        status, failure, stdout, stderr = self.report(
            diagnostic, crossing=True, returncode=3
        )
        self.assertEqual(status, 3)
        self.assertNotIsInstance(status, acceptance.ManualByDesign)
        self.assertEqual(failure["status"], "failed")
        self.assertIn("refused by qualification: migration_stalled", stderr)
        self.assertNotIn("::warning", stdout + stderr)


class ProofStepTests(unittest.TestCase):
    """A red leg never records or retains a proof (green today; a pin)."""

    def test_the_upgrade_legs_proof_steps_run_only_on_success(self):
        text = (ROOT / ".github/workflows/update-ci.yml").read_text()
        job = text.split("\n  automatic-upgrade:\n", 1)[1]
        job = re.split(r"\n  [a-z][a-z0-9-]*:\n", job, maxsplit=1)[0]
        self.assertNotIn("continue-on-error", job)
        steps = {}
        for step in job.split("\n      - ")[1:]:
            name = re.match(r"name: (.+)", step)
            if name:
                steps[name[1].strip()] = step
        acceptance_step = next(
            name for name, step in steps.items()
            if "deploy/tests/update_e2e/acceptance.py --mode upgrade" in step
        )
        names = list(steps)
        for proof in ("Record the rehearsal this run proved", "Retain the proof marker"):
            with self.subTest(proof=proof):
                self.assertGreater(names.index(proof), names.index(acceptance_step))
                conditions = re.findall(r"\n        if: (.+)", steps[proof])
                self.assertEqual(conditions, ["success()"])


class SummaryTests(unittest.TestCase):
    def summary(self, status):
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory) / "out"
            with ExitStack() as stack:
                for target, name, value in (
                    (acceptance, "native_ci", {"return_value": True}),
                    (acceptance, "home_path", {"side_effect": Path}),
                    (
                        acceptance.NativeAcceptance,
                        "command",
                        {"return_value": b"x86_64\n"},
                    ),
                    (acceptance.NativeAcceptance, "cron_environment_probe", {}),
                    (acceptance, "OCIRegistry", {}),
                    (
                        acceptance.NativeAcceptance,
                        "run_tests",
                        {"return_value": status},
                    ),
                ):
                    stack.enter_context(patch.object(target, name, **value))
                rc = acceptance.main(
                    ["--mode", "upgrade", "--scenario", "forward", "--out", str(out)]
                )
            return rc, json.loads((out / "summary.json").read_text())

    def named(self, returncode):
        """What the leg's run_tests returns for the observed refusal."""
        with tempfile.TemporaryDirectory() as directory:
            out = Path(directory)
            write_refusal(out, refusal())
            with redirect_stdout(io.StringIO()), patch.dict(os.environ, {}):
                os.environ.pop("GITHUB_STEP_SUMMARY", None)
                return acceptance.report_qualification_refusal(
                    out, returncode, crossing=True
                )

    def test_manual_by_design_exits_with_the_refusals_code(self):
        # Red, so the job's proof steps (if: success()) never run for it.
        for returncode in (1, 3):
            with self.subTest(returncode=returncode):
                rc, summary = self.summary(self.named(returncode))
                self.assertIs(type(rc), int)
                self.assertEqual(rc, returncode)
                self.assertEqual(summary["status"], "manual_by_design")
                self.assertIs(summary["product_acceptance_passed"], False)

    def test_manual_by_design_is_its_own_outcome_never_a_pass(self):
        rc, summary = self.summary(self.named(1))
        self.assertNotEqual(rc, 0)
        self.assertEqual(summary["status"], "manual_by_design")
        self.assertIs(summary["product_acceptance_passed"], False)
        self.assertEqual(summary["guide"], "INSTALLATION.md \u203a Upgrading")
        self.assertIs(summary["automatic_case_ran"], False)
        self.assertEqual(
            summary["hidden_probes"], ["api", "collector", "gateway", "ui"]
        )

    def test_a_pass_and_a_failure_keep_their_summaries(self):
        rc, summary = self.summary(0)
        self.assertEqual(
            (rc, summary["status"], summary["product_acceptance_passed"]),
            (0, "passed", True),
        )
        self.assertNotIn("guide", summary)
        rc, summary = self.summary(1)
        self.assertEqual(
            (rc, summary["status"], summary["product_acceptance_passed"]),
            (1, "failed", False),
        )
        self.assertNotIn("guide", summary)


if __name__ == '__main__':
    unittest.main()
