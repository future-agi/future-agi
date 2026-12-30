#!/usr/bin/env python3
"""Nonpublishing native acceptance entrypoint. --plan is daemon/network free.

Historical products are frozen from real registry descriptors and tag deployment
DATA; missing update assets are generated locally, never assumed to exist. Chart
DATA is packaged as a real local OCI artifact, not a fictitious GHCR release.
PR components are built as OCI directories and pushed only to a runner-local
Docker Hub mirror, then pulled by their normal names to establish RepoDigests.
Qualification/packaging belong to the shipping producer CLI.
Current producer incompleteness is a HARD failure, never a passing acceptance.
Private keys, API credentials, env files and DB evidence must not be uploaded.
"""
from __future__ import annotations

import argparse
import configparser
import gzip
import hashlib
from datetime import datetime, timezone
from http.client import HTTPException
import io
import json
import math
import time
import os
from pathlib import Path
import posixpath
import re
import shlex
import subprocess
import sys
import tarfile
import threading
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[3]
if str(ROOT) not in sys.path:
    sys.path.insert(0,str(ROOT))

from deploy.tests.update_e2e.real_automatic import (
    CONTEXT, failed_command_class, home_path, native_ci, redacted_tail, tail_operation)
from deploy.tests.update_e2e.oci_registry import DockerHubMirror, MIRROR_HOST, OCIRegistry, REGISTRY_IMAGE
from deploy.update.crossing import CROSSING, GUIDE, TOOL, crosses
from deploy.update.manifest import (COMPONENT_REPOSITORIES, COMPONENT_TAG_SUFFIX, PRODUCT,
                                    canonical_json, deployment_hashes, hash_path, parse_version,
                                    read_deployment_file_list, read_upgrade_floor, parse_image_ref, is_version, validate_manifest)
from scripts.generate_update_manifest import apply_release_policy

# Counted from the acceptance step, not the job start: finish before the
# 355-minute job ceiling while leaving the setup steps (checkout, mirror,
# Buildx: a few minutes), deactivation/compose teardown and artifact upload.
JOB_SECONDS = 20400

BUILDS = (
    ('backend','futureagi','futureagi/Dockerfile.oss', ('IMAGE_VARIANT=slim',)),
    ('frontend','frontend','frontend/Dockerfile', ()),
    ('fi_collector','fi-collector','fi-collector/Dockerfile', ()),
    ('agentcc_gateway','agentcc-gateway','agentcc-gateway/Dockerfile', ()),
    ('standalone','deploy/standalone','deploy/standalone/Dockerfile', ()),
)
# Where fi-collector/Dockerfile installs the binary that deploy/standalone/Dockerfile copies.
COLLECTOR_BINARY = 'usr/local/bin/fi-collector'


RELEASE_API = 'https://api.github.com/repos/future-agi/future-agi/releases/'
RELEASE_TOKEN_ENV = 'FAGI_UPDATE_RELEASE_TOKEN'
# Manual Update CI dispatch only: upgrade from this published stable tag instead
# of the latest release, to rehearse a transition whose migrations the latest
# release already contains. Unset for pull requests and the nightly run.
UPGRADE_SOURCE_ENV = 'FAGI_UPDATE_E2E_UPGRADE_SOURCE'
# A release is tagged and announced before its images exist: the release
# workflow builds and pushes them afterwards (more than seven hours for
# v1.59.1). Until then nobody can install the newest release, and a rehearsal
# that starts from it fails in its first minute. For this long after the
# newest release was published, the rehearsal starts from the release before
# it while the newest has no complete image set. After that a release without
# images is broken, and the rehearsal fails on it.
SOURCE_IMAGE_GRACE_SECONDS = 24*60*60


# The Standalone object store each release's supervisord.conf runs: MinIO up to
# v1.68, then the launcher for VersityGW (deploy/standalone/bin/objects-store).
OBJECT_STORE_CONF = 'deploy/standalone/supervisord.conf'
OBJECT_STORE_LAUNCHER = '/opt/futureagi/bin/objects-store'


def object_store_program(text):
    """'minio', 'launcher', or None: what [program:objects] runs in `text`.

    Read from the program a release runs, never by searching for "minio": the
    launcher's own arguments name /minio/health/live. Anything unreadable is
    None, which keeps the ordinary legs.
    """
    if not isinstance(text, str):
        return None
    parser = configparser.RawConfigParser(strict=False)
    try:
        parser.read_string(text)
        command = shlex.split(parser.get('program:objects', 'command'))
    except (configparser.Error, ValueError):
        return None
    if command[:2] == ['minio', 'server']:
        return 'minio'
    if command[:1] == [OBJECT_STORE_LAUNCHER]:
        return 'launcher'
    return None


def text_file(path):
    """The file as text, or None when it is absent or unreadable."""
    try:
        return path.read_text()
    except (OSError, UnicodeDecodeError):
        return None


def checkout_file(name):
    """This checkout's file as text, or None when it is absent or unreadable."""
    return text_file(ROOT/name)


def compose_services(text):
    """The service names of one of our Compose files, or an empty set when it is unreadable.

    Stdlib only, like the rest of this entrypoint. An unreadable file keeps the ordinary legs, whose own
    validate_model refuses an unsupported service set.
    """
    found, inside = set(), False
    for line in text.splitlines() if isinstance(text, str) else ():
        if re.match(r'\S', line) and not line.startswith('#'):
            inside = line.split('#')[0].rstrip() == 'services:'
        elif inside and (name := re.fullmatch(r'  ([A-Za-z0-9][\w.-]*):\s*(?:#.*)?', line)):
            found.add(name[1])
    return frozenset(found)


def trajectdb_crossing(source_compose, candidate_compose):
    """Whether a leg would go from a ClickHouse release to TrajectDB, by the updater's own rule.

    Once the source is a TrajectDB release this is False and the legs are the ordinary legs again.
    """
    return crosses(compose_services(source_compose), compose_services(candidate_compose))


def minio_crossing(source_conf, candidate_conf):
    """Whether the leg crosses from a MinIO release to the launcher.

    Until deploy/standalone/migrate-object-store runs, the launcher refuses
    MinIO's files and the app's health check fails; no automatic update runs
    it (INSTALLATION.md, Upgrading). Once the source runs the launcher too,
    this is False and the legs are the ordinary legs again. Every release that
    bundled MinIO also ran ClickHouse, so trajectdb_crossing ends such a leg
    before this is asked.
    """
    return (object_store_program(source_conf) == 'minio'
            and object_store_program(candidate_conf) == 'launcher')


# While the switch holds, a refusal of exactly this shape is the documented
# manual crossing, not a product failure: the candidate migrated the seeded
# data and stayed up, only its health check never passed (the launcher keeps
# it failing until migrate-object-store runs), and the source came back. It
# is never a pass and never evidence for a proof.
MANUAL_BY_DESIGN = 'manual_by_design'


class ManualByDesign(int):
    """A refused qualification's own exit code, named as the manual crossing.

    The leg exits with it, non-zero, never 0: a green job reads as a
    successful update to every reader, and the job's proof steps run on
    success() without reading summary.json. Red with this name, they skip.
    `summary` is what summary.json adds; without it, the MinIO crossing's.
    """

    def __new__(cls, code, **summary):
        self = super().__new__(cls, code if code else 1)
        self.summary = summary or dict(guide=MANUAL_CROSSING_GUIDE, hidden_probes=list(HIDDEN_PROBES))
        return self


MANUAL_CROSSING_GUIDE = 'INSTALLATION.md \u203a Upgrading'
# A workflow-command title: no ':' or ','.
MANUAL_BY_DESIGN_TITLE = 'Manual by design (expected while the source bundles MinIO)'
TRAJECTDB_CROSSING_TITLE = 'Manual by design (expected while the source runs ClickHouse)'
# The app's health check also probes these; while the launcher alone keeps it
# failing, a fault in any of them cannot be seen.
HIDDEN_PROBES = ('api', 'collector', 'gateway', 'ui')
# What a release that bundled MinIO ran; not this release's STANDALONE_SERVICES.
MINIO_RELEASE_SERVICES = frozenset({'app', 'postgres', 'clickhouse'})
# The refusal comes after the source snapshot, before any other suite ran.
SOURCE_ONLY_SUITES = {'source_snapshot': 'passed', 'migration_forward': 'unrun', 'target_readiness': 'unrun',
                      'backup_integrity': 'unrun', 'failure_restore': 'unrun', 'interruption_restore': 'unrun'}
