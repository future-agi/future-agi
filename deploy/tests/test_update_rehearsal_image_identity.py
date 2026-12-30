"""Canonical Docker names must not relax immutable image identity checks."""
import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

from deploy.tests.test_update_qualification_executor import envelope_fixture
from deploy.tests.test_update_qualify_assembly import SyntheticExecutor
from deploy.update.manifest import parse_image_ref
from scripts import rehearse_update_compatibility as p
from scripts import update_rehearsal_milestone as milestones
from scripts import update_rehearsal_qualification as q
from scripts import update_rehearsal_resources as resources


DIGEST = 'sha256:'+'a'*64
TRAJECTDB_IMAGE = 'ghcr.io/future-agi/trajectdb:v1.14.2'
STORES = ('trajectdb', 'trajectdb-pg-mirror')  # one image, two services
IMAGE = 'docker.io/futureagi/standalone:v1.54.0@'+DIGEST
ALIASES = ('futureagi/standalone', 'docker.io/futureagi/standalone',
           'index.docker.io/futureagi/standalone', 'registry-1.docker.io/futureagi/standalone')


class ImageIdentityTests(unittest.TestCase):
    def source_boot(self, reference, repo_digest=None):
        with tempfile.TemporaryDirectory(dir=Path.home()) as temporary:
            driver = object.__new__(milestones.SnapshotMilestone)
            driver.root = Path(temporary).resolve()
            driver.project, driver.context, driver.platform = 'unit-image', 'colima-fagi-update', 'linux/amd64'
            driver.source_version, driver.source_digest, driver.source_image = 'v1.54.0', DIGEST, IMAGE
            driver._secret_values, driver.policy, driver.deadline = set(), object(), 100
            model = dict(services={name: dict(image=reference if name=='app' else name+':unit')
                                  for name in resources.SERVICES},
                         volumes={role:{} for role in p.VOLUME_ROLES})
            model['services']['app']['environment'] = dict(milestones.REHEARSAL_TELEMETRY, **milestones.REHEARSAL_SIGNUP)
            installation = mock.Mock()
            installation.config.return_value = model
            driver._docker = mock.Mock(return_value='')
            inspection = dict(Id='sha256:'+'b'*64, Os='linux', Architecture='amd64',
                              RepoDigests=[repo_digest or 'futureagi/standalone@'+DIGEST])
            driver._json = lambda *args: (dict(ID='unit-daemon', OSType='linux', Architecture='amd64')
                                         if args[0]=='info' else [inspection])
            driver.record = mock.Mock()
            driver._wait_healthy = mock.Mock(side_effect=StopIteration('validated before boot'))
            with mock.patch('deploy.update.install.Installation', return_value=installation), \
                 mock.patch('deploy.update.install.resolve_compose_command', return_value=['docker','compose']), \
                 mock.patch('deploy.update.processes.ProcessSupervisor'), \
                 mock.patch.object(milestones.socket, 'socket') as socket:
                socket.return_value.getsockname.return_value = ('127.0.0.1', 12345)
                driver.install_and_boot()

    def test_source_boot_accepts_equivalent_hub_names(self):
        for name in ALIASES:
            with self.subTest(name=name), self.assertRaisesRegex(StopIteration, 'validated before boot'):
                self.source_boot(name+':v1.54.0@'+DIGEST)

    def test_source_boot_refuses_other_registry_repository_tag_or_digest(self):
        for reference in ('example.com/futureagi/standalone:v1.54.0@'+DIGEST,
                          'futureagi/other:v1.54.0@'+DIGEST,
                          'futureagi/standalone:v1.55.0@'+DIGEST,
                          'futureagi/standalone:v1.54.0@sha256:'+'c'*64):
            with self.subTest(reference=reference), self.assertRaisesRegex(p.RehearsalError, 'not digest-pinned'):
                self.source_boot(reference)
        with self.assertRaisesRegex(p.RehearsalError, 'source digest identity unavailable'):
            self.source_boot(IMAGE, 'example.com/futureagi/standalone@'+DIGEST)

    def dependency_driver(self, retained=None):
        driver = object.__new__(q.QualificationRehearsal)
        # Exact references from docker-compose.yml: PostgreSQL's is a short Hub name.
        model = dict(services=dict({name: dict(image=TRAJECTDB_IMAGE) for name in STORES},
                                   postgres=dict(image='postgres:16')))
        driver.installation = SimpleNamespace(config=lambda refresh=False: model)
        store = dict(RepoDigests=['ghcr.io/future-agi/trajectdb@sha256:'+'2'*64,
                                  'docker.io/future-agi/trajectdb@sha256:'+'3'*64])
        driver.image_inspections = dict({name: copy.deepcopy(store) for name in STORES},
                                        postgres=dict(RepoDigests=['postgres@sha256:'+'1'*64]))
        driver.dependencies = retained
        return driver

    def test_retained_short_compose_dependency_refs_become_canonical_proof_refs(self):
        driver = self.dependency_driver()
        with mock.patch.object(q.QualificationRehearsal.__mro__[1], 'install_and_boot'), \
                 mock.patch('scripts.update_rehearsal_spool.DeadLetterWitness'):
            driver.install_and_boot()
        self.assertEqual(driver.dependencies, (
            dict(service='postgres', image='docker.io/library/postgres:16', digest='sha256:'+'1'*64),
            *(dict(service=name, image=TRAJECTDB_IMAGE, digest='sha256:'+'2'*64) for name in STORES)))
        for item in driver.dependencies:
            # The exact predicate validate_release_proof applies to every signed row.
            ref = parse_image_ref(item['image'])
            self.assertTrue(str(ref) == item['image'] and ref.tag is not None and ref.digest is None)

    def test_retained_dependency_lock_matches_canonically_but_not_across_tags_or_digests(self):
        postgres = dict(service='postgres', image='docker.io/library/postgres:16', digest='sha256:'+'1'*64)
        stores = tuple(dict(service=name, image=TRAJECTDB_IMAGE, digest='sha256:'+'2'*64) for name in STORES)
        canonical = (postgres, *stores)
        for retained in (canonical, (dict(postgres, image='postgres:16'), *stores)):
            driver = self.dependency_driver(retained)
            with mock.patch.object(q.QualificationRehearsal.__mro__[1], 'install_and_boot'), \
                 mock.patch('scripts.update_rehearsal_spool.DeadLetterWitness'):
                driver.install_and_boot()
            self.assertEqual(driver.dependencies, canonical)
        changed = [(dict(postgres, **change), *stores) for change in
                   (dict(image='docker.io/library/postgres:17'), dict(digest='sha256:'+'f'*64))]
        # The mirror is locked on its own: it could be started from another image than the server.
        changed += [(postgres, stores[0], dict(stores[1], digest='sha256:'+'f'*64)), canonical[:2]]
        for retained in changed:
            driver = self.dependency_driver(retained)
            with self.subTest(retained=retained), \
                 mock.patch.object(q.QualificationRehearsal.__mro__[1], 'install_and_boot'), \
                 mock.patch('scripts.update_rehearsal_spool.DeadLetterWitness'), \
                 self.assertRaisesRegex(p.RehearsalError, 'retained dependency lock differs'):
                driver.install_and_boot()

    def test_snapshot_accepts_hub_and_short_library_repo_digests(self):
        for prefix in ('', 'docker.io/', 'index.docker.io/', 'registry-1.docker.io/'):
            fixture = SyntheticExecutor()
            fields = dict(fixture.row.binding(), **fixture.fields)
            for inspection in fixture.corpus['source_image_inspections'].values():
                ref = parse_image_ref(inspection['RepoDigests'][0])
                repository = ref.repository.removeprefix('library/') if not prefix else ref.repository
                inspection['RepoDigests'] = [prefix+repository+'@'+ref.digest]
            with self.subTest(prefix=prefix):
                p.validate_snapshot_evidence(fields, fixture.corpus, target=fixture.target,
                                             predecessor_raw=fixture.row.release.raw_manifest)

    def test_snapshot_repo_digest_must_match_registry_repository_and_digest(self):
        for service in resources.SERVICES:
            for change in ('registry', 'repository', 'digest'):
                fixture = SyntheticExecutor()
                fields = dict(fixture.row.binding(), **fixture.fields)
                inspection = fixture.corpus['source_image_inspections'][service]
                ref = parse_image_ref(inspection['RepoDigests'][0])
                inspection['RepoDigests'] = [('example.com/' if change=='registry' else 'docker.io/')+
                    ('other/image' if change=='repository' else ref.repository)+'@'+
                    ('sha256:'+'f'*64 if change=='digest' else ref.digest)]
                with self.subTest(service=service, change=change), self.assertRaises(p.RehearsalError):
                    p.validate_snapshot_evidence(fields, fixture.corpus, target=fixture.target,
                                                 predecessor_raw=fixture.row.release.raw_manifest)

    def test_target_envelope_repo_digest_is_canonical_but_exact(self):
        for name in ALIASES+('example.com/futureagi/standalone', 'futureagi/other'):
            fields, corpus, target, refs = envelope_fixture()
            corpus['target_image_inspection']['RepoDigests'] = [name+'@'+target['components']['standalone']['digest']]
            with self.subTest(name=name):
                if name in ALIASES:
                    q.validate_bootstrap_envelope(fields, corpus, target, refs)
                else:
                    with self.assertRaises(p.RehearsalError):
                        q.validate_bootstrap_envelope(fields, corpus, target, refs)

    def sampler_fixture(self, reference, repo_digest=None, target_ref=IMAGE.split('@')[0]):
        _, corpus, _, _ = envelope_fixture()
        binding = copy.deepcopy(corpus['source_snapshot_inventory']['binding'])
        rows = copy.deepcopy(corpus['target_container_inspections'])
        project = binding['project']
        for role, volume in binding['volumes'].items():
            volume.update(Driver='local', Scope='local', Options=None,
                Mountpoint='/var/lib/docker/volumes/'+volume['Name']+'/_data',
                Labels={'com.docker.compose.project': project, 'com.docker.compose.volume':role})
        for service, row in rows.items():
            row['Config']['Image'] = reference if service=='app' else service+':unit'
            row['GraphDriver']['Name'] = 'overlay2'
            row['HostConfig']['RestartPolicy'] = {'Name':'unless-stopped'}
            row['State'] = dict(Status='created', Pid=0)
            row['LogPath'] = ''  # Docker initializes json-file logging on first start.
            role = {'app':'app-data', 'postgres':'postgres-data', 'trajectdb':'trajectdb-data',
                    'trajectdb-pg-mirror':'trajectdb-pg-mirror-data'}[service]
            volume = binding['volumes'][role]
            row['Mounts'] = [dict(Type='volume', Name=volume['Name'], Source=volume['Mountpoint'], RW=True,
                Destination='/var/lib/postgresql/data' if service=='postgres' else '/data')]
        def docker_json(*args):
            if args[0]=='inspect': return list(rows.values())
            if args[0]=='volume': return list(binding['volumes'].values())
            if args[0]=='image':
                return [dict(Id=rows['app']['Image'], RepoDigests=[repo_digest or 'futureagi/standalone@'+DIGEST])]
            self.fail('unexpected Docker fixture call')
        with mock.patch.object(resources, '_native_amd64_actions', return_value=True), \
             mock.patch.object(resources.NormalBootstrapEnvelopeSampler, '_docker_json', side_effect=docker_json), \
             mock.patch.object(resources.NormalBootstrapEnvelopeSampler, '_daemon_info',
                               return_value=(binding['daemon'], '/var/lib/docker', 'unix:///unit')):
            sampler = resources.NormalBootstrapEnvelopeSampler(
                SimpleNamespace(runner=SimpleNamespace(docker_context='colima-fagi-update')),
                binding=binding, roster=rows, target_image=dict(image=target_ref, digest=DIGEST),
                snapshot_generation='a'*64, pending_plan=[], tables=[], migration_tables=[])
        sampler._unit_rows = rows
        sampler._docker_json = docker_json
        return sampler

    def test_created_json_log_sink_is_bound_then_verified_against_running_inspection(self):
        sampler = self.sampler_fixture(IMAGE)
        for service, row in sampler._unit_rows.items():
            expected = '/var/lib/docker/containers/'+row['Id']+'/'+row['Id']+'-json.log'
            self.assertEqual(row['LogPath'], '')
            self.assertEqual(sampler._initial_identity['containers'][service]['log_path'], expected)
            row['LogPath'] = expected
            row['State'] = dict(Status='running', Pid=100+len(service))
        observed = sampler._verify_identity(check_ready=True, check_daemon=False)
        for service in sampler._unit_rows:
            self.assertEqual(observed['containers'][service]['log_path'],
                             sampler._initial_identity['containers'][service]['log_path'])
        app = sampler._unit_rows['app']
        expected = app['LogPath']
        for path in ('', expected+'.other', '/var/lib/docker/containers/'+'f'*64+'/foreign-json.log'):
            app['LogPath'] = path
            with self.subTest(path=path), self.assertRaises(resources.ResourceObservationError):
                sampler._verify_identity(check_ready=True, check_daemon=False)
        app['LogPath'] = ''
        app['State'] = dict(Status='created', Pid=0)
        app['HostConfig']['LogConfig']['Type'] = 'local'
        with self.assertRaises(resources.ResourceObservationError):
            sampler._verify_identity(check_ready=False, check_daemon=False)

    def test_shipping_tag_selected_container_requires_the_exact_immutable_roster_and_digest(self):
        # TargetMilestone.running_target changes FUTURE_AGI_VERSION to the tag;
        # AutomaticRuntime.create verifies its resolved image ID before startup.
        for name in ALIASES:
            reference = name+':v1.54.0'
            with self.subTest(reference=reference):
                sampler = self.sampler_fixture(reference)
                sampler._unit_rows['app']['Image'] = 'sha256:'+'f'*64
                with self.assertRaises(resources.ResourceObservationError):
                    sampler._verify_identity(check_ready=False, check_daemon=False)
                for digest in ('example.com/futureagi/standalone@'+DIGEST,
                               'futureagi/standalone@sha256:'+'f'*64):
                    with self.assertRaises(resources.ResourceObservationError):
                        self.sampler_fixture(reference, repo_digest=digest)
        for reference in ('example.com/futureagi/standalone:v1.54.0', 'futureagi/standalone:v1.55.0',
                          'futureagi/standalone:latest', 'futureagi/standalone',
                          'futureagi/other:v1.54.0'):
            with self.subTest(reference=reference), self.assertRaises(resources.ResourceObservationError):
                self.sampler_fixture(reference)

    def test_live_sampler_uses_canonical_config_image_and_exact_repo_digest(self):
        for name in ALIASES:
            with self.subTest(name=name):
                self.sampler_fixture(name+':v1.54.0@'+DIGEST)
        for reference in ('example.com/futureagi/standalone:v1.54.0@'+DIGEST,
                          'futureagi/standalone:v1.55.0@'+DIGEST,
                          'futureagi/standalone:v1.54.0@sha256:'+'f'*64):
            with self.subTest(reference=reference), self.assertRaises(resources.ResourceObservationError):
                self.sampler_fixture(reference)
        with self.assertRaises(resources.ResourceObservationError):
            self.sampler_fixture(IMAGE, 'example.com/futureagi/standalone@'+DIGEST)
        self.sampler_fixture(IMAGE, target_ref=IMAGE)
        with self.assertRaises(resources.ResourceObservationError):
            self.sampler_fixture(IMAGE, target_ref=IMAGE.split('@')[0]+'@sha256:'+'f'*64)


