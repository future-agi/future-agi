import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { resolveBackendContainer, runSeedScript, seedSuffix } from '../../lib/simulate-seed';

// Publishes a locked, seeded environment for training, the state an environment started from a prebuilt one
// is in: its locked environment and scenario versions index sealed releases (each version hashed as its
// release's digest, hash_kind release), so the RL front door serves it under the release's name.
// simulate/tests/test_rl_front_door.py::published_lock builds the same state; the stack builds no release,
// so the rows are written here. Nothing in this flow downloads the release archives: a session holds no
// sandbox until its first episode, and the flow never starts one.
const SEED_SCRIPT = `
import json
import os
import secrets

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.settings")
import django

django.setup()

from simulate.models import (
    HarnessEnvironmentRelease,
    HarnessLockedVersion,
    HarnessSuiteRelease,
)
from simulate.models.harness_versioning import HashKind

lock = HarnessLockedVersion.no_workspace_objects.select_related(
    "environment", "environment_version", "suite_version"
).get(
    environment_id=os.environ["SEED_ENVIRONMENT_ID"],
    environment__organization_id=os.environ["SEED_ORG_ID"],
    unlocked_at__isnull=True,
)
release = HarnessEnvironmentRelease.no_workspace_objects.create(
    organization=lock.environment.organization,
    digest="sha256:" + secrets.token_hex(32),
    name=os.environ["SEED_RELEASE_NAME"],
    object_key=f"releases/e2e/{os.environ['SEED_SUFFIX']}/env",
    manifest={},
)
suite = HarnessSuiteRelease.no_workspace_objects.create(
    organization=lock.environment.organization,
    digest="sha256:" + secrets.token_hex(32),
    name=os.environ["SEED_RELEASE_NAME"] + "_base",
    environment=release,
    object_key=f"releases/e2e/{os.environ['SEED_SUFFIX']}/suite",
    manifest={},
)
for version, digest in (
    (lock.environment_version, release.digest),
    (lock.suite_version, suite.digest),
):
    version.hash, version.hash_kind = digest, HashKind.RELEASE
    version.save(update_fields=["hash", "hash_kind"])
print(json.dumps({
    "lockId": str(lock.id),
    "environmentReleaseId": str(release.id),
    "suiteReleaseId": str(suite.id),
}))
`;

export interface PublishedLockSeed { lockId: string; environmentReleaseId: string; suiteReleaseId: string }

export function publishLockForTraining(opts: {
  organizationId: string; environmentId: string; releaseName: string;
}): PublishedLockSeed {
  const container = resolveBackendContainer();
  const suffix = seedSuffix();
  const dir = mkdtempSync(join(tmpdir(), 'e2e-rl-weighted-'));
  const scriptPath = join(dir, `seed-${suffix}.py`);
  writeFileSync(scriptPath, SEED_SCRIPT);
  try {
    return runSeedScript(container, scriptPath, `rl-weighted-${suffix}.py`, {
      SEED_ORG_ID: opts.organizationId,
      SEED_ENVIRONMENT_ID: opts.environmentId,
      SEED_RELEASE_NAME: opts.releaseName,
      SEED_SUFFIX: suffix,
    }) as PublishedLockSeed;
  } finally {
    rmSync(dir, { recursive: true, force: true });
  }
}