# The candidate's samples from its first post-migration phase on must span
# the producer's readiness wait (restore_policy, update_rehearsal_milestone.py)
# less one gap between samples at each end: the producer samples every 30 s
# and one sample takes at most 15 s. A leg cut short or a crash right after
# one "ready" sample stays red. A fault in the last gap before the refusal
# can still carry the name; the leg is red either way.
SAMPLE_GAP_SECONDS = 45
# The wait starts at api or ready (deploy/update/readiness.py); earlier boot
# phases still count as migrating there, so they never count toward it here.
POST_MIGRATION_PHASES = ('api', 'ready')


def _sample_ids(sample):
    """The sample's three container IDs (docker stats), or None."""
    stats = sample.get('stats')
    if not isinstance(stats, list) or len(stats) != 3:
        return None
    ids = frozenset(row.get('ID') for row in stats if isinstance(row, dict))
    if len(ids) != 3 or not all(isinstance(value, str) and re.fullmatch('[0-9a-f]{12,64}', value)
                                for value in ids):
        return None
    return ids


def _sample_containers(sample):
    containers = sample.get('containers')
    if (not isinstance(containers, dict) or set(containers) != MINIO_RELEASE_SERVICES
            or not all(isinstance(row, dict) for row in containers.values())):
        return None
    return containers


def _readiness_wait_seconds():
    """The producer's readiness wait for the candidate, or None."""
    try:
        from scripts.update_rehearsal_milestone import restore_policy
        wait = restore_policy().wait_timeout_seconds
    except (ImportError, AttributeError, TypeError):
        return None
    # A wait no longer than two sample gaps would ask for no span at all.
    if type(wait) in (int, float) and math.isfinite(wait) and wait > 2*SAMPLE_GAP_SECONDS:
        return wait
    return None


def _phase(sample):
    bootstrap = sample.get('bootstrap')
    return bootstrap.get('phase') if isinstance(bootstrap, dict) else None


def _in_time_order(samples):
    """Every sample has a finite monotonic time, none earlier than the last."""
    times = [sample.get('monotonic') for sample in samples]
    return (all(type(value) in (int, float) and math.isfinite(value) for value in times)
            and times == sorted(times))


def _steady(row, health):
    return (row.get('status') == 'running' and row.get('health') == health
            and type(row.get('restart_count')) is int and row['restart_count'] == 0
            and type(row.get('exit_code')) is int and row['exit_code'] == 0
            and row.get('oom_killed') is False)


def manual_by_design(diagnostic):
    """Whether a qualification refusal is the manual MinIO crossing, exactly.

    Only fields the producer writes (qualification/diagnostics.json), never
    its log lines. The samples fall into groups by their three container IDs:
    the source, the candidate, then the restored source, whose IDs are the
    ones stack_inspect names. All of these must hold, else the leg stays red:
    1. the refusal is readiness_failed at migration readiness, with no failed
       assertion and only the source snapshot run;
    2. the candidate's boot status reached "ready" and every later sample
       still read it, over the producer's readiness wait less two sample
       gaps (SAMPLE_GAP_SECONDS) from its first post-migration sample;
    3. under the candidate the app kept running without a restart, exit or
       OOM kill and with its health check still "starting", and Postgres and
       ClickHouse stayed healthy;
    4. the restore finished and the source's three containers are healthy;
    5. exactly three sets of containers, in time order.
    """
    try:
        failure = diagnostic['failure']
        product = diagnostic['product']['product']
        if (failure.get('refusal_code') != 'readiness_failed'
                or failure.get('stage') != 'migration_readiness_and_failure_restore'
                or 'failed_assertion' not in failure or failure['failed_assertion'] is not None
                or failure.get('suites') != SOURCE_ONLY_SUITES):
            return False
        checkpoint = product['backup_checkpoint']
        if not (checkpoint.get('direction') == 'restore_decided' and checkpoint.get('phase') == 'restored'
                and checkpoint.get('sealed') is True and checkpoint.get('pending_operation') is None):
            return False
        inspect = product['stack_inspect']
        if not isinstance(inspect, dict) or set(inspect) != MINIO_RELEASE_SERVICES:
            return False
        restored = set()
        for row in inspect.values():
            state = row['State']
            if not (row.get('HealthStatus') == 'healthy'
                    and type(row.get('RestartCount')) is int and row['RestartCount'] == 0
                    and state.get('Status') == 'running'
                    and type(state.get('ExitCode')) is int and state['ExitCode'] == 0
                    and state.get('OOMKilled') is False
                    and isinstance(row.get('Id'), str) and re.fullmatch('[0-9a-f]{64}', row['Id'])):
                return False
            restored.add(row['Id'])
        if len(restored) != 3:
            return False
        samples = product['resources']
        if not isinstance(samples, list) or not _in_time_order(samples):
            return False
        groups = []
        for sample in samples:
            ids = _sample_ids(sample) if isinstance(sample, dict) else None
            if ids is None or _sample_containers(sample) is None:
                return False
            if groups and groups[-1][0] == ids:
                groups[-1][1].append(sample)
            else:
                groups.append((ids, [sample]))
        # Source, candidate, restored source; no set of containers comes back.
        if len(groups) != 3 or len({ids for ids, _ in groups}) != len(groups):
            return False
        last_ids, last_samples = groups[-1]
        if {next((full for full in restored if full.startswith(short)), None) for short in last_ids} != restored:
            return False
        if not all(_steady(row, 'healthy') for row in _sample_containers(last_samples[-1]).values()):
            return False
        candidate = groups[-2][1]
        phases = [_phase(sample) for sample in candidate]
        if 'ready' not in phases or any(phase != 'ready' for phase in phases[phases.index('ready'):]):
            return False
        watched = next(sample for sample in candidate if _phase(sample) in POST_MIGRATION_PHASES)
        wait = _readiness_wait_seconds()
        if wait is None or candidate[-1]['monotonic'] - watched['monotonic'] < wait - 2*SAMPLE_GAP_SECONDS:
            return False
        for sample in candidate:
            containers = _sample_containers(sample)
            if not (_steady(containers['app'], 'starting') and _steady(containers['postgres'], 'healthy')
                    and _steady(containers['clickhouse'], 'healthy')):
                return False
        return True
    except (KeyError, TypeError, AttributeError):
        return False


def _warn_manual_by_design(title, text):
    """One titled workflow warning, and the same words in the job summary when there is one."""
    print('::warning title=' + title + '::' + text, flush=True)
    step_summary = os.environ.get('GITHUB_STEP_SUMMARY')
    if step_summary:
        try:
            with open(step_summary, 'a', encoding='utf-8') as job_summary:
                job_summary.write('### ' + title + '\n\nReal automatic acceptance: manual by design. ' + text + '\n')
        except OSError:
            pass


def report_trajectdb_crossing(out, version):
    """Name the crossing and end the run: nothing is built, installed or qualified. Red, never a pass."""
    (out/'failure.json').write_bytes(canonical_json(dict(
        status=MANUAL_BY_DESIGN, reason=CROSSING, qualification_evidence=False, automatic_case_ran=False,
        source_version=version, guide=GUIDE)))
    _warn_manual_by_design(TRAJECTDB_CROSSING_TITLE,
        version + ' keeps its traces, scores and metrics in ClickHouse and this checkout reads TrajectDB only. '
        'Moving them is manual (' + GUIDE + ', ' + TOOL + '); bin/update refuses it and no automatic update runs it. '
        'Nothing was built, installed or qualified. The leg is red by design, never a pass.')
    return ManualByDesign(1, guide=GUIDE, crossing=CROSSING)