if __name__ == '__main__':
    unittest.main()


class TargetPrefetchIdentityTests(unittest.TestCase):
    """A qualified target becomes the next hop's source on the same daemon."""
    LEAF, INDEX = 'sha256:'+'c'*64, 'sha256:'+'d'*64

    def prefetch(self, repo_digests):
        driver = object.__new__(q.QualificationRehearsal)
        driver.target_image, driver.target_version, driver.target_digest = (
            'docker.io/futureagi/standalone:v1.55.0@'+self.LEAF, 'v1.55.0', self.LEAF)
        image = dict(Id='sha256:'+'e'*64, Os='linux', Architecture='amd64', RepoDigests=repo_digests)
        calls = []
        driver.installation = mock.Mock()
        driver.installation.docker_run.side_effect = lambda *args, **kwargs: calls.append(args)
        driver._json = lambda *args: [copy.deepcopy(image)]
        driver.record = mock.Mock()
        driver.prefetch_target()
        return calls

    def test_pulls_only_the_leaf_and_aliases_the_plain_tag_locally(self):
        calls = self.prefetch(['futureagi/standalone@'+self.LEAF])
        self.assertEqual(calls, [('pull', '--platform', 'linux/amd64', 'docker.io/futureagi/standalone:v1.55.0@'+self.LEAF),
                                 ('image', 'tag', 'sha256:'+'e'*64, 'futureagi/standalone:v1.55.0')])
        self.assertFalse([c for c in calls if c[0] == 'pull' and '@' not in c[-1]])

    def test_an_index_repo_digest_beside_the_leaf_is_refused(self):
        # Native: pin pull + plain-tag pull left [index, leaf]; B->C then refused B.
        with self.assertRaisesRegex(p.RehearsalError, 'ambiguous'):
            self.prefetch(['futureagi/standalone@'+self.INDEX, 'futureagi/standalone@'+self.LEAF])


