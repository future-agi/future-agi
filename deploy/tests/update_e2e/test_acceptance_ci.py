"""Daemon-free acceptance plumbing; never product compatibility evidence."""
from contextlib import redirect_stdout
import copy
from datetime import datetime, timedelta, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT=Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0,str(ROOT))
from deploy.tests.update_e2e import acceptance, backup_ci, harness, real_automatic
from deploy.tests.update_e2e.oci_registry import DockerHubMirror, MIRROR_HOST, OCIRegistry, REGISTRY_IMAGE
from deploy.update.manifest import COMPONENT_REPOSITORIES, COMPONENT_TAG_SUFFIX, parse_image_ref, validate_manifest


# Shape of `docker buildx inspect <name>` for setup-buildx-action's builder.
BUILDER_INSPECTION=(b'Name:          builder-unit\nDriver:        docker-container\n'
    b'Last Activity: 2026-10-29 22:26:10 +0000 UTC\n\nNodes:\nName:      builder-unit0\n'
    b'Endpoint:  colima-fagi-update\nStatus:    running\nBuildkit:  v0.25.1\nPlatforms: linux/amd64\n')


class AcceptancePlanTests(unittest.TestCase):
    def test_native_jobs_use_the_real_compose_plugin_without_a_context_override_wrapper(self):
        from deploy.tests.test_update_release_static import load
        workflow = load(ROOT/'.github/workflows/update-ci.yml')
        jobs = [job for job in workflow['jobs'].values() if job.get('name','').startswith('Real ')]
        self.assertEqual(len(jobs), 2)
        for job in jobs:
            setup = next(step['run'] for step in job['steps']
                         if 'fagi-upd-e2e-real-tools.' in step.get('run',''))
            self.assertIn('.ClientInfo.Plugins', setup)
            self.assertIn('[[ -n $plugin && -f $plugin && -x $plugin ]] || exit 1', setup)
            self.assertIn('ln -s "$plugin" "$dir/docker-compose"', setup)
            self.assertNotIn('exec docker --context', setup)

    def test_both_plans_are_isolated_daemon_free_CLI(self):
        for mode in ('upgrade','a-b-c'):
            with self.subTest(mode=mode):
                result=subprocess.run([sys.executable,'-I',str(Path(acceptance.__file__)),'--mode',mode,'--plan'],
                    capture_output=True,text=True,timeout=30)
                self.assertEqual(result.returncode,0,result.stderr)
                plan=json.loads(result.stdout)
                self.assertTrue(plan['fail_closed'])
                self.assertFalse(plan['product_qualification'])
                self.assertEqual(plan['context'],'colima-fagi-update')
                self.assertIn('qualify',' '.join(plan['qualification']))
                self.assertIn('package',' '.join(plan['qualification']))
        self.assertEqual(acceptance.plan('a-b-c')['versions'],['v1.53.0','v1.54.0','v1.55.0'])
        self.assertEqual(len(acceptance.plan('upgrade')['builds']),5)

    def test_PR_build_returns_complete_uncertified_candidate_with_real_identity_checks(self):
        from deploy.tests.test_update_automatic_release import default_v2, versioned
        previous=versioned(default_v2(),'v1.55.0')
        original=copy.deepcopy(previous)
        sha='a'*40
        def digest(repo):
            return 'sha256:'+hashlib.sha256(repo.encode()).hexdigest()
        def execute(args,**kwargs):
            args=list(map(str,args))
            if args[:2] == ['git','rev-parse']:
                return (sha+'\n').encode()
            if 'info' in args:
                return json.dumps(['http://'+MIRROR_HOST+'/']).encode()
            if args[3:5] == ['buildx','inspect']:
                return BUILDER_INSPECTION
            if 'inspect' in args:
                rows=[]
                for ref in args[5:]:
                    parsed=parse_image_ref(ref)
                    rows.append(dict(Id='image-'+parsed.repository,Os='linux',Architecture='amd64',
                        RepoDigests=[parsed.name+'@'+digest(parsed.repository)]))
                return json.dumps(rows).encode()
            return b''
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver=acceptance.NativeAcceptance(Path(temp))
            transport=object()
            chart=dict(chart='oci://localhost:12345/futureagi/acceptance-chart-v1-55-1',
                       version='1.55.1',digest='sha256:'+'e'*64)
            with patch.object(driver,'command',side_effect=execute) as command, \
                 patch.object(DockerHubMirror,'publish',side_effect=lambda repo,*args:digest(repo)) as publish, \
                 patch.object(driver,'historical_chart',return_value=chart) as package_chart, \
                 patch.dict(os.environ,{'GITHUB_RUN_ID':'123','GITHUB_RUN_ATTEMPT':'2',
                                        'FAGI_UPDATE_E2E_BUILDER':'builder-unit'}):
                candidate=driver.build_pr(previous,transport)
            self.assertEqual(validate_manifest(candidate),candidate)
            self.assertEqual(previous,original)
            self.assertEqual(candidate['version'],'v1.55.1')
            self.assertEqual(candidate['source_sha'],sha)
            self.assertFalse(candidate['compatibility']['automatic_apply'])
            self.assertIsNone(candidate['compatibility']['validation'])
            self.assertEqual(candidate['migration'],dict(requires_bootstrap=True,rollback='manual'))
            self.assertEqual(set(candidate['components']),set(COMPONENT_REPOSITORIES))
            built_names={name for name,*_ in acceptance.BUILDS}
            for name,component in candidate['components'].items():
                ref=parse_image_ref(component['image'])
                self.assertEqual(ref.registry,'docker.io')
                self.assertEqual(ref.tag,'v1.55.1'+COMPONENT_TAG_SUFFIX.get(name,''))
                self.assertEqual(ref.repository,COMPONENT_REPOSITORIES[name])
                self.assertEqual(component['platforms'],['linux/amd64'])
                self.assertEqual(component['digest'],digest(ref.repository) if name in built_names
                                 else previous['components'][name]['digest'])
            package_chart.assert_called_once_with('v1.55.1',sha,transport,candidate=True)
            self.assertEqual(publish.call_count,5)
            for call in publish.call_args_list:
                self.assertEqual(call.args[1:3],('v1.55.1','pr-'+sha+'-123-2'))
            calls=[list(map(str,call.args[0])) for call in command.call_args_list]
            builds=[argv for argv in calls if 'buildx' in argv]
            self.assertEqual(builds[0],['docker','--context','colima-fagi-update','buildx','inspect','builder-unit'])
            builds=builds[1:]
            self.assertEqual(len(builds),5)
            for argv in builds:
                self.assertEqual(argv[:7],['docker','--context','colima-fagi-update','buildx','build',
                                           '--builder','builder-unit'])
                self.assertIn('--output',argv)
                self.assertNotIn('--push',argv)
                self.assertNotIn('--load',argv)
                self.assertIn('REVISION='+sha,argv)
            self.assertEqual(builds[-1].count('--build-context'),4)
            self.assertEqual(sum('pull' in argv for argv in calls),15)
            observations=json.loads((Path(temp)/'pr-image-transport.json').read_bytes())
            self.assertEqual(set(observations['images']),built_names)
            self.assertFalse(observations['qualification_evidence'])
            self.assertEqual(json.loads((Path(temp)/'test-candidate-v1.55.1.json').read_bytes()),candidate)
            built=json.loads((Path(temp)/'pr-built-images.json').read_bytes())
            self.assertFalse(built['product_qualified'])
            self.assertEqual(set(built['unchanged_components']),set(COMPONENT_REPOSITORIES)-built_names)

    def test_PR_pull_refuses_retag_only_wrong_repository_digest_arch_or_tag_drift(self):
        image='docker.io/futureagi/standalone:v1.55.1'
        digest='sha256:'+'b'*64
        good=dict(Id='image-id',Os='linux',Architecture='amd64',RepoDigests=['futureagi/standalone@'+digest])
        bad_rows=[dict(good,RepoDigests=[]),dict(good,RepoDigests=['localhost:5000/futureagi/standalone@'+digest]),
            dict(good,RepoDigests=['futureagi/frontend@'+digest]),
            dict(good,RepoDigests=['futureagi/standalone@sha256:'+'c'*64]),dict(good,Architecture='arm64'),
            dict(good,Os='windows'),dict(good,Id='different-tag-id')]
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver=acceptance.NativeAcceptance(Path(temp))
            for bad in bad_rows:
                with self.subTest(bad=bad),patch.object(driver,'command',side_effect=
                        [b'',b'',b'',json.dumps([good,good,bad]).encode()]):
                    with self.assertRaisesRegex(ValueError,'RepoDigest|identity differ'):
                        driver.pull_pr_image(image,digest,'pr-'+'a'*40+'-1-1')
            with patch.object(driver,'command',side_effect=[b'',b'',b'',json.dumps([good]*3).encode()]):
                result=driver.pull_pr_image(image,digest,'pr-'+'a'*40+'-1-1')
                self.assertEqual(result['image_id'],'image-id')

    def test_PR_build_refuses_unconfigured_mirror_before_build_or_upload(self):
        from deploy.tests.test_update_automatic_release import default_v2
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver=acceptance.NativeAcceptance(Path(temp))
            with patch.object(driver,'command',side_effect=[b'a'*40,b'[]']) as command, \
                 patch.object(DockerHubMirror,'publish') as publish, \
                 patch.dict(os.environ,{'GITHUB_RUN_ID':'123','GITHUB_RUN_ATTEMPT':'2'}):
                with self.assertRaisesRegex(ValueError,'mirror is not configured'):
                    driver.build_pr(default_v2(),object())
            self.assertEqual(command.call_count,2)
            publish.assert_not_called()

    def test_PR_build_names_only_a_verified_docker_container_builder_before_any_build(self):
        from deploy.tests.test_update_automatic_release import default_v2
        docker_driver=BUILDER_INSPECTION.replace(b'docker-container',b'docker')
        mirrors=json.dumps(['http://'+MIRROR_HOST+'/']).encode()
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver=acceptance.NativeAcceptance(Path(temp))
            for name,inspection,reason in (('',None,'explicit docker-container'),
                    ('bad name;rm',None,'explicit docker-container'),
                    ('builder-unit',docker_driver,'docker-container Buildx driver'),
                    ('builder-unit',BUILDER_INSPECTION+BUILDER_INSPECTION,'docker-container Buildx driver')):
                outputs=[b'a'*40,mirrors]+([inspection] if inspection is not None else [])
                with self.subTest(name=name,inspection=inspection), \
                     patch.object(driver,'command',side_effect=outputs) as command, \
                     patch.object(DockerHubMirror,'publish') as publish, \
                     patch.dict(os.environ,{'GITHUB_RUN_ID':'123','GITHUB_RUN_ATTEMPT':'2',
                                            'FAGI_UPDATE_E2E_BUILDER':name}):
                    with self.assertRaisesRegex(ValueError,reason):
                        driver.build_pr(default_v2(),object())
                    self.assertEqual(command.call_count,len(outputs))
                    self.assertFalse(any('build' in list(map(str,c.args[0])) for c in command.call_args_list))
                    publish.assert_not_called()

    def test_cron_environment_probe_starts_the_launcher_closure_in_a_cleared_environment(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            tools=Path(temp)/'tools'; tools.mkdir()
            for name in ('docker-compose','docker','cosign'):
                (tools/name).write_text('#!/bin/sh\nexit 0\n'); (tools/name).chmod(0o700)
            driver=acceptance.NativeAcceptance(Path(temp))
            outputs=[b'',b'x86_64\n',b'',b'']
            with patch.dict(os.environ,{'PATH':str(tools)+':/untrusted/ambient'}), \
                 patch.object(driver,'command',side_effect=outputs) as command:
                path=driver.cron_environment_probe()
            self.assertEqual(path,str(tools)+':/usr/bin:/bin:/usr/sbin:/sbin')
            calls=[list(map(str,c.args[0])) for c in command.call_args_list]
            for argv in calls:
                self.assertEqual(argv[:6],['/usr/bin/env','-i','HOME='+str(Path.home()),'PATH='+path,
                                           'PYTHON='+sys.executable,'DOCKER_CONTEXT=colima-fagi-update'])
                self.assertNotIn('untrusted',' '.join(argv))
            self.assertEqual(calls[0][6:],['/bin/bash','--',str(ROOT/'bin/update'),'--help'])
            self.assertEqual([c[6] for c in calls[1:]],['docker','docker-compose','cosign'])
            self.assertEqual(json.loads((Path(temp)/'cron-environment.json').read_bytes())['status'],'passed')
            with patch.dict(os.environ,{'PATH':str(tools)}), \
                 patch.object(driver,'command',side_effect=[b'',b'aarch64\n']):
                with self.assertRaisesRegex(ValueError,'native amd64'):
                    driver.cron_environment_probe()

    def test_PR_build_requires_real_revision_and_run_identity_before_upload(self):
        from deploy.tests.test_update_automatic_release import default_v2
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver=acceptance.NativeAcceptance(Path(temp))
            for revision,env,reason in ((b'not-a-commit',{'GITHUB_RUN_ID':'1','GITHUB_RUN_ATTEMPT':'1'},'source commit'),
                    (b'a'*40,{'GITHUB_RUN_ID':'1','GITHUB_RUN_ATTEMPT':''},'run and attempt identity')):
                with self.subTest(reason=reason),patch.object(driver,'command',return_value=revision) as command, \
                     patch.object(DockerHubMirror,'publish') as publish,patch.dict(os.environ,env):
                    with self.assertRaisesRegex(ValueError,reason):
                        driver.build_pr(default_v2(),object())
                    self.assertEqual(command.call_count,1)
                    publish.assert_not_called()

    def test_PR_build_refuses_prerelease_predecessor_before_any_command(self):
        from deploy.tests.test_update_automatic_release import default_v2, versioned
        previous=versioned(default_v2(),'v1.55.0-rc.1')
        previous['channel']='beta'
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver=acceptance.NativeAcceptance(Path(temp))
            with patch.object(driver,'command') as command:
                with self.assertRaisesRegex(ValueError,'stable predecessor'):
                    driver.build_pr(previous,object())
                command.assert_not_called()

    def test_upgrade_candidate_reaches_test_inputs_instead_of_transport_refusal(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver=acceptance.NativeAcceptance(Path(temp))
            old={'version':'v1.55.0'}
            target={'version':'v1.55.1'}
            with patch.object(acceptance,'get_json',return_value={'tag_name':old['version']}), \
                 patch.object(driver,'images_published',return_value=True), \
                 patch.object(driver,'published',return_value=(old,Path(temp))), \
                 patch.object(driver,'build_pr',return_value=target), \
                 patch.object(acceptance.subprocess,'run',return_value=subprocess.CompletedProcess([],1)), \
                 patch.dict(os.environ,{'GITHUB_RUN_ID':'123'}):
                self.assertEqual(driver.run_tests('upgrade',object()),1)
            inputs=json.loads((Path(temp)/'inputs.json').read_bytes())
            self.assertEqual(inputs['candidates'][target['version']],target)
            self.assertEqual(inputs['versions'],[old['version'],target['version']])
            self.assertEqual(inputs['deployment_dirs'][target['version']],str(ROOT))
            self.assertFalse((Path(temp)/'upgrade-source.json').exists())

    def latest_release(self, minutes_ago, **fields):
        published=datetime.now(timezone.utc)-timedelta(minutes=minutes_ago)
        return dict({'tag_name':'v1.59.1','published_at':published.strftime('%Y-%m-%dT%H:%M:%SZ')},**fields)

    def test_a_release_without_images_yet_is_replaced_by_the_release_before_it(self):
        # v1.59.1 was announced hours before its images existed; every rehearsal in between failed in a minute.
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver=acceptance.NativeAcceptance(Path(temp))
            fetched=[]
            def release(url):
                fetched.append(url)
                return self.latest_release(20) if url.endswith('/latest') else {'tag_name':'v1.59.0'}
            tags=b'v1.9.0\nv1.58.0\nv1.59.0\nv1.59.1-rc.1\nv1.59.1\nv1.60.0\nvnext\n'
            with patch.object(acceptance,'get_json',side_effect=release), \
                 patch.object(driver,'images_published',return_value=False) as images, \
                 patch.object(driver,'command',return_value=tags), \
                 patch.object(driver,'published',return_value=({'version':'v1.59.0'},Path(temp))), \
                 patch.object(driver,'build_pr',return_value={'version':'v1.59.2'}), \
                 patch.object(acceptance.subprocess,'run',return_value=subprocess.CompletedProcess([],1)), \
                 patch.dict(os.environ,{'GITHUB_RUN_ID':'123'}), redirect_stdout(io.StringIO()) as printed:
                self.assertEqual(driver.run_tests('upgrade',object()),1)
            images.assert_called_once_with('v1.59.1')
            self.assertEqual(fetched,[acceptance.RELEASE_API+'latest',acceptance.RELEASE_API+'tags/v1.59.0'])
            self.assertEqual(json.loads((Path(temp)/'inputs.json').read_bytes())['versions'],['v1.59.0','v1.59.2'])
            self.assertEqual(json.loads((Path(temp)/'upgrade-source.json').read_bytes()),
                {'schema_version':1,'latest':'v1.59.1','source':'v1.59.0','reason':'latest_images_not_published'})
            self.assertIn('::warning title=Upgrade source::v1.59.1',printed.getvalue())
            self.assertIn('upgrades from v1.59.0',printed.getvalue())

    def test_a_release_still_without_images_after_the_grace_fails_the_rehearsal(self):
        grace=acceptance.SOURCE_IMAGE_GRACE_SECONDS//60
        cases=((self.latest_release(grace+5),'no published images'),
               (self.latest_release(-5),'no published images'),
               ({'tag_name':'v1.59.1'},'no publication time'),
               ({'tag_name':'v1.59.1','published_at':'yesterday'},'no publication time'),
               ({'tag_name':'v1.59.1','published_at':1795000000},'no publication time'),
               (self.latest_release(20,draft=True),'not stable'),
               (self.latest_release(20,prerelease=True),'not stable'),
               (dict(self.latest_release(20),tag_name='v1.60.0-rc.1'),'not stable'),
               (dict(self.latest_release(20),tag_name='latest'),'invalid version'))
        for metadata,reason in cases:
            with tempfile.TemporaryDirectory(dir=Path.home()) as temp, self.subTest(reason=reason,metadata=metadata):
                driver=acceptance.NativeAcceptance(Path(temp))
                with patch.object(acceptance,'get_json',return_value=metadata), \
                     patch.object(driver,'images_published',return_value=False), \
                     patch.object(driver,'command') as command, patch.object(driver,'published') as published, \
                     patch.dict(os.environ,{'GITHUB_RUN_ID':'123'}):
                    with self.assertRaisesRegex(ValueError,reason):
                        driver.run_tests('upgrade',object())
                command.assert_not_called(); published.assert_not_called()
                self.assertFalse((Path(temp)/'upgrade-source.json').exists())

    def test_the_fallback_source_must_itself_be_a_published_stable_release(self):
        for previous in ({'tag_name':'v1.59.0','draft':True},{'tag_name':'v1.59.0','prerelease':True},{'tag_name':'v1.58.0'}):
            with tempfile.TemporaryDirectory(dir=Path.home()) as temp, self.subTest(previous=previous):
                driver=acceptance.NativeAcceptance(Path(temp))
                with patch.object(acceptance,'get_json',
                                  side_effect=lambda url: self.latest_release(20) if url.endswith('/latest') else previous), \
                     patch.object(driver,'images_published',return_value=False), \
                     patch.object(driver,'command',return_value=b'v1.59.0\nv1.59.1\n'), \
                     patch.object(driver,'published') as published, patch.dict(os.environ,{'GITHUB_RUN_ID':'123'}):
                    with self.assertRaisesRegex(ValueError,'not a published stable release'):
                        driver.run_tests('upgrade',object())
                published.assert_not_called()

    def test_the_release_before_is_chosen_by_version_and_only_from_stable_tags(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver=acceptance.NativeAcceptance(Path(temp))
            with patch.object(driver,'command',return_value=b'v1.9.0\nv1.10.0\nv1.11.0-rc.2\nv1.11.0\nvnext\nv01.2.3\n') as command:
                self.assertEqual(driver.previous_stable_tag('v1.11.0'),'v1.10.0')
                self.assertEqual(driver.previous_stable_tag('v1.10.0'),'v1.9.0')
                with self.assertRaisesRegex(ValueError,'no stable release precedes'):
                    driver.previous_stable_tag('v1.9.0')
            self.assertEqual(command.call_args.args[0],['git','tag','--list','v*'])

    def test_images_are_published_only_when_every_component_resolves(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver=acceptance.NativeAcceptance(Path(temp))
            with patch.object(driver,'registry_digest',return_value='sha256:'+'a'*64) as digest:
                self.assertTrue(driver.images_published('v1.59.1'))
            self.assertEqual(sorted(call.args[0] for call in digest.call_args_list),
                sorted('docker.io/'+repository+':v1.59.1'+COMPONENT_TAG_SUFFIX.get(name,'')
                       for name,repository in COMPONENT_REPOSITORIES.items()))
            failed=RuntimeError('native acceptance prerequisite/command 3 failed')
            # The registry says the image is not there: not published yet.
            for tail in ('no such manifest: docker.io/futureagi/standalone:v1.59.1','manifest unknown: manifest unknown'):
                driver.diagnostics=[{'outcome':'failed','stderr_tail':tail}]
                with patch.object(driver,'registry_digest',side_effect=[None,None,failed]):
                    self.assertFalse(driver.images_published('v1.59.1'))
            # Anything else stays an error, so a rate limit or a bad image set
            # cannot make the rehearsal start from an older release.
            for tail in ('toomanyrequests: You have reached your pull rate limit','dial tcp: i/o timeout',''):
                driver.diagnostics=[{'outcome':'failed','stderr_tail':tail}]
                with patch.object(driver,'registry_digest',side_effect=[None,None,failed]):
                    with self.assertRaises(RuntimeError):
                        driver.images_published('v1.59.1')
            with patch.object(driver,'registry_digest',side_effect=[None,ValueError('registry manifest index is invalid')]):
                with self.assertRaisesRegex(ValueError,'manifest index is invalid'):
                    driver.images_published('v1.59.1')

    def test_dispatch_upgrade_source_selects_that_published_stable_release(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver=acceptance.NativeAcceptance(Path(temp))
            old={'version':'v1.56.1'}
            target={'version':'v1.56.2'}
            fetched=[]
            def release(url):
                fetched.append(url)
                return {'tag_name':'v1.56.1'}
            with patch.object(acceptance,'get_json',side_effect=release), \
                 patch.object(driver,'published',return_value=(old,Path(temp))), \
                 patch.object(driver,'build_pr',return_value=target), \
                 patch.object(acceptance.subprocess,'run',return_value=subprocess.CompletedProcess([],1)), \
                 patch.dict(os.environ,{'GITHUB_RUN_ID':'123',acceptance.UPGRADE_SOURCE_ENV:'v1.56.1'}):
                self.assertEqual(driver.run_tests('upgrade',object()),1)
            self.assertEqual(fetched,[acceptance.RELEASE_API+'tags/v1.56.1'])
            inputs=json.loads((Path(temp)/'inputs.json').read_bytes())
            self.assertEqual(inputs['versions'],['v1.56.1','v1.56.2'])

    def test_dispatch_upgrade_source_must_be_a_published_stable_tag(self):
        cases=(('v1.56',{}),('latest',{}),('v1.56.1-rc1',{}),('v1.56.1',{'tag_name':'v1.56.1','draft':True}),
               ('v1.56.1',{'tag_name':'v1.56.1','prerelease':True}),('v1.56.1',{'tag_name':'v1.57.0'}))
        for source,metadata in cases:
            with tempfile.TemporaryDirectory(dir=Path.home()) as temp, self.subTest(source=source,metadata=metadata):
                driver=acceptance.NativeAcceptance(Path(temp))
                with patch.object(acceptance,'get_json',return_value=metadata), \
                     patch.object(driver,'published') as published, patch.object(driver,'build_pr') as build, \
                     patch.dict(os.environ,{'GITHUB_RUN_ID':'123',acceptance.UPGRADE_SOURCE_ENV:source}):
                    with self.assertRaisesRegex(ValueError,'upgrade source'):
                        driver.run_tests('upgrade',object())
                published.assert_not_called(); build.assert_not_called()

    def test_upgrade_source_input_is_dispatch_only(self):
        workflow=(ROOT/'.github/workflows/update-ci.yml').read_text()
        job=workflow.split('\n  automatic-upgrade:\n',1)[1].split('\n  automatic-a-b-c:\n',1)[0]
        self.assertIn("FAGI_UPDATE_E2E_UPGRADE_SOURCE: ${{ github.event_name == 'workflow_dispatch' && inputs.upgrade_source || '' }}",job)
        self.assertNotIn('UPGRADE_SOURCE',workflow.split('\n  automatic-a-b-c:\n',1)[1])
        self.assertIn('      upgrade_source:\n',workflow.split('\non:\n',1)[1].split('\nconcurrency:',1)[0])

    def test_scenario_selection_unset_runs_both_and_a_leg_runs_its_own(self):
        self.assertEqual(acceptance.SCENARIO_ENV,'FAGI_UPDATE_SCENARIO')
        requested=acceptance.requested_scenarios
        self.assertEqual(requested('upgrade',None),['forward','restore'])
        self.assertEqual(requested('upgrade','forward'),['forward'])
        self.assertEqual(requested('upgrade','restore'),['restore'])
        # An empty value is a mistyped workflow expression, not "unset".
        for value in ('','both','Restore',' restore','forward,restore'):
            with self.subTest(value=value),self.assertRaisesRegex(
                    ValueError,'^FAGI_UPDATE_SCENARIO must be forward or restore$'):
                requested('upgrade',value)
        self.assertIsNone(requested('a-b-c',None))
        for value in ('forward','restore',''):
            with self.subTest(value=value),self.assertRaisesRegex(ValueError,'only to the upgrade mode'):
                requested('a-b-c',value)
        # What the installed-scheduler test then runs from the frozen inputs.
        runs=real_automatic.scenarios_to_run
        self.assertEqual(runs(dict(mode='upgrade')),('forward','restore'))
        self.assertEqual(runs(dict(mode='upgrade',scenarios=['forward','restore'])),('forward','restore'))
        self.assertEqual(runs(dict(mode='upgrade',scenarios=['restore'])),('restore',))
        self.assertEqual(runs(dict(mode='upgrade',scenarios=['forward'])),('forward',))
        self.assertEqual(runs(dict(mode='a-b-c')),('forward',))
        for inputs in (dict(mode='upgrade',scenarios=[]),dict(mode='upgrade',scenarios='restore'),
                       dict(mode='upgrade',scenarios=None),dict(mode='upgrade',scenarios=['sideways']),
                       dict(mode='upgrade',scenarios=[['restore']]),dict(mode='upgrade',scenarios=['restore','restore']),
                       dict(mode='a-b-c',scenarios=['forward']),dict(mode='other')):
            with self.subTest(inputs=inputs),self.assertRaises(ValueError):
                runs(inputs)

    def test_each_upgrade_leg_freezes_the_same_inputs_except_its_scenario(self):
        written={}
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            for value,expected in ((None,['forward','restore']),('forward',['forward']),('restore',['restore'])):
                driver=acceptance.NativeAcceptance(Path(temp))
                # One clock for all three runs: the deadline is per job, not per scenario.
                driver.deadline=float(acceptance.JOB_SECONDS)
                with patch.object(acceptance,'get_json',return_value={'tag_name':'v1.55.0'}), \
                     patch.object(driver,'images_published',return_value=True), \
                     patch.object(driver,'published',return_value=({'version':'v1.55.0'},Path(temp))), \
                     patch.object(driver,'build_pr',return_value={'version':'v1.55.1'}), \
                     patch.object(acceptance.subprocess,'run',return_value=subprocess.CompletedProcess([],1)), \
                     patch.dict(os.environ,{'GITHUB_RUN_ID':'123'}):
                    os.environ.pop(acceptance.SCENARIO_ENV,None)
                    if value is not None:
                        os.environ[acceptance.SCENARIO_ENV]=value
                    self.assertEqual(driver.run_tests('upgrade',object()),1)
                inputs=json.loads((Path(temp)/'inputs.json').read_bytes())
                self.assertEqual(inputs.pop('scenarios'),expected,value)
                written[value]=inputs
        self.assertEqual(written['forward'],written[None])
        self.assertEqual(written['restore'],written[None])
        self.assertEqual(written[None]['versions'],['v1.55.0','v1.55.1'])

    def test_a_bad_or_misplaced_scenario_fails_before_any_release_request(self):
        for mode,value in (('upgrade',''),('upgrade','both'),('a-b-c','forward'),('a-b-c','restore')):
            with tempfile.TemporaryDirectory(dir=Path.home()) as temp, self.subTest(mode=mode,value=value):
                driver=acceptance.NativeAcceptance(Path(temp))
                with patch.object(acceptance,'get_json') as get,patch.object(driver,'published') as published, \
                     patch.object(driver,'build_pr') as build, \
                     patch.dict(os.environ,{'GITHUB_RUN_ID':'123',acceptance.SCENARIO_ENV:value}):
                    with self.assertRaisesRegex(ValueError,acceptance.SCENARIO_ENV):
                        driver.run_tests(mode,object())
                get.assert_not_called()
                published.assert_not_called()
                build.assert_not_called()
                self.assertFalse((Path(temp)/'inputs.json').exists())
        # a-b-c without the variable records no scenario selection.
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver=acceptance.NativeAcceptance(Path(temp))
            with patch.object(driver,'published',return_value=({},Path(temp))), \
                 patch.object(acceptance.subprocess,'run',return_value=subprocess.CompletedProcess([],1)), \
                 patch.dict(os.environ,{'GITHUB_RUN_ID':'123'}):
                os.environ.pop(acceptance.SCENARIO_ENV,None)
                self.assertEqual(driver.run_tests('a-b-c',None),1)
            self.assertNotIn('scenarios',json.loads((Path(temp)/'inputs.json').read_bytes()))

    def test_a_restore_leg_keeps_its_budget_after_a_slow_qualification(self):
        from types import SimpleNamespace
        policy=SimpleNamespace(probe_timeout_seconds=90,stability_period_seconds=180,tick_timeout_seconds=5000)
        # Setup: 4 observations of (90 + 180) s plus 600 s ancillary = 1680 s.
        setup=real_automatic.setup_timeout_seconds(policy)
        self.assertEqual(setup,1680)
        # A fresh leg's deadline, counted from 0; qualification took 6600 s of it.
        deadline,qualified=float(acceptance.JOB_SECONDS),6600.0
        self.assertEqual(deadline,20400)
        # One scheduled update: tick 5000 s + two cron periods (600 s) + 60 s = 5660 s.
        wait=real_automatic.scheduler_wait_budget(policy,deadline,now=qualified)
        self.assertEqual(wait,5660)
        # The restore leg starts its only scenario now: 13800 s > 1680 + 5660 = 7340 s.
        real_automatic.require_setup_and_update_budget(deadline-qualified,setup,wait)
        # The single job ran forward first. If forward used its own guarded
        # budget (7340 s), restore started at 13940 s with 6460 s left: enough
        # for the scheduler wait alone (so that guard passes), not for setup too.
        restore_start=qualified+setup+wait
        wait=real_automatic.scheduler_wait_budget(policy,deadline,now=restore_start)
        self.assertEqual(wait,5660)
        with self.assertRaises(TimeoutError) as raised:
            real_automatic.require_setup_and_update_budget(deadline-restore_start,setup,wait)
        self.assertEqual(str(raised.exception),'setup and one scheduled update exceed remaining native job time: '
                         'remaining 6460s <= setup_timeout_seconds 1680s + scheduler_wait_budget 5660s')
        # The boundary: exactly setup plus the wait left is refused, one second more is not.
        with self.assertRaisesRegex(TimeoutError,'remaining 7340s <= setup_timeout_seconds 1680s'):
            real_automatic.require_setup_and_update_budget(7340,setup,wait)
        real_automatic.require_setup_and_update_budget(7341,setup,wait)

    def test_upgrade_job_runs_one_leg_per_scenario_on_identical_qualification_inputs(self):
        from deploy.tests.test_update_release_static import load
        job=load(ROOT/'.github/workflows/update-ci.yml')['jobs']['automatic-upgrade']
        # GitHub names the legs "<name> (forward)" and "<name> (restore)", the
        # names scripts/update-rehearsal-proven.sh accepts.
        self.assertEqual(job['name'],'Real automatic latest-stable to PR and cold restore')
        self.assertEqual(job['strategy'],{'fail-fast':'false','matrix':{'scenario':['forward','restore']}})
        steps=job['steps']
        uploads=[i for i,step in enumerate(steps) if step.get('uses','').startswith('actions/upload-artifact@')]
        self.assertEqual(len(uploads),2)
        for i in uploads:
            self.assertIn('${{ matrix.scenario }}',steps[i]['with']['name'])
        (run,)=[i for i,step in enumerate(steps) if 'acceptance.py --mode upgrade' in step.get('run','')]
        (record,)=[i for i,step in enumerate(steps) if step.get('name') == 'Record the rehearsal this run proved']
        self.assertLess(run,uploads[0])
        self.assertLess(uploads[0],record)
        self.assertLess(record,uploads[1])
        def strings(node,path=()):
            if isinstance(node,dict):
                for key,value in node.items():
                    yield from strings(value,path+(key,))
            elif isinstance(node,list):
                for index,value in enumerate(node):
                    yield from strings(value,path+(index,))
            elif isinstance(node,str):
                yield path,node
        # The leg reaches only the scenario selection, the artifact names and
        # the marker's scenario field; every step before them is the same.
        self.assertEqual({(path,value) for path,value in strings(job) if 'matrix' in value},{
            (('steps',run,'env',acceptance.SCENARIO_ENV),'${{ matrix.scenario }}'),
            (('steps',uploads[0],'with','name'),'automatic-upgrade-result-${{ matrix.scenario }}'),
            (('steps',record,'env','SCENARIO'),'${{ matrix.scenario }}'),
            (('steps',uploads[1],'with','name'),'real-rehearsal-proof-upgrade-${{ matrix.scenario }}')})

    def test_producer_refusal_is_clear_and_nonzero_without_echoing_private_diagnostics(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            driver=acceptance.NativeAcceptance(Path(temp))
            path=Path(temp)/'acceptance/fagi-upd-e2e-real-publisher-unit/v1.55.1/qualification/diagnostics.json'
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps(dict(failure=dict(refusal_code='shipping_executor_unavailable',
                phase='shipping_product_rehearsal',active_suite='NEVER-ECHO-SUITE',
                suites=dict(source_snapshot='passed',target_readiness='failed',failure_restore='unrun'),
                detail='NEVER-ECHO-DETAIL'),private_fixture='NEVER-ECHO-THIS')))
            with patch.object(driver,'published',return_value=({},Path(temp))), \
                 patch.object(acceptance.subprocess,'run',return_value=subprocess.CompletedProcess([],1)), \
                 patch.dict(os.environ,{'GITHUB_RUN_ID':'123'}),patch.object(acceptance.sys,'stderr',io.StringIO()) as stderr:
                self.assertEqual(driver.run_tests('a-b-c',None),1)
            self.assertIn('shipping_executor_unavailable',stderr.getvalue())
            self.assertNotIn('NEVER-ECHO',stderr.getvalue())
            failure=json.loads((Path(temp)/'failure.json').read_bytes())
            self.assertEqual(failure['status'],'failed')
            self.assertEqual(failure['reason'],'shipping_executor_unavailable')
            self.assertFalse(failure['qualification_evidence'])
            self.assertEqual(failure['target_version'],'v1.55.1')
            self.assertEqual(failure['phase'],'shipping_product_rehearsal')
            self.assertEqual(failure['suites']['target_readiness'],'failed')
            self.assertNotIn('NEVER-ECHO',json.dumps(failure))

    def test_PR_chart_packages_real_source_with_private_version_metadata(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp, OCIRegistry() as registry:
            driver=acceptance.NativeAcceptance(Path(temp))
            sha=subprocess.check_output(['git','rev-parse','HEAD'],cwd=ROOT).decode().strip()
            chart=driver.historical_chart('v1.55.1',sha,registry,candidate=True)
            repo=chart['chart'].split('/',3)[-1]
            _,root,blobs=registry.repositories[repo]
            manifest=json.loads(blobs[root][0].read_bytes())
            payload=blobs[manifest['layers'][0]['digest']][0].read_bytes()
            with tarfile.open(fileobj=io.BytesIO(payload),mode='r:gz') as package:
                metadata=package.extractfile('futureagi/Chart.yaml').read().decode()
                self.assertIn('version: 1.55.1\n',metadata)
                self.assertIn('appVersion: "v1.55.1"\n',metadata)
                template=package.extractfile('futureagi/templates/_helpers.tpl').read()
                expected=subprocess.check_output(['git','show',sha+':deploy/helm/futureagi/templates/_helpers.tpl'],cwd=ROOT)
                self.assertEqual(template,expected)
            self.assertEqual(chart['version'],'1.55.1')
            self.assertEqual(chart['digest'],root)

    def test_full_qualify_CLI_exposes_the_native_entrypoint_interface(self):
        result=subprocess.run([sys.executable,'-I',str(ROOT/'scripts/rehearse_update_compatibility.py'),
            'qualify','--help'],cwd=ROOT,capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr)
        for name in ('--source-ref','--target-ref','--platform','--deployment-dir',
                     '--reference-scale','--boot-timeout','--public-key','--docker-context','--out'):
            self.assertIn(name,result.stdout)
        # Integration availability is the producer lane's responsibility. Do not
        # pin a negative test to its former shipping_executor_unavailable state.

    def test_execution_is_refused_outside_native_CI_before_provisioning(self):
        with patch.object(acceptance,'native_ci',return_value=False),patch.object(acceptance,'NativeAcceptance') as driver:
            with self.assertRaises(SystemExit):
                acceptance.main(['--mode','upgrade','--out','/tmp/not-used'])
        driver.assert_not_called()

    def test_native_result_cannot_be_green_on_zero_or_skipped_tests(self):
        for log in (b'Ran 0 tests in 0.0s\n\nOK\n',b'Ran 1 test in 0.0s\n\nOK (skipped=1)\n'):
            with self.subTest(log=log),tempfile.TemporaryDirectory(dir=Path.home()) as temp:
                driver=acceptance.NativeAcceptance(Path(temp))
                def fake_unittest(argv,**kwargs):
                    kwargs['stdout'].write(log)
                    return subprocess.CompletedProcess(argv,0)
                with patch.object(driver,'published',return_value=({},Path(temp))), \
                     patch.object(acceptance.subprocess,'run',side_effect=fake_unittest), \
                     patch.dict(os.environ,{'GITHUB_RUN_ID':'123'}):
                    with self.assertRaisesRegex(RuntimeError,'without skips'):
                        driver.run_tests('a-b-c',None)

    def test_harness_factory_never_starts_fake_registry_or_images(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            h=harness.Harness(base=Path(temp))
            with patch('deploy.tests.update_e2e.automatic_publisher.AutomaticPublisher') as publisher, \
                 patch.object(h,'start') as fake_start:
                h.automatic_publisher(lane='product',versions=('v1.53.0',),retained_layout='v1.53.0',
                    candidates={'v1.53.0':{}},deployment_dirs={'v1.53.0':temp})
            fake_start.assert_not_called()
            options=publisher.call_args.kwargs
            self.assertEqual(options['docker_context'],'colima-fagi-update')
            self.assertTrue(callable(options['product_factory']))
            self.assertNotIn('synthetic_fixtures',options)

    def test_started_synthetic_harness_cannot_be_used_for_product(self):
        h=harness.Harness(); h._started=True
        with self.assertRaises(ValueError):
            h.automatic_publisher(lane='product',versions=('v1.53.0',),retained_layout='v1.53.0',
                candidates={},deployment_dirs={})

    def test_real_setup_CLI_exposes_acceptance_options_without_a_daemon(self):
        result=subprocess.run([str(ROOT/'bin/update'),'setup','--help'],cwd=ROOT,
            env=dict(os.environ,PYTHON=sys.executable),capture_output=True,text=True,timeout=30)
        self.assertEqual(result.returncode,0,result.stderr)
        for option in ('--mode','--scheduler','--release-source','--public-key','--ca-file',
                       '--backup-destination','--tick-timeout-seconds','--stability-period-seconds',
                       '--migration-timeout-seconds','--recovery-startup-timeout-seconds'):
            self.assertIn(option,result.stdout)

    def test_product_harness_forbids_test_driven_ticks_and_manual_updates(self):
        h=real_automatic.ProductHarness(Path.home()/'fagi-fixture',ROOT,'fagi-upd-e2e-real-unit')
        with patch.object(h,'command') as command:
            for verb in ('run','apply','retry','enable','schedule'):
                with self.assertRaises(ValueError):
                    h.bin_update(verb)
        command.assert_not_called()

    def test_fixed_updater_closure_is_copied_without_changing_retained_deployment(self):
        from deploy.update.manifest import hash_path
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            h=real_automatic.ProductHarness(Path(temp),ROOT,'fagi-upd-e2e-real-unit')
            h.root.mkdir()
            (h.root/'docker-compose.yml').write_text('retained A deployment data, not a running fixture')
            digest=hash_path(h.root,'docker-compose.yml')
            h.source_manifest={'deployment':{'files':{'docker-compose.yml':digest}}}
            with patch.object(h,'docker') as docker:
                h.install_updater()
            docker.assert_not_called()
            self.assertEqual(hash_path(h.root,'docker-compose.yml'),digest)
            inventory=json.loads((h.evidence/'updater-code-inventory.json').read_bytes())
            for name in ('bin/update','scripts/update_rehearsal_shipping.py',
                         'scripts/update_rehearsal_trace_reference.py','scripts/update_rehearsal_eval_task_reference.py',
                         'scripts/update_rehearsal_usage_reference.py',
                         'scripts/update_rehearsal_call_snapshot_reference.py',
                         'deploy/standalone/bin/bootstrap.py'):
                self.assertEqual(inventory[name],hashlib.sha256((ROOT/name).read_bytes()).hexdigest())
            self.assertFalse(any(name.endswith('.pyc') for name in inventory))

    def test_updater_install_refuses_a_conflicting_retained_runtime_file(self):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temp:
            h=real_automatic.ProductHarness(Path(temp),ROOT,'fagi-upd-e2e-real-unit')
            h.root.mkdir()
            h.source_manifest={'deployment':{'files':{'deploy/standalone/bin/bootstrap.py':'0'*64}}}
            with self.assertRaisesRegex(ValueError,'overlaps retained'):
                h.install_updater()
            self.assertFalse((h.root/'bin/update').exists())

    def test_product_compose_command_always_binds_dedicated_context(self):
        h=real_automatic.ProductHarness(Path.home()/'fagi-fixture',ROOT,'fagi-upd-e2e-real-unit',compose=['docker','compose'])
        with patch.object(h,'command') as command:
            h.dc('config','--format','json')
        self.assertEqual(command.call_args.args[0][:4],['docker','--context','colima-fagi-update','compose'])

    def test_native_null_bind_exception_does_not_apply_on_mac_or_non_CI(self):
        with patch.object(real_automatic.sys,'platform','darwin'),patch.dict(os.environ,{'GITHUB_ACTIONS':'true'}):
            self.assertFalse(real_automatic.native_ci())
        with patch.object(real_automatic.sys,'platform','linux'),patch.dict(os.environ,{'GITHUB_ACTIONS':'false'}):
            self.assertFalse(real_automatic.native_ci())

    def test_installed_scheduler_test_has_no_tick_or_synthetic_calls(self):
        source=(ROOT/'deploy/tests/test_update_e2e_automatic.py').read_text()
        self.assertNotIn('h.start(',source)
        self.assertNotIn('h.new_checkout(',source)
        self.assertNotIn('bin_update("run"',source)
        self.assertIn('publisher.publish(version)',source)
        self.assertIn('checkout.fail_after_migrations',source)
        self.assertIn('AUTOMATIC_UPDATE_DISCLOSURE',source)

    def test_backup_native_entrypoint_sets_actual_opt_in_and_discovery_pattern(self):
        source=Path(backup_ci.__file__).read_text()
        self.assertIn("FAGI_UPDATE_BACKUP_E2E='1'",source)
        self.assertIn("'-m','unittest','discover'",source)
        self.assertIn("'native_backup.py'",source)
        self.assertNotIn('FUTURE_AGI_UPDATE_E2E=',source)

    def test_workflow_mirror_is_separate_runner_only_pinned_and_before_PR_builds(self):
        workflow=(ROOT/'.github/workflows/update-ci.yml').read_text()
        job=workflow.split('\n  automatic-upgrade:\n',1)[1].split('\n  automatic-a-b-c:\n',1)[0]
        self.assertIn('ONLY this disposable GitHub-hosted runner',job)
        self.assertIn('REGISTRY_IMAGE: '+REGISTRY_IMAGE,job)
        self.assertIn("config['registry-mirrors'] = ['http://"+MIRROR_HOST+"']",job)
        self.assertIn('sudo systemctl restart docker.service',job)
        self.assertIn('-p 127.0.0.1:5000:5000',job)
        self.assertIn('Full qualify/package must pass in this job',job)
        self.assertIn('pr-image-transport.json',job)
        self.assertLess(job.index('name: Ephemeral runner-only'),job.index('uses: docker/setup-buildx-action'))
        self.assertLess(job.index('uses: docker/setup-buildx-action'),job.index('acceptance.py --mode upgrade'))
        # The step id feeds the explicit builder; the default-context `use` does not.
        self.assertIn('- id: buildx\n        uses: docker/setup-buildx-action',job)
        self.assertIn('FAGI_UPDATE_E2E_BUILDER: ${{ steps.buildx.outputs.name }}',job)
        self.assertLess(job.index('FAGI_UPDATE_E2E_BUILDER'),job.index('acceptance.py --mode upgrade'))
        abc=workflow.split('\n  automatic-a-b-c:\n',1)[1].split('\n  backup:\n',1)[0]
        self.assertNotIn('daemon.json',abc)
        plan=acceptance.plan('upgrade')
        self.assertFalse(plan['image_transport']['proxy_mode'])
        self.assertEqual(plan['image_transport']['registry_image'],REGISTRY_IMAGE)
        self.assertEqual(plan['known_blockers'],[])
        self.assertIn('every shipping suite',plan['qualification_contract'])

    def test_workflow_native_jobs_have_read_only_permissions_and_no_publication(self):
        text=(ROOT/'.github/workflows/update-ci.yml').read_text()
        for name in ('automatic-upgrade','automatic-a-b-c'):
            job=text.split('\n  '+name+':\n',1)[1]
            job=job.split('\n  automatic-',1)[0].split('\n  backup:',1)[0]
            self.assertIn('timeout-minutes: 355',job)
            # Setup steps run before the deadline starts; keep >= 15 minutes.
            self.assertLessEqual(acceptance.JOB_SECONDS, 340*60)
            self.assertIn('systemctl is-enabled --quiet cron.service',job)
            self.assertIn('runs-on: ubuntu-24.04',job)
            self.assertIn('contents: read',job)
            self.assertNotIn('packages: write',job)
            self.assertNotIn('id-token: write',job)
            self.assertNotIn('secrets.',job)
        policy=(ROOT/'.github/scripts/ci_scope.py').read_text()
        for suffix in ('**/*.py','**/*.go','**/*.sql','**/*.sh','deploy/**'):
            self.assertGreaterEqual(text.count('"'+suffix+'"'),1)
            self.assertGreaterEqual(policy.count('"'+suffix+'"'),1)


class OCIRegistryTests(unittest.TestCase):
    def layout(self,directory):
        directory=Path(directory)
        blobs=directory/'blobs/sha256'; blobs.mkdir(parents=True)
        def put(raw,media):
            digest=hashlib.sha256(raw).hexdigest()
            (blobs/digest).write_bytes(raw)
            return dict(digest='sha256:'+digest,size=len(raw),mediaType=media)
        config=put(b'{"architecture":"amd64","os":"linux"}','application/vnd.oci.image.config.v1+json')
        layer=put(b'transport-fixture-not-product-image','application/vnd.oci.image.layer.v1.tar+gzip')
        raw=json.dumps(dict(schemaVersion=2,config=config,layers=[layer])).encode()
        root=put(raw,'application/vnd.oci.image.manifest.v1+json')
        (directory/'index.json').write_text(json.dumps({'manifests':[root]}))
        return root,raw,layer

    def test_real_HTTP_GET_HEAD_digest_and_no_upload_route(self):
        with tempfile.TemporaryDirectory() as temp:
            root,raw,layer=self.layout(temp)
            with OCIRegistry() as registry:
                digest=registry.add('futureagi/standalone','v1.56.0',temp)
                self.assertEqual(digest,root['digest'])
                url='http://'+registry.host+'/v2/futureagi/standalone/manifests/v1.56.0'
                with urlopen(url,timeout=5) as response:
                    self.assertEqual(response.read(),raw)
                    self.assertEqual(response.headers['Docker-Content-Digest'],digest)
                with urlopen(Request(url,method='HEAD'),timeout=5) as response:
                    self.assertEqual(response.read(),b'')
                    self.assertEqual(int(response.headers['Content-Length']),len(raw))
                with self.assertRaises(HTTPError) as raised:
                    urlopen(Request('http://'+registry.host+'/v2/futureagi/standalone/blobs/uploads/',data=b'x',method='POST'),timeout=5)
                self.assertEqual(raised.exception.code,501)
                self.assertIsNone(registry.lookup('/v2/other/repo/blobs/'+layer['digest']))
                self.assertIsNone(registry.lookup('/v2/futureagi/standalone/blobs/../../index.json'))
                self.assertIsNone(registry.lookup('/v2/futureagi/standalone/manifests/v1.56.0?token=x'))

    def test_tampered_or_symlink_blob_never_registered(self):
        for kind in ('tamper','symlink'):
            with self.subTest(kind=kind),tempfile.TemporaryDirectory() as temp:
                root,raw,layer=self.layout(temp)
                path=Path(temp)/'blobs/sha256'/layer['digest'][7:]
                if kind == 'tamper':
                    path.write_bytes(b'x'*layer['size'])
                else:
                    other=Path(temp)/'other'; path.rename(other); path.symlink_to(other)
                with self.assertRaises(ValueError):
                    OCIRegistry().add('futureagi/standalone','v1.56.0',temp)

    def test_multiple_descriptors_refuse_instead_of_choosing_architecture(self):
        with tempfile.TemporaryDirectory() as temp:
            root,_,_=self.layout(temp)
            (Path(temp)/'index.json').write_text(json.dumps({'manifests':[root,root]}))
            with self.assertRaises(ValueError):
                OCIRegistry().add('futureagi/standalone','v1.56.0',temp)


class DockerHubMirrorTests(unittest.TestCase):
    def test_registry_API_streams_verified_bytes_and_publishes_identical_PR_and_version_tags(self):
        uploads, manifests, calls = {}, {}, []
        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*_args):
                pass
            def do_POST(self):
                calls.append(('POST',self.path))
                self.send_response(202)
                self.send_header('Location','http://'+self.headers['Host']+self.path+'fixture-id?_state=private-upload-state')
                self.send_header('Content-Length','0')
                self.end_headers()
            def do_PUT(self):
                calls.append(('PUT',self.path))
                body=self.rfile.read(int(self.headers['Content-Length']))
                digest='sha256:'+hashlib.sha256(body).hexdigest()
                if '/blobs/uploads/' in self.path:
                    self.assert_upload_digest(body,digest)
                    uploads[digest]=body
                else:
                    manifests[self.path.rsplit('/',1)[1]]=body
                self.send_response(201)
                self.send_header('Docker-Content-Digest',digest)
                self.send_header('Content-Length','0')
                self.end_headers()
            def assert_upload_digest(self,body,digest):
                from urllib.parse import parse_qs, urlsplit
                if parse_qs(urlsplit(self.path).query)['digest'] != [digest]:
                    raise AssertionError('upload digest not bound to bytes')
        server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
        thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
        try:
            with tempfile.TemporaryDirectory() as temp:
                root,raw,layer=OCIRegistryTests().layout(temp)
                pr_tag='pr-'+'a'*40+'-123-2'
                mirror=DockerHubMirror()
                with patch.object(mirror,'host','localhost:'+str(server.server_port)):
                    digest=mirror.publish('futureagi/standalone','v1.55.1',pr_tag,temp)
                self.assertEqual(digest,root['digest'])
                self.assertEqual(manifests,{root['digest']:raw,pr_tag:raw,'v1.55.1':raw})
                self.assertIn(layer['digest'],uploads)
                self.assertEqual(len(uploads),2)
                self.assertEqual(len(calls),7)
                self.assertTrue(all(path.startswith('/v2/futureagi/standalone/') for _,path in calls))
        finally:
            server.shutdown(); thread.join(timeout=5); server.server_close()

    def test_upload_location_cannot_redirect_to_hub_other_hosts_or_repository(self):
        mirror=DockerHubMirror()
        repo='futureagi/standalone'
        path='/v2/'+repo+'/blobs/uploads/owned-id'
        pin='sha256:'+'a'*64
        for unsafe in ('https://'+mirror.host+path,'http://docker.io'+path,
                       '//attacker.invalid'+path,path+'?token=external',
                       '/v2/futureagi/frontend/blobs/uploads/owned-id',path+'#fragment',
                       path+'/../../other',''):
            with self.subTest(location=unsafe):
                with self.assertRaisesRegex(ValueError,'upload location|upload query'):
                    mirror.upload_path(unsafe,repo,pin)
        safe=mirror.upload_path('http://'+mirror.host+path+'?_state=opaque',repo,pin)
        self.assertTrue(safe.startswith(path+'?_state=opaque&digest=sha256%3A'))

    def test_bad_PR_tag_or_layout_fails_before_any_registry_write(self):
        mirror=DockerHubMirror()
        with patch.object(mirror,'request') as request:
            with self.assertRaisesRegex(ValueError,'PR transport tag'):
                mirror.publish('futureagi/standalone','v1.55.1','latest','/not-read')
            with tempfile.TemporaryDirectory() as temp:
                _,_,layer=OCIRegistryTests().layout(temp)
                (Path(temp)/'blobs/sha256'/layer['digest'][7:]).write_bytes(b'bad')
                with self.assertRaisesRegex(ValueError,'OCI blob|OCI digest'):
                    mirror.publish('futureagi/standalone','v1.55.1','pr-'+'a'*40+'-1-1',temp)
            request.assert_not_called()

    def test_registry_digest_mismatch_cannot_become_a_candidate_pin(self):
        with tempfile.TemporaryDirectory() as temp:
            OCIRegistryTests().layout(temp)
            mirror=DockerHubMirror()
            response={'location':'/v2/futureagi/standalone/blobs/uploads/owned-id'}
            with patch.object(mirror,'request',side_effect=[response,{'docker-content-digest':'sha256:'+'0'*64}]):
                with self.assertRaisesRegex(ValueError,'blob digest differs'):
                    mirror.publish('futureagi/standalone','v1.55.1','pr-'+'a'*40+'-1-1',temp)


if __name__ == '__main__':
    unittest.main()