def report_qualification_refusal(out, returncode, *, crossing):
    """Surface the producer's fixed refusal; the status the leg ends with.

    Only closed producer fields, never arbitrary stderr or secret command
    output. A refusal stays RED with `returncode`; while the switch holds,
    the manual MinIO crossing is named (ManualByDesign, same code).
    """
    for path in out.glob('acceptance/fagi-upd-e2e-real-publisher-*/v*/qualification/diagnostics.json'):
        if path.is_symlink() or path.stat().st_size > 1024*1024:
            continue
        try:
            diagnostic = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        failure = diagnostic.get('failure') if isinstance(diagnostic, dict) else None
        code = failure.get('refusal_code') if isinstance(failure, dict) else None
        if not (isinstance(code, str) and re.fullmatch(r'[a-z][a-z0-9_]{0,63}', code)):
            continue
        # Closed producer fields only: code, stage and per-suite state.
        summary = dict(status='failed', reason=code, qualification_evidence=False)
        if re.fullmatch(r'v[0-9]{1,4}\.[0-9]{1,4}\.[0-9]{1,6}', path.parent.parent.name):
            summary['target_version'] = path.parent.parent.name
        suites = failure.get('suites')
        if isinstance(suites, dict) and all(isinstance(k, str) and re.fullmatch(r'[a-z_]{1,40}', k)
                and v in ('passed', 'failed', 'incomplete', 'unrun') for k, v in suites.items()):
            summary['suites'] = suites
        for key in ('phase', 'active_suite'):
            if isinstance(failure.get(key), str) and re.fullmatch(r'[a-z_]{1,64}', failure[key]):
                summary[key] = failure[key]
        if crossing and manual_by_design(diagnostic):
            summary.update(status=MANUAL_BY_DESIGN, automatic_case_ran=False,
                           guide=MANUAL_CROSSING_GUIDE, hidden_probes=list(HIDDEN_PROBES))
            (out/'failure.json').write_bytes(canonical_json(summary))
            text = ('The source runs MinIO and the candidate the new object store, which serves only after '
                    'deploy/standalone/migrate-object-store (' + MANUAL_CROSSING_GUIDE + '); no automatic update '
                    'runs it. The candidate migrated, stayed up and the source was restored; the automatic case '
                    'did not run. Its other health probes (' + ', '.join(HIDDEN_PROBES) + ') are hidden while this '
                    'holds. The leg is red by design, never a pass.')
            _warn_manual_by_design(MANUAL_BY_DESIGN_TITLE, text)
            return ManualByDesign(returncode)
        (out/'failure.json').write_bytes(canonical_json(summary))
        print('real automatic acceptance refused by qualification: '+code, file=sys.stderr)
        break
    return returncode


class _NoReleaseRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Refuse even same-origin redirects: metadata is never an asset download.
        return None


def get_json(url):
    # Validate the raw spelling, before urllib can normalize controls, userinfo,
    # ports or path escapes. Only our two stable release-metadata routes qualify.
    if not isinstance(url, str) or not url.startswith(RELEASE_API):
        raise ValueError('unsupported release metadata URL')
    endpoint = url[len(RELEASE_API):]
    if endpoint != 'latest' and not (endpoint.startswith('tags/') and
            is_version(endpoint[5:]) and parse_version(endpoint[5:])[3] == 2):
        raise ValueError('unsupported release metadata URL')
    # This step-scoped read-only Actions credential is not an app/updater token.
    # No fallback to an operator's GH_TOKEN/GITHUB_TOKEN or credential helper.
    token = os.environ.get(RELEASE_TOKEN_ENV, '')
    if token and (len(token) > 4096 or not re.fullmatch(r'[A-Za-z0-9._~+/-]+=*', token)):
        raise ValueError('invalid release metadata credential')
    request = Request(url, headers={'Accept': 'application/json'})
    if token:
        request.add_unredirected_header('Authorization', 'Bearer '+token)
    try:
        # The default HTTPS handler retains certificate and hostname validation.
        with build_opener(ProxyHandler({}), _NoReleaseRedirects()).open(request, timeout=60) as response:
            raw = response.read(8*1024*1024+1)
    except HTTPError as error:
        error.close()
        # Never retain server reason/body/Location or exception chains: they may
        # reflect credentials, and main writes the exception to failure.json.
        raise RuntimeError('release metadata HTTP request failed (status %d)' % error.code) from None
    except (OSError, HTTPException, ValueError):
        raise RuntimeError('release metadata request failed') from None
    if len(raw) > 8*1024*1024:
        raise ValueError('release response exceeds bound')
    try:
        return json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError('invalid release metadata JSON') from None


def command_environment():
    # Both native command execution and the unittest/qualify/package subtree
    # otherwise inherit os.environ; stripping only at the app layer is too late.
    return {key: value for key, value in os.environ.items() if key != RELEASE_TOKEN_ENV}


# Job-log progress markers. The unittest child's output goes to test-output.log,
# so only this process can show progress. Each line is a fixed prefix plus
# closed tokens and numbers computed here: never argv, paths, stderr or
# exception text.
HEARTBEAT_SECONDS = 300
# A snapshot older than two heartbeats no longer says what runs now.
PHASE_STALE_SECONDS = 2*HEARTBEAT_SECONDS
PHASE_READ_BYTES = 16*1024*1024
PHASE_SNAPSHOT_ROOT = ('acceptance/fagi-upd-e2e-real-publisher-*/v*/qualification/'
                       'milestones/qualification/*/')
# The interruption suite writes its snapshots one directory deeper.
PHASE_SNAPSHOTS = (PHASE_SNAPSHOT_ROOT+'diagnostics.json',
                   PHASE_SNAPSHOT_ROOT+'interruption-*/diagnostics.json')
# Closed vocabulary: the qualification operations, the milestone STAGES and
# BOUNDED_MILESTONES, and the shipping driver's own phase names. Any other
# value is printed as 'other'.
KNOWN_PHASES = frozenset((
    'assemble_authenticated_source', 'install_and_boot_source', 'seed_product_witnesses',
    'observe_authenticated_source', 'prefetch_exact_target', 'probe_pending_scope',
    'seed_registered_reference', 'source_snapshot', 'verify_cold_hold',
    'recheck_cold_target_plan', 'source_assertions', 'migration_readiness_and_failure_restore',
    'interruption_restore', 'backup_integrity', 'capture_complete_evidence',
    'assemble_retained_a', 'install_and_boot_a', 'seed_and_enumerate', 'observe_source',
    'target_readiness', 'failure_restore',
    'provision_and_first_boot', 'source_compose_up', 'source_first_boot',
))


def progress(line):
    """Print one fixed-format marker; a closed or broken stream is ignored."""
    try:
        print('update-e2e: '+line, file=sys.stderr, flush=True)
    except Exception:
        pass


def active_phase(out):
    """active_phase of the newest qualification milestone snapshot.

    'running' when there is no fresh, readable snapshot with a string
    active_phase; 'other' when that string is not a known phase name.
    """
    try:
        newest = None
        for pattern in PHASE_SNAPSHOTS:
            for path in Path(out).glob(pattern):
                try:
                    if path.is_symlink() or not path.is_file():
                        continue
                    stamp = path.stat().st_mtime
                except OSError:
                    continue
                if newest is None or stamp > newest[0]:
                    newest = (stamp, path)
        if newest is None:
            return 'running'
        # File times are wall-clock times. A stale snapshot is not the phase now.
        if not time.time()-newest[0] <= PHASE_STALE_SECONDS:
            return 'running'
        with newest[1].open('rb') as stream:
            raw = stream.read(PHASE_READ_BYTES+1)
        if len(raw) > PHASE_READ_BYTES:
            return 'running'
        # Written in place while qualification runs: a partial read is expected.
        value = json.loads(raw)
        phase = value.get('active_phase') if isinstance(value, dict) else None
        if isinstance(phase, str):
            return phase if phase in KNOWN_PHASES else 'other'
    except Exception:
        pass
    return 'running'


