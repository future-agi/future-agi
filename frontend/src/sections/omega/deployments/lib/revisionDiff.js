/**
 * The digests that tell whether two revisions have the same project files: of
 * the content where the server gives it for both. The digest of the packed file
 * also changes when the same files are packed another time.
 */
export function bundleDigests(one, other) {
  const name = [one, other].every(({ bundle }) => bundle?.contentSha256)
    ? "contentSha256"
    : "sha256";
  return [one, other].map(({ bundle }) => bundle?.[name] || "");
}

/**
 * Pure revision-diff model comparing a candidate deployment revision against the
 * currently live revision. Operates strictly on env variable keys, secret ref names,
 * and bundle digests/file counts — never exposes raw secret values.
 */
export function computeRevisionDiff(liveRevision, targetRevision) {
  if (!liveRevision || !targetRevision) {
    return null;
  }

  const liveEnv = liveRevision.env || {};
  const targetEnv = targetRevision.env || {};
  const allEnvKeys = Array.from(
    new Set([...Object.keys(liveEnv), ...Object.keys(targetEnv)]),
  ).sort();

  const envAdded = [];
  const envRemoved = [];
  const envChanged = [];
  for (const key of allEnvKeys) {
    const inLive = Object.prototype.hasOwnProperty.call(liveEnv, key);
    const inTarget = Object.prototype.hasOwnProperty.call(targetEnv, key);
    if (!inLive && inTarget) {
      envAdded.push(key);
    } else if (inLive && !inTarget) {
      envRemoved.push(key);
    } else if (liveEnv[key] !== targetEnv[key]) {
      envChanged.push(key);
    }
  }

  const liveSecrets = new Set(liveRevision.secretRefs || []);
  const targetSecrets = new Set(targetRevision.secretRefs || []);
  const secretsAdded = [...targetSecrets]
    .filter((name) => !liveSecrets.has(name))
    .sort();
  const secretsRemoved = [...liveSecrets]
    .filter((name) => !targetSecrets.has(name))
    .sort();

  const [liveDigest, targetDigest] = bundleDigests(
    liveRevision,
    targetRevision,
  );
  const liveFiles = Number(liveRevision.bundle?.files || 0);
  const targetFiles = Number(targetRevision.bundle?.files || 0);
  const bundleChanged = liveDigest !== targetDigest;
  const fileDelta = targetFiles - liveFiles;

  const hasChanges =
    bundleChanged ||
    envAdded.length > 0 ||
    envRemoved.length > 0 ||
    envChanged.length > 0 ||
    secretsAdded.length > 0 ||
    secretsRemoved.length > 0;

  return {
    fromRevision: liveRevision.revision,
    toRevision: targetRevision.revision,
    bundleChanged,
    liveDigest,
    targetDigest,
    liveFiles,
    targetFiles,
    fileDelta,
    envAdded,
    envRemoved,
    envChanged,
    secretsAdded,
    secretsRemoved,
    hasChanges,
  };
}
