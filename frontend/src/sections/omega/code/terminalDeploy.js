// `omega deploy --platform` against the stack this page runs on, as a line that
// works when it is pasted. The command goes to app.futureagi.com unless
// OMEGA_PLATFORM_FA_URL names another address, sends its key only to an https
// address or to its own machine, and reads that key from a file of two lines.

import { DEFAULT_OMEGA_API_BASE } from "src/sections/omega/shared/omegaClient";

import { KEY_ENV, shellQuote } from "./curl";
import { gatewayBaseUrl } from "./target";

const HOSTED = "https://app.futureagi.com";
const KEY_FILE = "~/.future-agi-key";
const LOOPBACK = /^(?:localhost|127(?:\.\d{1,3}){3}|\[::1\])$/i;
// What --org and --workspace take.
const SCOPE_ID = /^[A-Za-z0-9_.:-]{1,128}$/;

/**
 * Writes the key file, outside the project, readable by its owner only. Without
 * the two variables the shell says which one is missing, and writes nothing.
 */
export const KEY_FILE_COMMAND = `(umask 077 && printf '%s\\n' "\${${KEY_ENV.API}:?}" "\${${KEY_ENV.SECRET}:?}" > ${KEY_FILE})`;

/** Whether the command would send a key to this address at all. */
export function takesKeys(origin) {
  try {
    const { protocol, hostname } = new URL(origin);
    return (
      protocol === "https:" || (protocol === "http:" && LOOPBACK.test(hostname))
    );
  } catch {
    return false;
  }
}

/** Whether the gateway stands where the command looks for it. */
export const isWhereExpected = (origin) =>
  gatewayBaseUrl(origin) === `${origin}${DEFAULT_OMEGA_API_BASE}`;

const scopeFlag = (flag, id) =>
  id && SCOPE_ID.test(id) ? [`${flag} ${id}`] : [];

/**
 * The whole command, run in the project's folder. `scope` is the organization
 * and workspace of the page. `project` is what the form says of the version:
 * as soon as the command names one variable or secret, those are the whole set,
 * so each name is in it.
 */
export function terminalDeployCommand({ origin, scope = {}, project = {} }) {
  const { name, env = {}, secretRefs = [], studio } = project;
  const parts = [
    `omega deploy --platform --token-file ${KEY_FILE}`,
    ...scopeFlag("--org", scope.organizationId),
    ...scopeFlag("--workspace", scope.workspaceId),
    ...(name ? [`--name ${shellQuote(name)}`] : []),
    ...Object.entries(env).map(
      ([key, value]) => `--env ${shellQuote(`${key}=${value}`)}`,
    ),
    ...secretRefs.map((secret) => `--secret ${shellQuote(secret)}`),
    ...(studio === false ? ["--no-studio"] : []),
  ].join(" \\\n  ");
  return origin === HOSTED
    ? parts
    : `OMEGA_PLATFORM_FA_URL=${shellQuote(origin)} \\\n${parts}`;
}
