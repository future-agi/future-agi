"""Small local HTTPS release publisher for the one-opt-in acceptance fixture.

No Docker is started here. Product qualification invokes OUR fixed rehearsal
producer, which requires real product images and the fixed updater/backup
interfaces. Synthetic transport fixtures are a separate explicit lane; a local
signature establishes only trust, never compatibility. The parent harness must
supply real frozen candidates/checkouts in the product lane, not fakeapp.

with AutomaticPublisher(new_private_dir, lane='product', candidates=..., ...)
exposes source/public_key/ca_file/publish(version)/seed_and_check(checkout).
source is the stable HTTPS origin (both API and asset origins). Prepare every
release through the fixed qualify/package CLI BEFORE installing the real stack;
then publish changes visibility only. Configure the CA/source/key ONCE during
setup. No per-release host files are touched.
"""
from __future__ import annotations

import copy
import functools
import hashlib
import os
import secrets
import shutil
import ssl
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from deploy.update.compatibility import PROOF_ASSET, decode_document, validate_release_proof
from deploy.update.discovery import ReleaseDiscovery
from deploy.update.httpcache import HttpCache
from deploy.update.manifest import BUNDLE_ASSET, MANIFEST_ASSET, canonical_json, parse_version, validate_manifest
from deploy.update.settings import load_settings
from deploy.update.trust import http_get
from scripts import build_update_compatibility_proof as packager
from scripts import rehearse_update_compatibility as rehearsal

REPOSITORY = rehearsal.REPOSITORY



def transfer_phases(qualified):
    """Bounded diagnostics from the private corpus: phase and helper seconds only."""
    import re
    found = [path for path in Path(qualified).rglob('*-transfer_phases.json')
             if re.fullmatch(r'[0-9]+-transfer_phases\.json', path.name)]
    if len(found) != 1:
        return None
    try:
        value = decode_document(found[0].read_bytes()[:65536])['value']
        number = lambda v: round(float(v), 3) if type(v) in (int, float) else None
        return {action: dict(measured_seconds=number(item.get('measured_seconds')),
                             operation_seconds=number(item.get('operation_seconds')),
                             helper_seconds={str(role)[:32]: {str(op)[:16]: number(s) for op, s in list(ops.items())[:12]}
                                             for role, ops in list(item.get('helper_seconds', {}).items())[:4]})
                for action, item in value.items() if action in ('backup', 'restore')}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


QUALIFICATION_PHASE_LIMIT = 64


def qualification_phase_timings(qualified):
    """Bounded projection of qualify's retained diagnostics: phase, outcome, seconds.

    Reads only <qualified>/rows/diagnostics.json -> product.phase_timings. Every
    other field (logs, refusals, samples) is dropped. Missing, oversized or
    invalid input gives an empty list and never raises.
    """
    import math
    import re
    try:
        limit = rehearsal.MAX_EVIDENCE_BYTES
        path = Path(qualified)/'rows'/'diagnostics.json'
        if path.is_symlink() or not path.is_file():
            return []
        with path.open('rb') as stream:
            raw = stream.read(limit+1)
        if len(raw) > limit:
            return []
        rows = decode_document(raw, limit)['product']['phase_timings']
        if not isinstance(rows, list):
            return []
        result = []
        for item in rows[:QUALIFICATION_PHASE_LIMIT]:
            if not isinstance(item, dict):
                continue
            phase, outcome, seconds = item.get('phase'), item.get('outcome'), item.get('duration_seconds')
            if not (isinstance(phase, str) and re.fullmatch(r'[a-z_]{1,64}', phase)):
                continue
            if not (isinstance(outcome, str) and outcome in ('passed', 'failed')):
                continue
            if type(seconds) not in (int, float) or not math.isfinite(seconds) or seconds < 0:
                continue
            result.append(dict(phase=phase, outcome=outcome, duration_seconds=round(float(seconds), 1)))
        return result
    except Exception:
        return []