class SourceIdentityRefusalSiteTests(unittest.TestCase):
    def test_runtime_refuses_leaf_plus_index_and_diagnostics_name_the_check(self):
        from deploy.tests.test_update_standalone_state import LAYOUT, RuntimeFixture
        from deploy.update import standalone_state as state
        from deploy.update.contracts import ReasonCode
        from deploy.update.orchestrator import GuardRefused
        with tempfile.TemporaryDirectory(dir=Path.home()) as temporary:
            inst = RuntimeFixture(Path(temporary).resolve())
            leaf = inst.manifest['components']['standalone']['digest']
            inst.img_app['repo_digests'] = ['futureagi/standalone@'+leaf, 'futureagi/standalone@sha256:'+'d'*64]
            # Not assertRaises: it strips the traceback the site is read from.
            try:
                state._runtime(inst, inst.binding, SimpleNamespace(manifest=inst.manifest), LAYOUT)
            except GuardRefused as error:
                refused = error
            else:
                self.fail('an image with two RepoDigests for one name was accepted')
        self.assertEqual(refused.reason_code, ReasonCode.IMAGE_DIGEST_MISMATCH)
        source = Path(state.__file__).read_text().splitlines()
        line = next(n for n, text in enumerate(source, 1)
                    if 'require(len(digests) == 1 and None not in digests' in text)
        data = p.failure_diagnostics(refused)
        self.assertEqual(data['refusal_site'], 'standalone_state.py:'+str(line))
        self.assertNotIn(str(Path.home()), str(data))

    def test_runtime_need_helper_is_not_reported_as_the_failing_check(self):
        from deploy.update import automatic_runtime as runtime
        from deploy.update.docker_host import VolumeStorageObservation
        observer = runtime.HostRuntimeObserver(object(), object(), {'images': {'app': 'sha256:'+'1'*64}})
        try:
            with mock.patch('deploy.update.docker_host.inspect_volume_storage',
                            return_value=VolumeStorageObservation('unknown')):
                observer.free_bytes()
        except runtime.RuntimeRefused as error:
            data = p.failure_diagnostics(error)
        else:
            self.fail('unknown capacity was accepted')
        source = Path(runtime.__file__).read_text().splitlines()
        line = next(n for n, text in enumerate(source, 1) if "need(observation.status == 'available'" in text)
        self.assertEqual(data['refusal_code'], 'restore_capacity_unknown')
        self.assertEqual(data['refusal_site'], 'automatic_runtime.py:'+str(line))