class Heartbeat:
    """Daemon thread: '+<seconds>s phase=<token>' every HEARTBEAT_SECONDS until stop()."""
    def __init__(self, out, started):
        self._out, self._started = out, started
        self._interval = HEARTBEAT_SECONDS
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name='update-e2e-heartbeat', daemon=True)
        try:
            self.thread.start()
        except Exception:
            # Progress is optional: a thread that cannot start never fails the run.
            self.thread = None

    def _run(self):
        try:
            while not self._stop.wait(self._interval):
                phase = active_phase(self._out)
                if self._stop.is_set():
                    break
                progress('+%ds phase=%s' % (int(time.monotonic()-self._started), phase))
        except Exception:
            pass

    def stop(self):
        self._stop.set()
        if self.thread is not None:
            self.thread.join(timeout=10)


def layout_file_sha256(layout, name):
    """sha256 of one regular file in a single-image OCI layout, read from its layers.

    Nothing is run. Layers are read from the top: the first layer holding the
    path as a regular file wins, and a whiteout or opaque marker on the path or
    an ancestor directory hides every lower layer. Base layers below the hit
    are not read.
    """
    blobs = Path(layout)/'blobs/sha256'
    def blob(descriptor):
        digest = descriptor.get('digest') if isinstance(descriptor,dict) else None
        if not isinstance(digest,str) or not re.fullmatch(r'sha256:[0-9a-f]{64}',digest):
            raise ValueError('invalid OCI descriptor')
        return blobs/digest[7:]
    document = json.loads((Path(layout)/'index.json').read_bytes())
    for _ in range(8):
        if not isinstance(document,dict) or 'layers' in document:
            break
        manifests = document.get('manifests')
        if not isinstance(manifests,list) or len(manifests) != 1:
            raise ValueError('single-image OCI layout required')
        document = json.loads(blob(manifests[0]).read_bytes())
    if not isinstance(document,dict) or not isinstance(document.get('layers'),list):
        raise ValueError('OCI image manifest required')
    parts = name.split('/')
    removed = {'/'.join(parts[:i]+['.wh.'+parts[i]]) for i in range(len(parts))}
    removed |= {'/'.join(parts[:i]+['.wh..wh..opq']) for i in range(1,len(parts))}
    for layer in reversed(document['layers']):
        media = layer.get('mediaType','') if isinstance(layer,dict) else ''
        if media.endswith(('.tar+gzip','.tar.gzip')):
            mode = 'r|gz'
        elif media.endswith('.tar'):
            mode = 'r|'
        else:
            raise ValueError('unsupported OCI layer media type')
        hit, cleared = None, False
        with blob(layer).open('rb') as stream, tarfile.open(fileobj=stream,mode=mode) as archive:
            for member in archive:
                path = posixpath.normpath(member.name).lstrip('/')
                if path in removed:
                    cleared = True
                elif path == name:
                    if not member.isfile():
                        raise ValueError('image path is not a regular file: '+name)
                    digest = hashlib.sha256()
                    with archive.extractfile(member) as source:
                        chunk = source.read(1024*1024)
                        while chunk:
                            digest.update(chunk)
                            chunk = source.read(1024*1024)
                    hit = digest.hexdigest()
        if hit is not None:
            return hit
        if cleared:
            break
    raise ValueError('image path is absent: '+name)


def plan(mode):
    return dict(schema_version=1, mode=mode, platform='linux/amd64', context=CONTEXT,
        versions=['v1.53.0','v1.54.0','v1.55.0'] if mode == 'a-b-c' else ['latest-stable','PR-build'],
        historical_inputs='real image descriptors and tag deployment data; local test manifests/proofs, no historical update assets',
        chart='historical source chart packaged into private GET-only OCI transport; no GHCR publication',
        scheduler='setup-installed current-user cron; never test-driven ticks',
        build_output='OCI directory; push only to runner-local registry, pull normal Docker Hub names' if mode == 'upgrade' else 'no PR builds',
        image_transport=dict(registry_image=REGISTRY_IMAGE,mirror='http://'+MIRROR_HOST,
            scope='ephemeral native Actions runner only',proxy_mode=False,
            writes='loopback only; unmodified OCI bytes, PR-specific and retained Compose version tags',
            identity='normal docker.io names and genuine RepoDigests, checked against OCI export',
            unchanged='Docker Hub digests retained; mirror misses fall back to Hub') if mode == 'upgrade' else None,
        builds=[] if mode == 'a-b-c' else [dict(component=n,context=c,dockerfile=d,args=list(a)) for n,c,d,a in BUILDS],
        builder=None if mode == 'a-b-c' else 'explicit --builder FAGI_UPDATE_E2E_BUILDER; docker-container driver verified first',
        qualification=['python -I scripts/rehearse_update_compatibility.py qualify',
                       '--reference-scale registered-100k','--boot-timeout 4200',
                       'python -I scripts/rehearse_update_compatibility.py package'],
        acceptance=['one-opt-in forward sequence','fresh A -> failing B -> automatically restored A'],
        fail_closed=True, product_qualification=False,
        qualification_contract='full qualify/package must execute every shipping suite; no milestone proof',
        fault_seam='test-only post-migration-stop-v1; no product image or updater fault switch',
        wall_clock_seconds=JOB_SECONDS, known_blockers=[])


SCENARIOS = ('forward','restore')


