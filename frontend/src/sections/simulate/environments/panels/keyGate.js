import { hasBlockingPreflightCheck } from "src/api/simulate-environments/preflightChecks";
import {
  choiceKeysHint,
  failedKeysHint,
  missingKeysHint,
  missingRequiredNames,
  rejectedKeysHint,
  unmetChoices,
} from "./preflightCopy";

export const KEY_CHECKS = new Set([
  "credentials_present",
  "credentials_valid",
  "connected_agent_keys",
]);

export const isKeyProbe = (probe) => {
  const provider = String(probe?.provider || "");
  return !provider.endsWith("_target") && provider !== "livekit_routing";
};

export const isUncheckedProbe = (probe) =>
  !probe?.ok &&
  !probe?.rejected &&
  Boolean(probe?.retryable || probe?.unverified);

const failedNames = (failed, id) =>
  failed
    .filter((check) => check.id === id)
    .flatMap((check) => check.missing || [])
    .map(String)
    .filter(Boolean);

export function keyGate(result) {
  const failed = (result?.checks || []).filter(
    (check) => check?.status === "failed",
  );
  const probes = (result?.credentials?.probe || []).filter(Boolean);
  const choices = unmetChoices(result);
  const inChoice = new Set(
    choices.flatMap((choice) => choice.options.flat().map(String)),
  );
  const missing = [
    ...new Set([
      ...missingRequiredNames(result),
      ...failedNames(failed, "credentials_present"),
    ]),
  ].filter((name) => !inChoice.has(name));
  const missingSet = new Set(missing);

  const rejectedBy = {};
  const reject = (name, label) => {
    if (!name || missingSet.has(name)) return;
    if (!rejectedBy[name]) rejectedBy[name] = label || "";
  };
  probes
    .filter((probe) => !probe.ok && probe.rejected)
    .forEach((probe) =>
      (probe.aliases || []).forEach((alias) =>
        reject(String(alias), probe.label),
      ),
    );
  [
    ...(result?.rejected || []),
    ...failedNames(failed, "connected_agent_keys"),
  ].forEach((name) => reject(String(name), ""));
  const rejected = Object.keys(rejectedBy);

  const settled = new Set([...missing, ...rejected]);
  const keyFailures = probes.filter(
    (probe) => !probe.ok && !probe.rejected && isKeyProbe(probe),
  );
  const namesOf = (list) =>
    [
      ...new Set(list.flatMap((probe) => (probe.aliases || []).map(String))),
    ].filter((name) => name && !settled.has(name));
  const hardFailures = keyFailures.filter((probe) => !isUncheckedProbe(probe));
  const failedKeys = namesOf(hardFailures);
  const failedSet = new Set(failedKeys);
  const unchecked = namesOf(keyFailures.filter(isUncheckedProbe)).filter(
    (name) => !failedSet.has(name),
  );

  const blocked =
    missing.length > 0 ||
    choices.length > 0 ||
    rejected.length > 0 ||
    failedKeys.length > 0;
  const hints = [
    missingKeysHint(missing),
    ...choices.map(choiceKeysHint),
    rejectedKeysHint(rejectedBy),
    failedKeysHint(
      hardFailures.filter((probe) =>
        (probe.aliases || []).some((name) => failedSet.has(String(name))),
      ),
    ),
  ].filter(Boolean);
  const reason = blocked
    ? hints
        .map((hint, index) =>
          index < hints.length - 1 && !hint.endsWith(".") ? `${hint}.` : hint,
        )
        .join(" ")
    : null;
  const hasBlock = hasBlockingPreflightCheck(result);
  const ready = result?.ready_to_submit === true && !hasBlock;
  const keysOnly =
    !hasBlock &&
    failed.length > 0 &&
    failed.every((check) => KEY_CHECKS.has(check.id));

  return {
    blocked,
    reason,
    missing,
    rejected,
    rejectedBy,
    failed: failedKeys,
    unchecked,
    proceed: Boolean(result) && !blocked && !hasBlock && (ready || keysOnly),
  };
}
