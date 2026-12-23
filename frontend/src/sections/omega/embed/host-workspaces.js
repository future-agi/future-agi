import { normalizeEmbedPath } from "./protocol";

// The Console's workspace switcher. The Console draws the dropdown in its own
// sidebar; Future AGI lists the workspaces and performs the switch:
//
//   child  -> parent  embed.workspaces.request      {version: 1}
//   parent -> child   embed.workspaces              {version: 1, items:
//                                         [{id, name, role, current}]}
//   child  -> parent  embed.workspace.switch        {version: 1, workspaceId, path}
//   parent -> child   embed.workspace.switch.result {version: 1, ok: false,
//                                         reason: "not_allowed" | "unavailable"}
//
// A message with a field outside its list, a missing field or a wrong type is
// no message. `path` is the Console route in view: a relative Console path,
// and anything else means the Console home ("/"). Only workspace ids, names,
// roles and the current flag cross the bridge.
//
// The Console publishes these names and shapes in
// omega-embed-1.additions.json.
export const WORKSPACE_MESSAGE = Object.freeze({
  request: "embed.workspaces.request",
  list: "embed.workspaces",
  switch: "embed.workspace.switch",
  result: "embed.workspace.switch.result",
});
export const WORKSPACE_VERSION = 1;
export const WORKSPACE_REFUSAL = Object.freeze({
  notAllowed: "not_allowed",
  unavailable: "unavailable",
});

const REQUEST_FIELDS = ["type", "version"];
const SWITCH_FIELDS = ["type", "version", "workspaceId", "path"];
const WORKSPACE_ID = /^[A-Za-z0-9_-]{1,64}$/;

// What every Console version accepts in one row. An older Console refuses the
// whole list, and draws no menu, for a single row outside these numbers, so
// this page never sends one: a long name is shortened, a missing name or role
// gets a word, and a longer list keeps its start and the current workspace.
export const WORKSPACE_LIMITS = Object.freeze({
  items: 200,
  name: 120,
  role: 32,
});
const NAMELESS_WORKSPACE = "Unnamed workspace";
const ROLE_NOT_KNOWN = "unknown";

const isRecord = (value) =>
  value !== null && typeof value === "object" && !Array.isArray(value);

// Exactly these own fields, each present (an `undefined` value is absent).
const hasExactlyFields = (data, fields) => {
  const keys = Object.keys(data).filter((key) => data[key] !== undefined);
  return keys.length === fields.length && fields.every((f) => keys.includes(f));
};

// A "." or ".." segment, plain or percent-encoded, in the path part (before
// any query or fragment). The page lands under the Console base, and such a
// segment would resolve out of it, so a path holding one reads as the home.
const DOT_SEGMENT = /(?:^|\/)(?:\.|%2e){1,2}(?=\/|$)/i;
const consolePath = (path) => {
  const clean = normalizeEmbedPath(path);
  if (!clean) return "/";
  return DOT_SEGMENT.test(clean.split(/[?#]/)[0]) ? "/" : clean;
};

/** The request as a clean copy, or null when it is not exactly one. */
export function readWorkspacesRequest(data) {
  if (!isRecord(data) || data.type !== WORKSPACE_MESSAGE.request) return null;
  if (!hasExactlyFields(data, REQUEST_FIELDS)) return null;
  if (data.version !== WORKSPACE_VERSION) return null;
  return { type: data.type, version: WORKSPACE_VERSION };
}

/**
 * The switch request as a clean copy, or null. A path that is not a plain
 * Console path (no scheme, no "//", no backslash, no "." or ".." segment)
 * reads as "/", the Console home; a path that is not a string makes the whole
 * message void.
 */
export function readWorkspaceSwitch(data) {
  if (!isRecord(data) || data.type !== WORKSPACE_MESSAGE.switch) return null;
  if (!hasExactlyFields(data, SWITCH_FIELDS)) return null;
  if (data.version !== WORKSPACE_VERSION) return null;
  if (typeof data.workspaceId !== "string") return null;
  if (!WORKSPACE_ID.test(data.workspaceId)) return null;
  if (typeof data.path !== "string") return null;
  return {
    type: data.type,
    version: WORKSPACE_VERSION,
    workspaceId: data.workspaceId,
    path: consolePath(data.path),
  };
}

// One line of plain text, cut by whole characters (never through an emoji).
const oneLine = (value, max) => {
  if (typeof value !== "string") return "";
  const chars = Array.from(value, (char) =>
    char.charCodeAt(0) < 32 || char.charCodeAt(0) === 127 ? " " : char,
  );
  const line = chars.join("").trim();
  if (line.length <= max) return line;
  let short = "";
  for (const char of line) {
    if (short.length + char.length > max - 1) break;
    short += char;
  }
  return `${short.trimEnd()}…`;
};

/**
 * The answer to a list request: items are {id, name, role, current}, one per
 * workspace, each within WORKSPACE_LIMITS.
 */
export const workspacesMessage = (items) => {
  const rows = new Map();
  items.forEach(({ id, name, role, current }) => {
    if (typeof id !== "string" || !WORKSPACE_ID.test(id) || rows.has(id))
      return;
    rows.set(id, {
      id,
      name: oneLine(name, WORKSPACE_LIMITS.name) || NAMELESS_WORKSPACE,
      role: oneLine(role, WORKSPACE_LIMITS.role) || ROLE_NOT_KNOWN,
      current: Boolean(current),
    });
  });
  const all = [...rows.values()];
  const sent = all.slice(0, WORKSPACE_LIMITS.items);
  const current = all.find((row) => row.current);
  if (current && !sent.includes(current)) sent[sent.length - 1] = current;
  return {
    type: WORKSPACE_MESSAGE.list,
    version: WORKSPACE_VERSION,
    items: sent,
  };
};

/** The refusal of a switch (a switch that goes ahead reloads the page). */
export const workspaceSwitchResultMessage = (reason) => ({
  type: WORKSPACE_MESSAGE.result,
  version: WORKSPACE_VERSION,
  ok: false,
  reason,
});