class NativeAcceptance:
    def __init__(self,out,scenario=None):
        if scenario is not None and scenario not in SCENARIOS:
            raise ValueError('unknown upgrade scenario')
        self.out = home_path(out)
        # One upgrade scenario for this run, or None for every scenario of the mode.
        self.scenario = scenario
        self.commands=[]
        self.diagnostics=[]
        self._secret_values = {value for key, value in os.environ.items()
                               if re.search(r'PASSWORD|SECRET|TOKEN|KEY', key, re.I)}
        # Shared by qualification, bootstrap, forward/restore cases and teardown.
        self.deadline = time.monotonic()+JOB_SECONDS
        # Set by build_pr: the fi-collector binary each upgrade leg must run.
        self.collector_binary = None

    def command(self,args,*,timeout=1800):
        index=len(self.commands)+1
        self.commands.append([str(a) for a in args])
        (self.out/'commands.json').write_bytes(canonical_json(self.commands))
        started = time.monotonic()
        entry = dict(index=index, executable=Path(str(args[0])).name, outcome='interrupted')
        # Only fixed caller-owned command categories, never credential/argv dumps.
        for category in ('build', 'inspect', 'archive', 'rev-parse', 'cat-file', 'ls-tree', 'is-active'):
            if category in args:
                entry['operation'] = category
        stderr = self.out/('command-%04d.stderr'%index)
        try:
            with stderr.open('wb') as err:
                result=subprocess.run([str(a) for a in args],cwd=ROOT,env=command_environment(),
                                      stdout=subprocess.PIPE,stderr=err,
                                      timeout=max(1,min(timeout,self.deadline-time.monotonic())))
            (self.out/('command-%04d.stdout'%index)).write_bytes(result.stdout)
            entry.update(outcome='passed' if result.returncode == 0 else 'failed', exit_code=result.returncode)
            if result.returncode:
                raise RuntimeError('native acceptance prerequisite/command %d failed; see command-diagnostics.json'%index)
            return result.stdout
        except subprocess.TimeoutExpired:
            entry['outcome'] = 'timed_out'
            raise
        finally:
            entry['seconds'] = round(time.monotonic()-started, 3)
            # One closed job-log line per external command: never argv or stderr.
            tool = entry['executable']
            progress('command index=%d tool=%s outcome=%s seconds=%.1f' % (index,
                tool if re.fullmatch(r'[a-z0-9_.-]{1,32}', tool) else 'other',
                'passed' if entry['outcome'] == 'passed' else 'failed', entry['seconds']))
            if entry['outcome'] != 'passed' and tail_operation(args) is not None:
                entry['stderr_class'] = failed_command_class(stderr, self._secret_values)
            self.diagnostics.append(entry)
            (self.out/'command-diagnostics.json').write_bytes(canonical_json(dict(
                schema_version=1, qualification_evidence=False, commands=self.diagnostics)))

    def extract_deployment(self, version, sha, names):
        """Extract regular deployment DATA only; never execute a historical tree."""
        if not re.fullmatch('[0-9a-f]{40}',sha):
            raise ValueError('invalid release source commit')
        self.command(['git','cat-file','-e',sha+'^{commit}'])
        if not names or any(Path(name).is_absolute() or '..' in Path(name).parts for name in names):
            raise ValueError('invalid fixed deployment inventory')
        directory=self.out/('retained-'+version); directory.mkdir(mode=0o700)
        # Older tags predate the host-status overlays and updater inventory.
        # Ask git for existing paths before archive; missing pathspecs are errors.
        present = self.command(['git','ls-tree','--name-only',sha,'--',*names]).decode().splitlines()
        if not present:
            raise ValueError('release deployment is absent')
        raw=self.command(['git','archive','--format=tar',sha,'--',*present])
        with tarfile.open(fileobj=io.BytesIO(raw),mode='r:') as archive:
            total=0
            for member in archive:
                parts=Path(member.name).parts
                if member.name.startswith('/') or '..' in parts or not (member.isfile() or member.isdir()):
                    raise ValueError('unsafe retained release member')
                total+=member.size
                if total > 128*1024*1024:
                    raise ValueError('retained release deployment exceeds bound')
                path=directory/member.name
                if member.isdir():
                    path.mkdir(mode=0o700,parents=True,exist_ok=True)
                else:
                    path.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
                    with path.open('xb') as out, archive.extractfile(member) as source:
                        out.write(source.read())
                    path.chmod(0o600)
        return directory

    def release_file(self, sha, name):
        """A release's file as text, or None when it is absent or unreadable."""
        if not isinstance(sha, str) or not re.fullmatch('[0-9a-f]{40}', sha):
            return None
        try:
            return self.command(['git','show',sha+':'+name]).decode()
        except (RuntimeError, subprocess.TimeoutExpired, OSError, UnicodeDecodeError):
            return None

    def retained(self,manifest):
        directory = self.extract_deployment(manifest['version'], manifest['source_sha'], list(manifest['deployment']['files']))
        for name,digest in manifest['deployment']['files'].items():
            if hash_path(directory,name) != digest:
                raise ValueError('retained deployment hash mismatch: '+name)
        return directory

    def registry_digest(self, reference):
        """Select the native leaf from registry DATA, not the multiarch index.

        An index digest in a manifest but a platform-leaf RepoDigest on the
        running app fails real enrollment/observation. Never pick the first
        descriptor (v1.54.0's first leaf is arm64), or guess v1.55.0's digest.
        """
        raw = self.command(['docker','--context',CONTEXT,'manifest','inspect',reference], timeout=180)
        try:
            document = json.loads(raw)
        except ValueError:
            raise ValueError('registry did not return an immutable descriptor') from None
        if not isinstance(document, dict):
            raise ValueError('registry did not return an immutable descriptor')
        if 'manifests' in document:
            descriptors = document['manifests']
        else:
            verbose = json.loads(self.command(['docker','--context',CONTEXT,'manifest','inspect',
                                               '--verbose',reference], timeout=180))
            descriptors = [verbose.get('Descriptor', {})] if isinstance(verbose,dict) else []
        if not isinstance(descriptors,list):
            raise ValueError('registry manifest index is invalid')
        selected = [row for row in descriptors if isinstance(row,dict) and
            row.get('platform',{}).get('os') == 'linux' and
            row.get('platform',{}).get('architecture') == 'amd64' and
            row.get('platform',{}).get('variant','') in ('','v1')]
        if len(selected) != 1:
            raise ValueError('registry requires exactly one native linux/amd64 leaf')
        descriptor = selected[0]
        digest = descriptor.get('digest')
        if (not isinstance(digest,str) or not re.fullmatch(r'sha256:[0-9a-f]{64}',digest) or
                descriptor.get('mediaType') not in ('application/vnd.oci.image.manifest.v1+json',
                    'application/vnd.docker.distribution.manifest.v2+json')):
            raise ValueError('registry did not return an immutable native image descriptor')
        path = self.out/'platform-images.json'
        images = json.loads(path.read_bytes()) if path.exists() else {}
        images[reference] = dict(platform='linux/amd64', digest=digest, descriptor=descriptor)
        path.write_bytes(canonical_json(images))
        return digest

    def historical_chart(self, version, sha, registry, *, candidate=False):
        """Real source chart data, packaged locally; no claimed GHCR release.

        Standalone does not run Helm. Its required manifest field still names a
        real, hash-verified OCI artifact on our GET-only test transport, rather
        than a fabricated production digest. Historical chart code is never run.
        PR packages override version/appVersion only, like helm package does.
        """
        if registry is None:
            raise ValueError('private read-only OCI transport required')
        raw = self.command(['git','archive','--format=tar',sha,'--','deploy/helm/futureagi'])
        payload = io.BytesIO()
        metadata = None
        total = 0
        with tarfile.open(fileobj=io.BytesIO(raw),mode='r:') as source, \
             gzip.GzipFile(fileobj=payload,mode='wb',mtime=0) as compressed, \
             tarfile.open(fileobj=compressed,mode='w|',format=tarfile.PAX_FORMAT) as package:
            for member in source:
                path = Path(member.name)
                if path.is_absolute() or '..' in path.parts or not (member.isfile() or member.isdir()):
                    raise ValueError('unsafe historical chart member')
                if member.isdir():
                    continue  # git archive includes the parent directory entries
                relative = path.relative_to('deploy/helm/futureagi')
                if not relative.parts or relative.parts[0] in ('hack','ci') or any(p.startswith('.') for p in relative.parts):
                    continue
                if not member.isfile():
                    continue
                total += member.size
                if total > 16*1024*1024:
                    raise ValueError('historical chart exceeds packaging bound')
                data = source.extractfile(member).read()
                if relative.as_posix() == 'Chart.yaml':
                    text = data.decode()
                    if candidate:
                        # Like helm package --version/--app-version: only the
                        # private package metadata changes, never the PR tree.
                        text, versions = re.subn(r'^version: [^\n]+$', 'version: '+version[1:], text, flags=re.M)
                        text, apps = re.subn(r'^appVersion: [^\n]+$', 'appVersion: "'+version+'"', text, flags=re.M)
                        if versions != 1 or apps != 1:
                            raise ValueError('PR chart version metadata absent or ambiguous')
                        data = text.encode()
                    if not re.search(r'^name: futureagi\s*$',text,re.M) or not re.search(
                            r'^version: '+re.escape(version[1:])+r'(?:\s|$)',text,re.M):
                        raise ValueError('historical chart version differs')
                    metadata = dict(name='futureagi',version=version[1:],appVersion=version)
                entry = tarfile.TarInfo('futureagi/'+relative.as_posix())
                entry.size, entry.mode, entry.mtime = len(data), 0o644, 0
                package.addfile(entry,io.BytesIO(data))
        if metadata is None:
            raise ValueError('historical chart metadata absent')
        layout = self.out/('chart-oci-'+version)
        blobs = layout/'blobs/sha256'; blobs.mkdir(mode=0o700,parents=True)
        def blob(data, media):
            digest = hashlib.sha256(data).hexdigest()
            (blobs/digest).write_bytes(data)
            return dict(mediaType=media,digest='sha256:'+digest,size=len(data))
        config = blob(canonical_json(metadata),'application/vnd.cncf.helm.config.v1+json')
        layer = blob(payload.getvalue(),'application/vnd.cncf.helm.chart.content.v1.tar+gzip')
        descriptor = blob(canonical_json(dict(schemaVersion=2,config=config,layers=[layer],
            mediaType='application/vnd.oci.image.manifest.v1+json')),'application/vnd.oci.image.manifest.v1+json')
        (layout/'index.json').write_bytes(canonical_json(dict(schemaVersion=2,manifests=[descriptor])))
        (layout/'oci-layout').write_bytes(b'{"imageLayoutVersion":"1.0.0"}')
        repository = 'futureagi/acceptance-chart-'+version.replace('.','-')
        digest = registry.add(repository,version[1:],layout)
        return dict(chart='oci://'+registry.host+'/'+repository,version=version[1:],digest=digest)

    def published(self,version,registry=None):
        """Freeze historical images/tag deployment into an UNCERTIFIED test candidate.

        v1.53.0..v1.55.0 predate update manifests. The current trusted generator
        policy supplies notify-only metadata; AutomaticPublisher later signs A
        and runs the real qualify/package entrypoints for B and C. No published
        update manifest, proof, or production signing authority is assumed.
        """
        parse_version(version)
        metadata = get_json(RELEASE_API+'tags/'+version)
        if metadata.get('tag_name') != version or metadata.get('draft') or metadata.get('prerelease'):
            raise ValueError('historical source is not the requested stable release')
        sha = self.command(['git','rev-parse','refs/tags/'+version+'^{commit}']).decode().strip()
        names = read_deployment_file_list(ROOT)
        directory = self.extract_deployment(version, sha, names)
        # Only inputs that actually shipped at this tag are retained. New host
        # tooling is copied separately, not retroactively called release data.
        files = [name for name in names if (directory/name).exists()]
        if 'docker-compose.yml' not in files:
            raise ValueError('historical Standalone deployment is absent')
        components = {}
        for name,repository in COMPONENT_REPOSITORIES.items():
            image = 'docker.io/'+repository+':'+version+COMPONENT_TAG_SUFFIX.get(name,'')
            components[name] = dict(image=image,digest=self.registry_digest(image),
                                   platforms=['linux/amd64'])
        chart = self.historical_chart(version, sha, registry)
        manifest = dict(schema_version=2,product=PRODUCT,channel='stable',version=version,source_sha=sha,
            published_at=metadata['published_at'],minimum_version=read_upgrade_floor(ROOT),
            release_notes='https://github.com/future-agi/future-agi/releases/tag/'+version,
            signature={'bundle':'future-agi-update-manifest.sigstore.json'},components=components,
            helm=chart,
            deployment={'files':deployment_hashes(directory,files)},
            migration={'requires_bootstrap':True,'rollback':'manual'})
        manifest = apply_release_policy(manifest,SimpleNamespace(schema_version=2))
        (self.out/('test-candidate-'+version+'.json')).write_bytes(canonical_json(manifest))
        return manifest,directory

    def images_published(self, version):
        """Whether every component image of `version` exists in the registry.

        False only when the registry says an image is not there. A rate limit,
        a network fault or a malformed image is an error, as before: it must
        not make a rehearsal quietly start from an older release.
        """
        for name,repository in COMPONENT_REPOSITORIES.items():
            try:
                self.registry_digest('docker.io/'+repository+':'+version+COMPONENT_TAG_SUFFIX.get(name,''))
            except RuntimeError:
                if self.diagnostics and (
                    self.diagnostics[-1].get('stderr_class') == 'manifest_unknown'
                ):
                    return False
                raise
        return True

    def previous_stable_tag(self, version):
        """The newest vX.Y.Z tag of this checkout that is older than `version`."""
        tags = self.command(['git','tag','--list','v*']).decode().split()
        older = sorted((parse_version(tag),tag) for tag in tags
                       if is_version(tag) and parse_version(tag)[3] == 2 and parse_version(tag) < parse_version(version))
        if not older:
            raise ValueError('no stable release precedes the latest')
        return older[-1][1]

    def latest_source(self):
        """The latest stable release, or the one before it while the latest has no images yet."""
        release = get_json(RELEASE_API+'latest')
        if release.get('draft') or release.get('prerelease'):
            raise ValueError('latest source is not stable')
        latest = release['tag_name']
        # Refuses anything that is not a version before it reaches a command line.
        if parse_version(latest)[3] != 2:
            raise ValueError('latest source is not stable')
        if self.images_published(latest):
            return release
        try:
            published = datetime.strptime(release.get('published_at') or '','%Y-%m-%dT%H:%M:%SZ').replace(tzinfo=timezone.utc)
        except (TypeError,ValueError):
            raise ValueError('latest source has no publication time') from None
        age = (datetime.now(timezone.utc)-published).total_seconds()
        if not 0 <= age <= SOURCE_IMAGE_GRACE_SECONDS:
            raise ValueError('latest source has no published images')
        previous = self.previous_stable_tag(latest)
        fallback = get_json(RELEASE_API+'tags/'+previous)
        if fallback.get('tag_name') != previous or fallback.get('draft') or fallback.get('prerelease'):
            raise ValueError('upgrade source is not a published stable release')
        (self.out/'upgrade-source.json').write_bytes(canonical_json(dict(schema_version=1,latest=latest,
            source=previous,reason='latest_images_not_published')))
        print('::warning title=Upgrade source::%s was published %d minutes ago and has no complete image set yet; '
              'this rehearsal upgrades from %s' % (latest,age//60,previous),flush=True)
        return fallback

    def upgrade_source(self):
        """The release an upgrade rehearsal starts from: a dispatched tag, else latest_source().

        The upgrade legs and the Distributed trials (--resolve-source) both
        call this, each in its own job. The calls can disagree when the latest
        release's images land between them; scripts/update-rehearsal-proven.sh
        then refuses the mismatched markers (fails closed) and the run needs a
        rerun.
        """
        source=os.environ.get(UPGRADE_SOURCE_ENV,'')
        if not source:
            return self.latest_source()
        if not re.fullmatch(r'v[0-9]+\.[0-9]+\.[0-9]+',source):
            raise ValueError('upgrade source must be a stable vX.Y.Z tag')
        release=get_json(RELEASE_API+'tags/'+source)
        if release.get('tag_name') != source or release.get('draft') or release.get('prerelease'):
            raise ValueError('upgrade source is not a published stable release')
        return release

    def pull_pr_image(self, image, digest, pr_tag):
        """Prove mirror resolution, tag agreement and Docker Hub RepoDigests."""
        repository = parse_image_ref(image).repository
        refs = ['docker.io/'+repository+':'+pr_tag, image, image+'@'+digest]
        for ref in refs:
            self.command(['docker','--context',CONTEXT,'pull','--platform','linux/amd64',ref], timeout=1800)
        rows = json.loads(self.command(['docker','--context',CONTEXT,'image','inspect',*refs]))
        if not isinstance(rows, list) or len(rows) != len(refs):
            raise ValueError('PR mirror inspection incomplete')
        for row in rows:
            pins = [parse_image_ref(pin) for pin in row.get('RepoDigests',[])]
            if (row.get('Os') != 'linux' or row.get('Architecture') != 'amd64'
                    or not any(pin.registry == 'docker.io' and pin.repository == repository
                               and pin.digest == digest for pin in pins)):
                raise ValueError('PR mirror did not establish the expected native Docker Hub RepoDigest')
        if not rows[0].get('Id') or len({row.get('Id') for row in rows}) != 1:
            raise ValueError('PR mirror tag and immutable image identity differ')
        return dict(image=image,digest=digest,pr_tag=pr_tag,image_id=rows[0]['Id'],
                    repo_digests=rows[0]['RepoDigests'],platform='linux/amd64')

    def cron_environment_probe(self):
        """Start what the installed cron entry starts, before any qualification.

        The scheduler launches `env -i HOME PATH PYTHON DOCKER_CONTEXT /bin/bash
        bin/update run` with the PATH registered at setup. If the interpreter,
        Docker context, Compose launcher or cosign cannot start in that cleared
        environment, every cron wake fails silently (output goes to /dev/null)
        and the acceptance would only time out hours later. Fail here instead.
        Read-only: --help/version/info only, no installation or daemon change.
        """
        from deploy.tests.update_e2e.real_automatic import native_launcher_path
        path = native_launcher_path(os.environ)
        base = ['/usr/bin/env','-i','HOME='+str(Path.home()),'PATH='+path,'PYTHON='+sys.executable,
                'DOCKER_CONTEXT='+CONTEXT]
        self.command([*base,'/bin/bash','--',ROOT/'bin/update','--help'], timeout=60)
        if self.command([*base,'docker','info','--format','{{.Architecture}}'], timeout=60).decode().strip() \
                not in ('x86_64','amd64'):
            raise ValueError('cron-environment Docker context is not the native amd64 daemon')
        self.command([*base,'docker-compose','version'], timeout=60)
        self.command([*base,'cosign','version'], timeout=60)
        (self.out/'cron-environment.json').write_bytes(canonical_json(dict(schema_version=1,
            status='passed',path=path,python=sys.executable,context=CONTEXT,
            probes=['bin/update --help','docker info','docker-compose version','cosign version'])))
        return path

    def pr_builder(self):
        """The workflow's named docker-container builder, selected explicitly.

        `buildx use` from setup-buildx-action is scoped to the default context,
        so `docker --context colima-fagi-update buildx build` silently fell back
        to that context's docker driver, which cannot export OCI layouts (CI run
        40965747765). Never rely on the ambient builder; refuse any other driver
        before building or uploading anything.
        """
        name = os.environ.get('FAGI_UPDATE_E2E_BUILDER', '')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,127}', name):
            raise ValueError('explicit docker-container Buildx builder required')
        raw = self.command(['docker','--context',CONTEXT,'buildx','inspect',name], timeout=120).decode('utf-8','replace')
        drivers = re.findall(r'(?m)^Driver:[ \t]+(\S+)[ \t]*$', raw)
        if drivers != ['docker-container']:
            raise ValueError('PR OCI export requires the docker-container Buildx driver')
        return name

    def build_pr(self,previous,registry):
        previous = validate_manifest(previous)
        parsed = parse_version(previous['version'])
        if parsed[3] != 2:
            raise ValueError('PR automatic acceptance requires a stable predecessor')
        version='v%d.%d.%d'%(parsed[:2]+(parsed[2]+1,))
        sha=self.command(['git','rev-parse','HEAD']).decode().strip()
        if not re.fullmatch('[0-9a-f]{40}', sha):
            raise ValueError('invalid PR source commit')
        run, attempt = os.environ.get('GITHUB_RUN_ID',''), os.environ.get('GITHUB_RUN_ATTEMPT','')
        if not all(re.fullmatch('[0-9]+', value) for value in (run,attempt)):
            raise ValueError('PR transport requires Actions run and attempt identity')
        pr_tag='pr-'+sha+'-'+run+'-'+attempt
        mirrors = json.loads(self.command(['docker','--context',CONTEXT,'info','--format','{{json .RegistryConfig.Mirrors}}']))
        if not isinstance(mirrors,list) or not any(value in mirrors for value in
                ('http://'+MIRROR_HOST+'/', 'http://'+MIRROR_HOST)):
            raise ValueError('runner-local Docker Hub mirror is not configured')
        builder = self.pr_builder()
        mirror = DockerHubMirror()
        created=datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        layouts={}
        # The schema requires version-shaped image tags. Inactive, unbuilt
        # profile components retain the exact upstream digest; their immutable
        # image@digest pulls ignore this descriptive tag and fall back to Hub.
        # Standalone's actual runtime dependencies keep retained Compose refs.
        pins={name:dict(image='docker.io/'+repo+':'+version+COMPONENT_TAG_SUFFIX.get(name,''),
                        digest=previous['components'][name]['digest'],platforms=['linux/amd64'])
              for name,repo in COMPONENT_REPOSITORIES.items()}
        observations={}
        collector_binary=None
        for component,context,dockerfile,extra in BUILDS:
            layout=self.out/('oci-'+component)
            args=['docker','--context',CONTEXT,'buildx','build','--builder',builder,'--platform','linux/amd64',
                  '--provenance=false','--sbom=false','--file',ROOT/dockerfile,
                  '--output','type=oci,dest='+str(layout)+',tar=false']
            for value in ('VERSION='+version,'REVISION='+sha,'CREATED='+created,*extra):
                args.extend(['--build-arg',value])
            if component == 'standalone':
                for arg,name in (('BACKEND_IMAGE','backend'),('FRONTEND_IMAGE','frontend'),
                                 ('FI_COLLECTOR_IMAGE','fi_collector'),('AGENTCC_GATEWAY_IMAGE','agentcc_gateway')):
                    alias='ci-'+name.replace('_','-')
                    args.extend(['--build-context',alias+'=oci-layout://'+str(layouts[name]),'--build-arg',arg+'='+alias])
            self.command([*args,ROOT/context],timeout=7200)
            layouts[component]=layout
            repository=COMPONENT_REPOSITORIES[component]
            digest=mirror.publish(repository,version,pr_tag,layout)
            if component == 'fi_collector':
                # publish() has verified every blob of this layout. Without a
                # layout there is no hash, and each leg's identity check fails.
                if (layout/'index.json').is_file():
                    collector_binary=layout_file_sha256(layout,COLLECTOR_BINARY)
                print('fi-collector built binary sha256: %s' % collector_binary,flush=True)
            pins[component]['digest']=digest
            observations[component]=self.pull_pr_image(pins[component]['image'],digest,pr_tag)
            (self.out/'pr-image-transport.json').write_bytes(canonical_json(dict(schema_version=1,
                source_sha=sha,version=version,mirror='http://'+MIRROR_HOST,images=observations,
                qualification_evidence=False)))
        chart=self.historical_chart(version,sha,registry,candidate=True)
        manifest=dict(schema_version=2,product=PRODUCT,channel='stable',version=version,source_sha=sha,
            published_at=created,minimum_version=read_upgrade_floor(ROOT),
            release_notes='https://github.com/future-agi/future-agi/commit/'+sha,
            signature={'bundle':'future-agi-update-manifest.sigstore.json'},components=pins,helm=chart,
            deployment={'files':deployment_hashes(ROOT,read_deployment_file_list(ROOT))},
            migration={'requires_bootstrap':True,'rollback':'manual'})
        manifest=apply_release_policy(manifest,SimpleNamespace(schema_version=2))
        # A copy: the binary hash is evidence only, never part of the signed manifest.
        built={name:pins[name] for name,*_ in BUILDS}
        built['fi_collector']=dict(built['fi_collector'],binary_sha256=collector_binary)
        self.collector_binary=dict(version=version,sha256=collector_binary)
        (self.out/'pr-built-images.json').write_bytes(canonical_json(dict(source_sha=sha,version=version,
            components=built,pr_tag=pr_tag,product_qualified=False,
            unchanged_components={name:previous['components'][name] for name in pins if name not in observations},
            transport='runner-local-docker-hub-mirror')))
        (self.out/('test-candidate-'+version+'.json')).write_bytes(canonical_json(manifest))
        return manifest

    def report_collector_identity(self):
        """Print each leg's fi-collector identity record to the job log; never raises."""
        try:
            paths=sorted(self.out.glob('acceptance/fagi-upd-e2e-real-*/collector-identity-*.json'))
        except OSError:
            return
        for path in paths:
            try:
                if path.is_symlink() or path.stat().st_size > 65536:
                    continue
                value=json.loads(path.read_bytes())
                print('fi-collector identity %s/%s: built=%s app_image=%s running=%s match=%s' % (
                    path.parent.name,path.name,value.get('built_binary_sha256'),value.get('image_id'),
                    value.get('running_binary_sha256'),value.get('match')),flush=True)
            except (OSError,ValueError,AttributeError):
                continue

    def run_tests(self,mode,registry):
        if self.scenario is not None and mode != 'upgrade':
            raise ValueError('a scenario can only be chosen in upgrade mode')
        versions=['v1.53.0','v1.54.0','v1.55.0']
        if mode == 'upgrade':
            versions=[self.upgrade_source()['tag_name']]
        candidates,deployments={},{}
        for version in versions:
            candidates[version],directory=self.published(version,registry)
            deployments[version]=str(directory)
            # Known from the first release's own file, before the others are fetched or this checkout is built.
            if trajectdb_crossing(text_file(Path(directory)/'docker-compose.yml'), checkout_file('docker-compose.yml')):
                return report_trajectdb_crossing(self.out,version)
        if mode == 'upgrade':
            target=self.build_pr(candidates[versions[0]],registry)
            versions.append(target['version']); candidates[target['version']]=target
            deployments[target['version']]=str(ROOT)
        # The switch, from the two releases' own files (minio_crossing).
        crossing = mode == 'upgrade' and minio_crossing(
            self.release_file(candidates[versions[0]].get('source_sha'), OBJECT_STORE_CONF),
            checkout_file(OBJECT_STORE_CONF))
        config=self.out/'inputs.json'
        # `scenarios` is written only when one was chosen, so a run without
        # --scenario writes the same inputs as before and runs every scenario.
        config.write_bytes(canonical_json(dict(mode=mode,versions=versions,candidates=candidates,deployment_dirs=deployments,
            base=str(self.out/'acceptance'),run_id=int(os.environ['GITHUB_RUN_ID']),
            deadline_monotonic=self.deadline,collector_binary=self.collector_binary,
            **({'scenarios':[self.scenario]} if self.scenario is not None else {}))))
        config.chmod(0o600)
        env=dict(command_environment(),FUTURE_AGI_UPDATE_E2E='1',FAGI_UPDATE_ACCEPTANCE_INPUTS=str(config))
        progress('acceptance start mode=%s' % (mode if mode in ('a-b-c','upgrade') else 'other'))
        started=time.monotonic()
        # -1: the child raised (for example its timeout) before returning a code.
        returncode=-1
        transcript = self.out / 'test-output.log'
        test_result = dict(
            outcome='failed', exit_code=None, tests_run=None, tests_skipped=None
        )
        heartbeat=Heartbeat(self.out,started)
        try:
            with transcript.open('wb') as output:
                result = subprocess.run(
                    [sys.executable, '-m', 'unittest', 'discover', '-s', 'deploy/tests',
                     '-p', 'test_update_e2e_automatic.py', '-v'],
                    cwd=ROOT, env=env, stdout=output, stderr=subprocess.STDOUT,
                    timeout=max(1, self.deadline - time.monotonic()),
                )
            if type(result.returncode) is int:
                returncode = test_result['exit_code'] = result.returncode
            if transcript.stat().st_size <= 8 * 1024 * 1024:
                log = transcript.read_text(errors='replace')
                footer = re.search(
                    r'^Ran ([0-9]{1,9}) tests? in [0-9.]+s\n\n'
                    r'(?:OK|FAILED|NO TESTS RAN)(?: \(([^()\n]*)\))?$', log, re.M
                )
                if footer:
                    test_result['tests_run'] = int(footer[1])
                    skipped = re.search(r'\bskipped=([0-9]{1,9})\b', footer[2] or '')
                    test_result['tests_skipped'] = int(skipped[1]) if skipped else 0
            elif returncode == 0:
                raise RuntimeError('acceptance result output exceeds verification bound')
            if returncode == 0:
                if not test_result['tests_run'] or re.search(r'skipped=[1-9]', log):
                    raise RuntimeError(
                        'automatic acceptance did not execute its opted-in tests '
                        'without skips'
                    )
                test_result['outcome'] = 'passed'
        finally:
            heartbeat.stop()
            progress('acceptance end rc=%d seconds=%d' % (returncode,int(time.monotonic()-started)))
            self.report_collector_identity()
            (self.out / 'test-result.json').write_bytes(canonical_json(test_result))
        if result.returncode != 0:
            return report_qualification_refusal(self.out, result.returncode, crossing=crossing)
        return result.returncode


UPGRADE_SOURCE_UNRESOLVED = "upgrade_source_unresolved"
ACCEPTANCE_FAILED = "acceptance_failed"
FAILURE_CODES = frozenset({UPGRADE_SOURCE_UNRESOLVED, ACCEPTANCE_FAILED})


def _write_failure_report(out: Path, code: str, error: BaseException) -> None:
    """Write a bounded, text-free failure report with only closed code and error class."""
    if code not in FAILURE_CODES:
        raise ValueError(f"Unknown failure code: {code}")
    (out / "failure.json").write_bytes(
        canonical_json(
            {
                "status": "failed",
                "code": code,
                "error_type": type(error).__name__,
            }
        )
    )


def resolve_source(out):
    """Write the upgrade source tag to out/source-tag; 0 on success, 1 on a refusal.

    The same NativeAcceptance.upgrade_source() as the upgrade legs: the latest
    stable release when its images are on Docker Hub, else (within the grace)
    the release before it, with the ::warning:: line and upgrade-source.json.
    Never a source build.
    """
    try:
        tag = NativeAcceptance(out).upgrade_source()["tag_name"]
        if not re.fullmatch(r"v[0-9]+\.[0-9]+\.[0-9]+", tag):
            raise ValueError("upgrade source is not a stable vX.Y.Z tag")
    except Exception as error:
        _write_failure_report(out, UPGRADE_SOURCE_UNRESOLVED, error)
        print(
            f"upgrade source not resolved: {UPGRADE_SOURCE_UNRESOLVED} ({type(error).__name__})",
            file=sys.stderr,
        )
        return 1
    (out / "source-tag").write_bytes(tag.encode("ascii") + b"\n")
    return 0


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--mode',choices=('a-b-c','upgrade'),required=True)
    parser.add_argument('--out',type=Path)
    parser.add_argument('--plan',action='store_true')
    # One upgrade scenario per run, so CI can run each on its own runner.
    # Without it, upgrade mode runs forward and then restore, as before.
    parser.add_argument('--scenario',choices=SCENARIOS)
    # Only choose the upgrade source, as the upgrade legs do, and write its tag
    # to --out/source-tag. The Distributed trials install that release.
    parser.add_argument('--resolve-source',action='store_true')
    args=parser.parse_args(argv)
    if args.scenario is not None and args.mode != 'upgrade':
        parser.error('--scenario applies only to --mode upgrade')
    if args.resolve_source and (args.mode != 'upgrade' or args.scenario is not None or args.plan):
        parser.error('--resolve-source applies only to --mode upgrade, without --scenario or --plan')
    if args.plan:
        print(json.dumps(plan(args.mode),indent=2)); return 0
    if not native_ci() or args.out is None:
        parser.error('real product acceptance runs only on native Linux Actions with a new HOME --out directory')
    out=home_path(args.out)
    out.mkdir(mode=0o700)
    os.umask(0o077)
    if args.resolve_source:
        return resolve_source(out)
    status=1
    try:
        run=NativeAcceptance(out,scenario=args.scenario)
        if run.command(['docker','--context',CONTEXT,'info','--format','{{.Architecture}}']).decode().strip() not in ('x86_64','amd64'):
            raise ValueError('native amd64 Docker required')
        run.command(['systemctl','is-active','--quiet','cron.service'])
        run.cron_environment_probe()
        with OCIRegistry() as registry:
            status=run.run_tests(args.mode,registry)
    except Exception as error:
        # Never write raw or masked exception text to CI artifacts or stderr.
        _write_failure_report(out, ACCEPTANCE_FAILED, error)
        print(
            f"real automatic acceptance failed: {ACCEPTANCE_FAILED} ({type(error).__name__})",
            file=sys.stderr,
        )
    finally:
        manual = isinstance(status, ManualByDesign)
        (out/'summary.json').write_bytes(canonical_json(dict(schema_version=1,mode=args.mode,
            status=MANUAL_BY_DESIGN if manual else 'passed' if status == 0 else 'failed',
            product_acceptance_passed=status == 0,
            phase_1_complete=False,**({'scenario':args.scenario} if args.scenario is not None else {}),
            **({'automatic_case_ran':False,**status.summary} if manual else {}))))
    # The named outcome exits with the refusal's own non-zero code: a green job
    # would read as a successful update and would run the proof steps.
    # summary.json and the titled warning carry the name.
    return int(status) if manual else status


if __name__ == '__main__':
    raise SystemExit(main())
