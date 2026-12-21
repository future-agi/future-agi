import { parseDotEnv } from "src/pages/dashboard/harness/dotenv";

/**
 * Hosted providers' write-only fields, each mapped to the alias the
 * create/preflight contract requires for that connector. LiveKit's routing
 * check also carries the project URL and agent name under aliases, since they
 * ride the same write-only channel. A provider absent here (the chat platforms
 * other than Retell) sends no value, so its key is dropped by redaction as before.
 */
const PROVIDER_SECRET_FIELDS = {
  vapi: { apiKey: "VAPI_API_KEY" },
  retell: { apiKey: "RETELL_API_KEY" },
  retell_chat: { apiKey: "RETELL_API_KEY" },
  cua_endpoint: { bearerToken: "CUA_ENDPOINT_TOKEN" },
  website: { authCredential: "TARGET_SITE_LOGIN" },
  livekit: {
    apiKey: "LIVEKIT_API_KEY",
    apiSecret: "LIVEKIT_API_SECRET",
    verifyLivekitUrl: "LIVEKIT_URL",
    verifyAgentName: "LIVEKIT_AGENT_NAME",
  },
};

/**
 * Strip raw secrets before anything is persisted. `apiKey`, `apiSecret`,
 * `bearerToken`, `authCredential`, and `envText` carry plaintext credentials;
 * keeping them out avoids leaking into the zustand store / devtools. The
 * routing check's other inputs and its preflight-only flag go too: they are
 * used by that check alone and are not part of the build. `secretFiles` is
 * already `{name,size,secret_ref}` (no contents) and `secret_refs` (staged file
 * refs) is opaque, so both survive.
 */
export function redactSource(source) {
  const safe = { ...(source ?? {}) };
  delete safe.apiKey;
  delete safe.apiSecret;
  delete safe.bearerToken;
  delete safe.authCredential;
  delete safe.envText;
  delete safe.envValues;
  delete safe.verifyLivekitUrl;
  delete safe.verifyAgentName;
  delete safe.preflightOnlyCredentials;
  return safe;
}

/**
 * The raw `{ ALIAS: value }` map a source carries, BEFORE anything is redacted:
 *  - a hosted provider's write-only fields → their fixed aliases
 *    (VAPI_API_KEY / RETELL_API_KEY / LIVEKIT_API_KEY + LIVEKIT_API_SECRET, plus
 *    LIVEKIT_URL + LIVEKIT_AGENT_NAME for LiveKit's phone routing check)
 *  - pasted `.env` contents → one alias per assignment (parsed with parseDotEnv)
 *
 * Sent write-only as `credential_values` with preflight and create; never
 * stored here. A blank value (`KEY=`) is dropped, so both see the same set.
 */
function collectCredentialValues(source) {
  const values = {};
  const fields = PROVIDER_SECRET_FIELDS[source?.provider] || {};
  Object.entries(fields).forEach(([field, alias]) => {
    const value =
      typeof source?.[field] === "string" ? source[field].trim() : "";
    if (value) values[alias] = value;
  });
  if (source?.envText) Object.assign(values, parseDotEnv(source.envText));
  Object.entries(source?.envValues || {}).forEach(([alias, value]) => {
    if (!alias || typeof value !== "string" || !value.trim()) return;
    // A value field typed by hand is one line, so stray spaces are trimmed. A
    // value with a line break can only come from a parsed .env (a PEM, say) and
    // is sent as parsed, final newline included.
    values[alias] = /[\r\n]/.test(value) ? value : value.trim();
  });
  return Object.fromEntries(
    Object.entries(values).filter(([, value]) => value !== ""),
  );
}

/**
 * The `{ ALIAS: reference }` map for credential FILES already uploaded to the vault.
 * Preflight reads `agent.secret_refs` and nothing else, so a file left out here is
 * invisible to `credential_files` however many times it was uploaded.
 */
function fileSecretRefs(source) {
  const refs = {};
  for (const file of source?.secretFiles ?? []) {
    const alias = String(file?.environment_name || "").trim();
    if (alias && file?.secret_ref) refs[alias] = file.secret_ref;
  }
  return refs;
}

/**
 * Turn a raw panel source into what preflight/build need:
 *  - `draft`: the redacted source — safe to persist and to POST to
 *    preflight/create. Its `secret_refs` hold the staged credential files only.
 *  - `credentialValues`: the raw `{ ALIAS: value }` map for the write-only
 *    `credential_values` field of preflight and create. This is NEVER stored (it
 *    holds plaintext secrets); only `draft` is staged for build.
 *
 * Rejects if the `.env` parse fails — the caller surfaces it.
 */
export async function prepareSourceForBuild(source) {
  const credentialValues = collectCredentialValues(source);
  const fileRefs = fileSecretRefs(source);
  const withRefs = Object.keys(fileRefs).length
    ? { ...source, secret_refs: { ...(source?.secret_refs || {}), ...fileRefs } }
    : source;
  return {
    draft: redactSource(withRefs),
    credentialValues,
    buildCredentialValues: source?.preflightOnlyCredentials ? {} : credentialValues,
  };
}
