// What an app drawer's "Try a tool" hands this runner when the person opens
// it here ("Open in MCP tools"): the tool, the arguments typed for it (as the
// JSON text the runner edits) and the drawer's last run of it. Only a random
// id rides in the router's location state (and so the browser's history
// entry); what was typed stays in this tab's memory, one carry at a time, and
// the runner forgets it once read, so a reload or a restored session brings
// none of it back. Values that look like a secret are blanked to be typed
// again, and a large answer is not carried.

const KEY = "carriedRun";
// A name is secret-looking when, split into whole segments on "_", "-" and
// camelCase, any segment is a secret word ("client_secret_value",
// "aws_secret_access_key", "XAPIKey"), or its last segment is "token"
// ("github_token", "ghToken") other than a page cursor: "max_tokens",
// "page_token", "token_limit" and "token_type" are not.
const SECRET_WORD =
  /(^|_)(secrets?|passwords?|passwd|passphrases?|credentials?|authorization|bearer|private_?keys?|access_?keys?)(_|$)|api_?keys?(_|$)/;
const SECRET_TOKEN = /(^|_)token$/;
const CURSOR_TOKEN =
  /(^|_)(page|next_page|prev_page|previous_page|cursor)_token$/;
const SECRET_VALUE = /^\s*(bearer\s|sk-|gw_live_)/i;
const SECRET_VALUE_TEXT = /bearer\s|sk-|gw_live_/i;
const NAME_IN_TEXT = /[A-Za-z0-9_-]+/g;
const MAX_RESPONSE_CHARS = 20 * 1024;

// The one carry waiting for the runner: { id, carried }.
let waiting = null;

const isObject = (value) =>
  Boolean(value) && typeof value === "object" && !Array.isArray(value);

const secretValue = (value) =>
  typeof value === "string" && SECRET_VALUE.test(value);

function secretName(name) {
  const segments = String(name)
    .replace(/([A-Z]+)([A-Z][a-z])/g, "$1_$2")
    .replace(/([a-z0-9])([A-Z])/g, "$1_$2")
    .toLowerCase()
    .replace(/-/g, "_");
  return (
    SECRET_WORD.test(segments) ||
    (SECRET_TOKEN.test(segments) && !CURSOR_TOKEN.test(segments))
  );
}

// Anything under a secret-looking name is blanked but a yes/no or an empty
// value, which say nothing secret; a PIN typed as a number is blanked too.
const blankable = (entry) => entry !== null && typeof entry !== "boolean";

function rememberScrubbed(value, scrubbed) {
  if (value && typeof value === "object") {
    Object.values(value).forEach((part) => rememberScrubbed(part, scrubbed));
  } else if (
    typeof value === "number" ||
    (typeof value === "string" && value)
  ) {
    scrubbed.add(String(value));
  }
}

// The value with every secret-looking entry blanked. Originals stay local to
// this scrub, so a prior answer cannot hand them back through reflected output.
function blankSecrets(value, scrubbed) {
  if (Array.isArray(value))
    return value.map((entry) => blankSecrets(entry, scrubbed));
  if (isObject(value)) {
    return Object.fromEntries(
      Object.entries(value).map(([name, entry]) => {
        if (secretName(name) && blankable(entry)) {
          rememberScrubbed(entry, scrubbed);
          return [name, ""];
        }
        return [name, blankSecrets(entry, scrubbed)];
      }),
    );
  }
  if (!secretValue(value)) return value;
  rememberScrubbed(value, scrubbed);
  return "";
}

function reflectsScrubbed(value, scrubbed) {
  if (value && typeof value === "object") {
    return Object.entries(value).some(
      ([name, part]) =>
        reflectsScrubbed(name, scrubbed) || reflectsScrubbed(part, scrubbed),
    );
  }
  if (typeof value === "number") return scrubbed.has(String(value));
  if (typeof value !== "string") return false;
  return [...scrubbed].some((secret) => value.includes(secret));
}

// The arguments text with its secret-looking values blanked: as typed when
// nothing needed blanking, re-written when something did, and not carried
// when it is not JSON yet and names a secret or holds a credential.
function safeArgsText(text, scrubbed) {
  if (typeof text !== "string") return undefined;
  let parsed;
  try {
    parsed = JSON.parse(text);
  } catch {
    const names = text.match(NAME_IN_TEXT) ?? [];
    return SECRET_VALUE_TEXT.test(text) || names.some(secretName)
      ? undefined
      : text;
  }
  const blanked = blankSecrets(parsed, scrubbed);
  return JSON.stringify(blanked) === JSON.stringify(parsed)
    ? text
    : JSON.stringify(blanked, null, 2);
}

// The drawer's last run, unless it is still waiting for its answer or its
// answer is large.
function safeResult(run, scrubbed) {
  if (!isObject(run?.args) || !(run.response || run.failure)) return undefined;
  const response = isObject(run.response)
    ? run.response
    : { error: run.failure, is_error: true };
  if (JSON.stringify(response).length > MAX_RESPONSE_CHARS) return undefined;
  const args = blankSecrets(run.args, scrubbed);
  if (scrubbed.size && reflectsScrubbed(response, scrubbed)) return undefined;
  return { arguments: args, response };
}

// A fresh id for one "Open in MCP tools" link.
export function newCarryId() {
  return (
    globalThis.crypto?.randomUUID?.() ?? Math.random().toString(36).slice(2)
  );
}

// The location state for the link: the id only.
export function carriedRunLinkState(id) {
  return { [KEY]: id };
}

// Keep what the link carries, in memory, for the runner it opens.
export function carryRun(id, { tool, argsText, run }) {
  if (!id || !tool) {
    waiting = null;
    return;
  }
  const carried = { tool };
  const scrubbed = new Set();
  const text = safeArgsText(argsText, scrubbed);
  if (text !== undefined) carried.argsText = text;
  const result = safeResult(run, scrubbed);
  if (result) carried.result = result;
  if (scrubbed.size || (typeof argsText === "string" && argsText !== text)) {
    carried.requiresSensitiveReentry = true;
  }
  waiting = { id, carried };
}

// Whether the location state names a carry (read or not).
export function hasCarriedRun(state) {
  return typeof state?.[KEY] === "string";
}

// Forget the carry the location state names, once the runner has read it.
export function forgetCarriedRun(state) {
  if (waiting && hasCarriedRun(state) && waiting.id === state[KEY]) {
    waiting = null;
  }
}

// What was carried for the tool the link names: the arguments text (or null)
// and the last run (or null). Null when nothing waits under the state's id or
// it was carried for another tool.
export function readCarriedRun(state, toolName) {
  if (!waiting || !hasCarriedRun(state) || waiting.id !== state[KEY]) {
    return null;
  }
  const { carried } = waiting;
  if (!toolName || carried.tool !== toolName) return null;
  return {
    argsText: carried.argsText ?? null,
    result: carried.result ?? null,
    ...(carried.requiresSensitiveReentry && { requiresSensitiveReentry: true }),
  };
}