class AutomaticPublisher:
    def __init__(self, directory: Path, *, lane: str, versions, retained_layout,
                 candidates=None, synthetic_fixtures=None, cosign='cosign', openssl='openssl',
                 docker_context='colima-fagi-update', platform='linux/amd64', run_id=42,
                 deployment_dirs=None, product_factory=None, deadline=None, acceptance_reserve_seconds=0):
        rehearsal.need(lane in ('product','synthetic'), 'explicit publisher lane required')
        rehearsal.need(lane != 'product' or synthetic_fixtures is None, 'synthetic evidence is not product qualification')
        rehearsal.need(lane != 'synthetic' or candidates is None, 'synthetic lane accepts only labeled fixtures')
        self.directory, self.lane = Path(directory), lane
        self.versions, self.retained_layout = tuple(versions), retained_layout
        rehearsal.need(self.versions and self.versions[0] == retained_layout and len(set(self.versions)) == len(self.versions),
                       'invalid local release sequence')
        self.candidates = copy.deepcopy(candidates or {})
        self.deployment_dirs = {v: Path(p).resolve() for v, p in (deployment_dirs or {}).items()}
        self.product_factory, self.deadline = product_factory, deadline
        rehearsal.need(type(acceptance_reserve_seconds) is int and 0 <= acceptance_reserve_seconds < 21000,
                       'invalid acceptance reserve')
        self.acceptance_reserve_seconds = acceptance_reserve_seconds
        self.fixtures = copy.deepcopy(synthetic_fixtures or {})
        self.cosign = shutil.which(str(cosign)) or str(cosign)
        self.openssl, self.context, self.run_id = str(openssl), docker_context, run_id
        rehearsal.need(platform in rehearsal.SUPPORTED_PLATFORMS,'unreviewed publisher platform')
        self.platform = platform
        self._assets, self._records, self._published, self._prepared = {}, {}, {}, {}
        self._lock = threading.Lock()
        self._server = self._thread = None
        self.requests = []
        self.public_key = self.directory / 'key.pub'
        self.ca_file = self.directory / 'ca.pem'
        self._password = secrets.token_hex(32)

    def _command(self, args, *, timeout=60):
        # package invokes the fixed host cosign by name in its child process.
        env = dict(os.environ, COSIGN_PASSWORD=self._password,
                   PATH=str(Path(self.cosign).parent) + os.pathsep + os.environ.get('PATH', os.defpath))
        if self.deadline is not None:
            remaining = self.deadline-time.monotonic()
            rehearsal.need(remaining > 0, 'native acceptance qualification deadline exhausted')
            timeout = min(timeout, remaining)
        return rehearsal.command(args, cwd=rehearsal.ROOT, env=env, timeout=timeout)

    def __enter__(self):
        rehearsal.need(not self.directory.exists(), 'publisher requires a new private directory')
        self.directory.mkdir(mode=0o700, parents=True)
        try:
            self._command([self.cosign,'generate-key-pair','--output-key-prefix',self.directory/'key'])
            ca_key, leaf_key = self.directory/'ca.key', self.directory/'tls.key'
            ca_config = self.directory/'ca.conf'
            ca_config.write_text('[req]\ndistinguished_name=dn\n[dn]\n[ca]\n'
                'basicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\n'
                'subjectKeyIdentifier=hash\n')
            self._command([self.openssl,'req','-x509','-newkey','rsa:2048','-nodes','-sha256','-days','2',
                           '-config',ca_config,'-extensions','ca',
                           '-subj','/CN=Private updater test CA','-keyout',ca_key,'-out',self.ca_file])
            csr, certificate = self.directory/'tls.csr', self.directory/'tls.pem'
            self._command([self.openssl,'req','-new','-newkey','rsa:2048','-nodes','-sha256',
                           '-subj','/CN=localhost','-keyout',leaf_key,'-out',csr])
            extension = self.directory/'tls.ext'
            extension.write_text('subjectAltName=DNS:localhost,IP:127.0.0.1\n'
                                 'basicConstraints=critical,CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\n'
                                 'extendedKeyUsage=serverAuth\nsubjectKeyIdentifier=hash\n'
                                 'authorityKeyIdentifier=keyid,issuer\n')
            self._command([self.openssl,'x509','-req','-in',csr,'-CA',self.ca_file,'-CAkey',ca_key,
                           '-CAcreateserial','-out',certificate,'-days','2','-sha256','-extfile',extension])
            for path in self.directory.iterdir():
                if path.is_file():
                    path.chmod(0o600)
            publisher = self

            class Handler(BaseHTTPRequestHandler):
                protocol_version = 'HTTP/1.1'

                def log_message(self, *_args):
                    pass

                def do_GET(self):
                    with publisher._lock:
                        publisher.requests.append(self.path)
                        raw = publisher.response(self.path)
                    if raw is None:
                        self.send_response(404); self.send_header('Content-Length','0'); self.end_headers()
                        return
                    etag = '"'+hashlib.sha256(raw).hexdigest()+'"'
                    if self.headers.get('If-None-Match') == etag:
                        self.send_response(304); self.send_header('ETag',etag); self.end_headers()
                        return
                    self.send_response(200)
                    self.send_header('Content-Type','application/json')
                    self.send_header('Content-Length',str(len(raw)))
                    self.send_header('ETag',etag)
                    self.end_headers(); self.wfile.write(raw)

            self._server = ThreadingHTTPServer(('127.0.0.1',0),Handler)
            self._server.daemon_threads = True
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(str(certificate),str(leaf_key))
            self._server.socket = context.wrap_socket(self._server.socket,server_side=True)
            self.source = 'https://127.0.0.1:'+str(self._server.server_port)
            self.api_origin = self.asset_origin = self.source
            self._thread = threading.Thread(target=self._server.serve_forever,daemon=True)
            self._thread.start()
            return self
        except BaseException:
            self.__exit__(None,None,None)
            raise

    def __exit__(self, *_args):
        if self._server:
            if self._thread:
                self._server.shutdown(); self._thread.join(timeout=10)
            self._server.server_close()
        self._server = self._thread = None

    def response(self, path):
        url = urlsplit(path)
        base = '/repos/'+REPOSITORY+'/releases'
        if url.path == base:
            query = parse_qs(url.query)
            if set(query) != {'per_page','page'} or query['per_page'] != ['100']:
                return None
            try:
                page = int(query['page'][0])
            except (ValueError,IndexError):
                return None
            if page < 1:
                return None
            records = sorted(self._records.values(),key=lambda r:parse_version(r['tag_name']),reverse=True)
            return canonical_json(records[(page-1)*100:page*100])
        if url.query:
            return None
        if url.path.startswith(base+'/tags/'):
            record = self._records.get(url.path[len(base+'/tags/'):])
            return canonical_json(record) if record else None
        latest = '/'+REPOSITORY+'/releases/latest/download/'
        if url.path.startswith(latest):
            tags = [tag for tag in self._records if '-' not in tag]
            if not tags:
                return None
            tag = max(tags,key=parse_version)
            return self._assets.get('/'+REPOSITORY+'/releases/download/'+tag+'/'+url.path[len(latest):])
        return self._assets.get(url.path)

    def discovery(self, cache):
        from deploy.update.trust import Verifier
        settings = load_settings(self.directory, overrides={
            'FUTURE_AGI_UPDATE_COSIGN_PUBLIC_KEY':str(self.public_key),
            'FUTURE_AGI_UPDATE_COSIGN_OFFLINE':'true'}, environ={})
        verifier = Verifier(settings,host_only=True,which=lambda name: self.cosign if name=='cosign' else None)
        context = ssl.create_default_context(cafile=str(self.ca_file))
        transport = functools.partial(http_get,ssl_context=context)
        return ReleaseDiscovery(HttpCache(cache,transport=transport),verifier,api_origin=self.source,
                                asset_origin=self.source,source_identity=self.source)

    def prepare(self, version):
        """Qualify before starting acceptance, without exposing the release.

        Qualification owns a disposable product stack. Never run that stack beside
        the enrolled installation. Once enrolled, publish() only changes HTTPS
        visibility; it cannot sign, qualify, or change any installation file.
        """
        rehearsal.need(self._server is not None and version in self.versions,'unknown local release')
        if version in self._prepared:
            expected = self.fixtures.get(version) if self.lane=='synthetic' else self.candidates.get(version)
            rehearsal.need(self._prepared[version]['inputs'] == canonical_json(expected),'immutable local release changed')
            return
        inputs = self.fixtures.get(version) if self.lane=='synthetic' else self.candidates.get(version)
        rehearsal.need(inputs is not None,'frozen candidate missing')
        output = self.directory / version
        output.mkdir(mode=0o700)
        proof = None
        qualification_seconds = None
        if self.lane == 'synthetic':
            rehearsal.need(set(inputs)=={'manifest','proof','purpose'} and inputs['purpose']=='SYNTHETIC-TRANSPORT-ONLY',
                           'synthetic fixture must be labeled')
            manifest = validate_manifest(inputs['manifest'])
            proof = canonical_json(inputs['proof']) if inputs['proof'] is not None else None
        else:
            manifest = validate_manifest(inputs)
            position = self.versions.index(version)
            rehearsal.need(all(v in self._prepared for v in self.versions[:position]),
                           'prepare releases in predecessor order')
            if position:
                from scripts.update_rehearsal_shipping import copy_retained_files
                previous = self._prepared[self.versions[position-1]]
                retained = output/'retained-deployment'; retained.mkdir(mode=0o700)
                source_dir = self.deployment_dirs.get(self.retained_layout)
                rehearsal.need(source_dir is not None,'retained A deployment directory required')
                execution = self._prepared[self.retained_layout]['manifest']['deployment']
                copy_retained_files(source_dir, retained, execution)
                (retained/'source-manifest.json').write_bytes(previous['assets'][MANIFEST_ASSET])
                (retained/'source-manifest.sigstore.json').write_bytes(previous['assets'][BUNDLE_ASSET])
                if PROOF_ASSET in previous['assets']:
                    (retained/'source-compatibility.json').write_bytes(previous['assets'][PROOF_ASSET])
                target = retained/'target-manifest.json'; target.write_bytes(canonical_json(manifest))
                source_component = previous['manifest']['components']['standalone']
                target_component = manifest['components']['standalone']
                script = rehearsal.ROOT/'scripts/rehearse_update_compatibility.py'
                qualified = output/'qualification'
                # Each in-job qualification leaves the installed-scheduler
                # scenarios their reserve; an overrun fails here, attributably.
                qualify_timeout = 19800
                if self.deadline is not None:
                    qualify_timeout = min(qualify_timeout,
                        self.deadline-time.monotonic()-self.acceptance_reserve_seconds)
                    rehearsal.need(qualify_timeout > 0, 'qualification would consume the acceptance reserve')
                started = time.monotonic()
                self._command([sys.executable,'-I',script,'qualify',
                    '--source-ref',source_component['image']+'@'+source_component['digest'],
                    '--target-ref',target_component['image']+'@'+target_component['digest'],
                    '--platform',self.platform,'--deployment-dir',retained,
                    '--reference-scale','registered-100k','--boot-timeout','4200',
                    '--docker-context',self.context,'--public-key',self.public_key,
                    '--run-id',str(self.run_id),'--out',qualified], timeout=qualify_timeout)
                qualification_seconds = time.monotonic()-started
                # A refusal is a hard error, never a synthetic/notify-only success.
                packaged = output/'package'
                self._command([sys.executable,'-I',script,'package','--rows',qualified,
                    '--target',target,'--public-key',self.public_key,'--key',self.directory/'key.key',
                    '--out',packaged,'--run-id',str(self.run_id)], timeout=300)
                proof = (packaged/PROOF_ASSET).read_bytes()
                manifest = decode_document((packaged/MANIFEST_ASSET).read_bytes())
            else:
                rehearsal.need(manifest.get('compatibility',{}).get('automatic_apply') is not True,
                               'initial release cannot self-certify')
        rehearsal.need(manifest['version']==version,'candidate version mismatch')
        if manifest.get('compatibility',{}).get('validation') is not None:
            rehearsal.need(proof is not None,'required proof missing')
            validate_release_proof(proof,manifest,repository=REPOSITORY)
        else:
            rehearsal.need(proof is None,'uncertified candidate cannot carry proof')
        path, bundle = output/MANIFEST_ASSET, output/BUNDLE_ASSET
        packager.write_pair(((path,canonical_json(manifest)),))
        self._command([self.cosign,'sign-blob','--yes','--key',self.directory/'key.key',
                       '--tlog-upload=false','--use-signing-config=false','--bundle',bundle,path])
        # Use the host's existing explicit local-key trust implementation, not
        # a permissive TLS mode or a fixture replacement of verification.
        from deploy.update.trust import FetchedManifest
        verifier = self.discovery(output/'verification-cache').verifier
        verification = verifier.verify(FetchedManifest(self.source,output,path,path.read_bytes(),manifest,bundle))
        rehearsal.need(verification.verified,'local host signature verification failed')
        assets = ({PROOF_ASSET:proof} if proof is not None else {})
        assets.update({BUNDLE_ASSET:bundle.read_bytes(),MANIFEST_ASSET:path.read_bytes()})
        self._prepared[version] = dict(inputs=canonical_json(inputs), manifest=manifest, assets=assets)
        if self.lane == 'product' and proof is not None:
            row = self.transition(self.versions[position-1], version)
            from deploy.tests.update_e2e.admission_diagnostics import reference_summary, failure_category, envelope
            try:
                reference = reference_summary(row)
            except Exception as error:
                reference = dict(envelope(), error=failure_category(error))
            # Sanitized bounded reference only; never upload the private proof.
            (output/'migration-reference.json').write_bytes(canonical_json(reference))
            (output/'package-result.json').write_bytes(canonical_json(dict(schema_version=1,
                status='passed', source_version=self.versions[position-1], target_version=version,
                platform=self.platform, qualification_seconds=qualification_seconds,
                manifest_sha256=hashlib.sha256(assets[MANIFEST_ASSET]).hexdigest(),
                proof_sha256=hashlib.sha256(proof).hexdigest(),
                migration_plan_count=row['migration_evidence']['target_pending_plan_count'],
                full_product_qualification=True, test_key_only=True,
                # Signed admission inputs and private per-role timing: numbers only.
                transfer_reference={name: row[name] for name in ('backup_measurement', 'restore_measurement')},
                transfer_phases=transfer_phases(output/'qualification'),
                # Closed fields only: phase token, passed/failed, rounded seconds.
                qualification_phases=qualification_phase_timings(output/'qualification'))))

    def transition(self, source_version, target_version):
        """Return the exact qualified row for this retained-layout transition."""
        prepared = self._prepared[target_version]
        proof = validate_release_proof(prepared['assets'][PROOF_ASSET], prepared['manifest'], repository=REPOSITORY)
        execution = self._prepared[self.retained_layout]['manifest']['deployment']
        source = self._prepared[source_version]['manifest']
        from deploy.update.manifest import manifest_hash
        rows = [row for row in proof['predecessors'] if row['predecessor']['version'] == source_version
                and row['predecessor']['manifest_hash'] == manifest_hash(source)
                and row['predecessor']['platform'] == self.platform
                and row['execution_deployment'] == execution]
        rehearsal.need(len(rows) == 1, 'exact qualified acceptance transition required')
        return copy.deepcopy(rows[0])

    def publish(self, version):
        rehearsal.need(self._server is not None and version in self.versions,'unknown local release')
        if self.lane == 'synthetic':
            self.prepare(version)
        rehearsal.need(version in self._prepared,'product releases must qualify before acceptance starts')
        prepared = self._prepared[version]
        expected = self.fixtures.get(version) if self.lane=='synthetic' else self.candidates.get(version)
        rehearsal.need(prepared['inputs'] == canonical_json(expected),'immutable local release changed')
        with self._lock:
            if version in self._published:
                return
            assets = prepared['assets']
            prefix = '/'+REPOSITORY+'/releases/download/'+version+'/'
            rehearsal.need(not any(prefix+name in self._assets for name in assets),'release assets already exist')
            self._assets.update({prefix+name:raw for name,raw in assets.items()})
            self._records[version] = {'tag_name':version,'draft':False,'prerelease':'-' in version,
                'assets':[{'name':name} for name in assets]}
            self._published[version] = prepared['inputs']

    def hide_releases(self):
        """Reset only channel visibility between fully cleaned-up scenarios.

        Immutable test-key packages, qualification evidence, CA and trust key
        stay unchanged. Callers must deactivate the preceding installation first.
        This is not an updater tick or a way to alter an enrolled installation.
        """
        rehearsal.need(self._server is not None, 'publisher is not running')
        with self._lock:
            self._assets.clear()
            self._records.clear()
            self._published.clear()

    def new_checkout(self, name):
        rehearsal.need(self.lane=='product' and self.product_factory is not None,'real ProductHarness required')
        rehearsal.need(all(v in self._prepared for v in self.versions),'qualify all releases before installing A')
        checkout = self.product_factory(self, name)
        if len(self.versions) > 1:
            # A host the first hop's proof certifies runs the dependency digests
            # that proof locked. Install them by digest; the updater's own
            # admission still compares the running images with the proof.
            checkout.dependency_lock = tuple(
                self.transition(self.versions[0], self.versions[1])['dependencies'])
        return checkout

    def seed_and_check(self, checkout):
        rehearsal.need(self.lane=='product','synthetic transport is not product data qualification')
        from deploy.tests.update_e2e.real_automatic import ProductHarness
        rehearsal.need(isinstance(checkout, ProductHarness),'real ProductHarness required')
        return checkout.seed_and_check()