OLD, NEW = 'sha256:'+'4'*64, 'sha256:'+'5'*64
TRAJECTDB = 'sha256:'+'6'*64
LOCK = (dict(service='postgres', image='docker.io/library/postgres:16', digest=OLD),
        *(dict(service=name, image=TRAJECTDB_IMAGE, digest=TRAJECTDB) for name in STORES))


class FakeDaemon:
    """A daemon-free Docker image store whose registry tag moved after a lock.

    Pulling a tag resolves the registry's CURRENT digest; pulling name@digest
    fetches exactly that digest. RepoDigests record the digest pulled, as the
    daemon does; `image tag` aliases a local reference.
    """

    def __init__(self, tags):
        self.tags, self.images, self.local, self.calls = dict(tags), {}, {}, []

    def __call__(self, *args, check=True, **kwargs):
        self.calls.append(args)
        out = ''
        if args[0] == 'info':
            out = json.dumps(dict(ID='unit-daemon', OSType='linux', Architecture='x86_64'))
        elif args[0] == 'pull':
            reference = args[-1]
            ref = parse_image_ref(reference)
            digest = ref.digest or self.tags[ref.name+':'+ref.tag]
            image = self.images.setdefault(digest, dict(Id='sha256:'+digest[-8:]*8, Os='linux',
                                                        Architecture='amd64', RepoDigests=[]))
            short = ref.repository.removeprefix('library/') if ref.registry == 'docker.io' else ref.name
            if short+'@'+digest not in image['RepoDigests']:
                image['RepoDigests'].append(short+'@'+digest)
            self.local[reference] = digest
        elif args[:2] == ('image', 'tag'):
            self.local[args[3]] = self.local[args[2]]
        elif args[:2] == ('image', 'inspect'):
            out = json.dumps([copy.deepcopy(self.images[self.local[args[2]]])])
        return SimpleNamespace(stdout=out, returncode=0)

    def pulls(self, service_image):
        return [c for c in self.calls if c[0] == 'pull' and parse_image_ref(c[-1]).name ==
                parse_image_ref(service_image).name]


