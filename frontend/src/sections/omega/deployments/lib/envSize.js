// How much a deployment's variables and secrets may weigh together. The server
// counts each as NAME=value with its end mark, a secret as if its value had
// 1024 bytes (it is only known when the revision starts), next to its own names.

import { formatBytes } from "./bundle";
import { RESERVED_ENV_NAMES } from "./envNames";

const SECRET_VALUE_BYTES = 1024;
/** Names a refusal lists: enough to see what to shorten. */
const LARGEST = 3;

const bytes = (text) => new TextEncoder().encode(text).length;
const entryBytes = (name, valueBytes) => bytes(name) + valueBytes + 2;
const sum = (sizes) => sizes.reduce((total, [, size]) => total + size, 0);

/**
 * The most a server takes that does not say so itself (`limits.envTotalBytes`),
 * less the names it always adds. It may add more, so near this size the
 * server's own answer still decides (`envTooLargeCopy`).
 */
export const ENV_TOTAL_BYTES =
  96 * 1024 -
  RESERVED_ENV_NAMES.reduce(
    (total, name) => total + entryBytes(name, SECRET_VALUE_BYTES),
    0,
  );

const largestOf = (sizes) =>
  sizes.length === 0
    ? ""
    : ` Largest: ${[...sizes]
        .sort(([a, x], [b, y]) => y - x || (a < b ? -1 : 1))
        .slice(0, LARGEST)
        .map(([name, size]) => `${name} (${formatBytes(size)})`)
        .join(", ")}.`;

const ADVICE =
  "Shorten or remove some, or put large data in the project's files.";

/** Why these variables cannot be sent, or null. */
export function envSizeProblem(env, secretRefs, serverLimit) {
  const limit = serverLimit > 0 ? serverLimit : ENV_TOTAL_BYTES;
  const sizes = [
    ...Object.entries(env).map(([name, value]) => [
      name,
      entryBytes(name, bytes(value)),
    ]),
    ...secretRefs.map((name) => [name, entryBytes(name, SECRET_VALUE_BYTES)]),
  ];
  const total = sum(sizes);
  return total > limit
    ? `The variables and secrets are too large together: ${formatBytes(total)}, and this server takes ${formatBytes(limit)}.${largestOf(sizes)} ${ADVICE}`
    : null;
}

/**
 * The server's own refusal over the size (`env_budget_exceeded`) in words for
 * the form, or null. Its total counts more than the form can see (kept
 * variables, its own names, a reserve), so this says by how much it is over.
 * `names` are the names the person can change: the server also lists its own.
 */
export function envTooLargeCopy(error, names) {
  if (error?.code !== "env_budget_exceeded") return null;
  const { budgetBytes, totalBytes, largest } = error.detail || {};
  const over = totalBytes - budgetBytes;
  const theirs = (Array.isArray(largest) ? largest : [])
    .filter((item) => names.includes(item?.name))
    .map((item) => [item.name, item.bytes]);
  return `The variables and secrets are ${over > 0 ? `${formatBytes(over)} ` : ""}too large together for this server.${largestOf(theirs)} ${ADVICE}`;
}