class LockedDependencyBootTests(unittest.TestCase):
    """The retained lock decides what boots; the lock check still refuses drift."""
    MODEL = dict(services=dict(app=dict(image=IMAGE, environment=dict(milestones.REHEARSAL_TELEMETRY, **milestones.REHEARSAL_SIGNUP)), postgres=dict(image='postgres:16'),
                               **{name: dict(image=TRAJECTDB_IMAGE) for name in STORES}),
                 volumes={role: {} for role in p.VOLUME_ROLES})

    def daemon(self):
        # postgres:16 was pushed again after the lock: the tag now names NEW.
        return FakeDaemon({'docker.io/library/postgres:16': NEW, TRAJECTDB_IMAGE: TRAJECTDB})

    def qualification_boot(self, lock, daemon, compose_run):
        """Run the real milestone pull/inspect and the real qualification lock check."""
        driver = object.__new__(q.QualificationRehearsal)
        driver.project, driver.context, driver.platform = 'unit-image', 'colima-fagi-update', 'linux/amd64'
        driver.source_version, driver.source_digest, driver.source_image = 'v1.54.0', DIGEST, IMAGE
        driver._secret_values, driver.policy, driver.deadline = set(), object(), 100
        driver.dependencies = lock
        driver.record = mock.Mock()
        driver.boot_timeout = 600
        installation = mock.Mock()
        installation.config.return_value = copy.deepcopy(self.MODEL)
        installation.docker_run.side_effect = daemon
        installation.compose_args.side_effect = lambda *args: ['docker', 'compose', *args]
        installation.run = compose_run

        class ComposeStarted(Exception):
            pass

        compose_run.side_effect = ComposeStarted
        driver._docker = lambda *args, check=True: daemon(*args).stdout
        driver._json = lambda *args: json.loads(daemon(*args).stdout)

        def milestone_boot(self):
            try:
                milestones.SnapshotMilestone.install_and_boot(self)
            except ComposeStarted:
                pass

        with tempfile.TemporaryDirectory(dir=Path.home()) as temporary:
            driver.root = Path(temporary).resolve()
            with mock.patch('deploy.update.install.Installation', return_value=installation), \
                 mock.patch('deploy.update.install.resolve_compose_command', return_value=['docker','compose']), \
                 mock.patch('deploy.update.processes.ProcessSupervisor'), \
                 mock.patch.object(milestones.socket, 'socket') as socket, \
                 mock.patch.object(q.QualificationRehearsal.__mro__[1], 'install_and_boot', milestone_boot), \
                 mock.patch('scripts.update_rehearsal_spool.DeadLetterWitness'):
                socket.return_value.getsockname.return_value = ('127.0.0.1', 12345)
                driver.install_and_boot()
        return driver

    def test_locked_digest_boots_although_the_tag_now_resolves_elsewhere(self):
        daemon = self.daemon()
        start = mock.Mock()
        driver = self.qualification_boot(LOCK, daemon, start)
        start.assert_called_once_with(['docker', 'compose', 'up', '-d', '--no-build', '--pull', 'never'],
                                      timeout=mock.ANY)
        self.assertEqual(driver.dependencies, LOCK)
        self.assertEqual(driver.image_inspections['postgres']['RepoDigests'], ['postgres@'+OLD])
        self.assertEqual(daemon.local['postgres:16'], OLD)
        self.assertEqual(daemon.pulls('postgres:16'),
                         [('pull', '--platform', 'linux/amd64', 'docker.io/library/postgres@'+OLD)])
        self.assertIn(('image', 'tag', 'docker.io/library/postgres@'+OLD, 'postgres:16'), daemon.calls)
        # No plain tag pull of a locked dependency; the app keeps its own pin.
        self.assertFalse([c for c in daemon.calls if c[0] == 'pull' and '@' not in c[-1]])

    def test_without_a_lock_the_moved_tag_is_what_boots(self):
        # First hop: nothing retained to pin, so the tag is pulled and observed.
        daemon = self.daemon()
        start = mock.Mock()
        driver = self.qualification_boot((), daemon, start)
        start.assert_called_once()
        self.assertEqual(dict((r['service'], r['digest']) for r in driver.dependencies)['postgres'], NEW)
        self.assertEqual(daemon.pulls('postgres:16'), [('pull', '--platform', 'linux/amd64', 'postgres:16')])

    def test_inconsistent_lock_is_refused_before_compose_starts(self):
        cases = (
            # The lock names another tag or repository: nothing is pinned, the
            # Compose tag is pulled, and the comparison refuses.
            (dict(LOCK[0], image='docker.io/library/postgres:17'), *LOCK[1:]),
            (dict(LOCK[0], image='docker.io/example/postgres:16'), *LOCK[1:]),
            (dict(LOCK[0], service='other'), *LOCK[1:]),
            LOCK[1:],
            LOCK[:2],
            (*LOCK, LOCK[0]),
        )
        for lock in cases:
            with self.subTest(lock=lock):
                start = mock.Mock()
                with self.assertRaisesRegex(p.RehearsalError, 'retained dependency lock differs'):
                    self.qualification_boot(lock, self.daemon(), start)
                start.assert_not_called()

    def test_pinned_image_whose_daemon_digest_differs_is_still_refused(self):
        class StoresAnotherDigest(FakeDaemon):
            def __call__(self, *args, **kwargs):
                result = super().__call__(*args, **kwargs)
                if args[0] == 'pull' and args[-1].endswith('@'+OLD):
                    # The daemon holds another digest under the locked pin.
                    self.images[OLD]['RepoDigests'] = ['postgres@'+NEW]
                return result
        daemon = StoresAnotherDigest(self.daemon().tags)
        start = mock.Mock()
        with self.assertRaisesRegex(p.RehearsalError, 'retained dependency lock differs'):
            self.qualification_boot(LOCK, daemon, start)
        start.assert_not_called()

    def test_lock_selection_is_exact_for_service_repository_and_tag(self):
        from scripts.update_rehearsal_shipping import locked_dependency_ref
        self.assertEqual(locked_dependency_ref('postgres', 'postgres:16', LOCK), 'docker.io/library/postgres@'+OLD)
        self.assertEqual(locked_dependency_ref('postgres', 'docker.io/library/postgres:16', LOCK),
                         'docker.io/library/postgres@'+OLD)
        for name in STORES:
            self.assertEqual(locked_dependency_ref(name, TRAJECTDB_IMAGE, LOCK),
                             'ghcr.io/future-agi/trajectdb@'+TRAJECTDB)
        for service, reference, lock in (
                ('postgres', 'postgres:17', LOCK), ('postgres', 'example.com/library/postgres:16', LOCK),
                ('trajectdb', 'postgres:16', LOCK), ('postgres', 'postgres:16@'+NEW, LOCK),
                ('postgres', 'postgres', LOCK), ('postgres', 'postgres:16', ()), ('postgres', 'postgres:16', None),
                ('postgres', 'postgres:16', (LOCK[0], dict(LOCK[0], digest=NEW)))):
            with self.subTest(service=service, reference=reference):
                self.assertIsNone(locked_dependency_ref(service, reference, lock))
        with self.assertRaises(Exception):
            locked_dependency_ref('postgres', 'postgres:16', (dict(LOCK[0], digest='sha256:short'),))


class ShippingLockedDependencyBootTests(unittest.TestCase):
    """The sibling ShippingRehearsal boot pins the same way and keeps its check."""

    def shipping_boot(self, lock, daemon):
        from scripts import update_rehearsal_shipping as shipping
        driver = object.__new__(shipping.ShippingRehearsal)
        driver.project, driver.context, driver.deadline = 'unit-image', 'colima-fagi-update', 100
        driver._secret_values = set()
        driver.budgets = SimpleNamespace(startup_seconds=600, stability_seconds=5)
        manifest = dict(version='v1.54.0', components=dict(standalone=dict(image=IMAGE.split('@')[0], digest=DIGEST)))
        driver.row = SimpleNamespace(platform='linux/amd64', release=SimpleNamespace(manifest=manifest))
        driver.dependencies = lock
        # The next stage looks up the target component after verifying every dependency.
        driver.target = mock.MagicMock(spec=dict)
        driver.target.__getitem__.side_effect = StopIteration('dependency check finished')
        installation = mock.Mock()
        installation.config.return_value = copy.deepcopy(LockedDependencyBootTests.MODEL)
        installation.docker_run.side_effect = daemon
        with tempfile.TemporaryDirectory(dir=Path.home()) as temporary:
            driver.root = Path(temporary).resolve()
            driver.row.deployment_directory = driver.root
            driver.row.execution_deployment = {'files': {}}
            with mock.patch('deploy.update.install.Installation', return_value=installation), \
                 mock.patch('deploy.update.install.resolve_compose_command', return_value=['docker','compose']), \
                 mock.patch('deploy.update.processes.ProcessSupervisor'), \
                 mock.patch.object(shipping.socket, 'socket') as socket, \
                 self.assertRaisesRegex(StopIteration, 'dependency check finished'):
                socket.return_value.getsockname.return_value = ('127.0.0.1', 12345)
                driver._prepare()
            driver.target.__getitem__.assert_called_once_with('components')
        return driver

    def test_shipping_boot_uses_the_locked_digest_and_refuses_a_real_mismatch(self):
        daemon = LockedDependencyBootTests.daemon(None)
        driver = self.shipping_boot(LOCK, daemon)
        self.assertEqual(driver.dependencies, LOCK)
        self.assertEqual(daemon.local['postgres:16'], OLD)
        self.assertFalse([c for c in daemon.calls if c[0] == 'pull' and '@' not in c[-1]])
        for row in (dict(LOCK[0], image='docker.io/library/postgres:17'), dict(LOCK[0], image='docker.io/example/postgres:16')):
            daemon = LockedDependencyBootTests.daemon(None)
            with self.subTest(row=row), self.assertRaisesRegex(p.RehearsalError, 'retained dependency lock differs'):
                self.shipping_boot((row, *LOCK[1:]), daemon)
