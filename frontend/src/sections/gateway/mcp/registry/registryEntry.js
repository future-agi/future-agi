// How an MCP registry entry reads and is written (agentcc/urls_mcp_registry.py).
// The rules match the API's, so the dialog refuses what the API would refuse.
import { GATEWAY_ADMIN_ONLY } from "../../constants/gatewayAdmin";

// Reverse-DNS like the official MCP registry: io.github.acme/weather.
const NAME_PATTERN = /^[A-Za-z0-9][A-Za-z0-9.-]*\/[A-Za-z0-9][A-Za-z0-9._-]*$/;
const VERSION_PATTERN = /^[A-Za-z0-9][A-Za-z0-9.+_-]*$/;

export const MAX_LENGTH = Object.freeze({
  name: 255,
  version: 64,
  description: 1000,
  remote_url: 2048,
});

export const NAME_HELP = "Reverse-DNS, e.g. io.github.acme/weather";
export const NAME_ERROR = "Use a reverse-DNS name, e.g. io.github.acme/weather";
export const VERSION_HELP = "e.g. 1.0.0";
export const VERSION_ERROR =
  "Use letters, numbers, dots, dashes, + or _, e.g. 1.0.0";
export const URL_HELP =
  "Optional. Where clients connect, e.g. https://mcp.acme.com/mcp";
export const URL_ERROR =
  "Enter an http or https URL, e.g. https://mcp.acme.com/mcp";
export const URL_USERINFO_ERROR =
  "Leave the user name and password out of the URL";
export const URL_QUERY_ERROR =
  "Leave the query and fragment (? and #) out of the URL";

export const TRANSPORTS = [
  { value: "streamable-http", label: "Streamable HTTP" },
  { value: "sse", label: "SSE" },
];

export const STATUS_HELP =
  "Teams see approved entries. A rejected server still works where it is added.";

export const REVIEW_STATUSES = [
  { value: "approved", label: "Approved", role: "success" },
  { value: "pending", label: "Pending review", role: "neutral" },
  { value: "rejected", label: "Rejected", role: "danger" },
];

export function reviewStatusOf(value) {
  return (
    REVIEW_STATUSES.find((status) => status.value === value) || {
      value,
      label: value || "Unknown",
      role: "neutral",
    }
  );
}

export function transportLabel(value) {
  return TRANSPORTS.find((t) => t.value === value)?.label || value || "";
}

// Mirror entries come from the official MCP registry and are read-only.
export const SOURCES = [
  { value: "org", label: "Your organization" },
  { value: "mirror", label: "Official registry" },
];

export function sourceLabel(entry) {
  return entry?.mirror ? "Official registry" : "Your organization";
}

export const MIRROR_READ_ONLY =
  "Entries from the official registry are read-only.";
export const MEMBER_READ_ONLY =
  "Only an Owner or Admin can edit or remove entries.";
export const ENTRY_READ_ONLY = "This entry is read-only.";

// Why a row's Edit and Remove are disabled for this caller, or null when
// they are not.
export function readOnlyReason(entry, canEdit) {
  if (!canEdit) return MEMBER_READ_ONLY;
  if (entry?.mirror) return MIRROR_READ_ONLY;
  if (!entry?.editable) return ENTRY_READ_ONLY;
  return null;
}

// "Use this server" carries an approved entry to the Servers tab's add form.
// Pending and rejected entries are not approved for use, so they do not
// offer it at all.
export const NO_REMOTE_URL = "This entry has no remote URL to connect to";

export function offersUse(entry) {
  return entry?.review_status === "approved";
}

// Why an approved entry's "Use this server" is disabled for this caller, or
// null when it is not. Mirror entries can be used: read-only is about Edit
// and Remove.
export function serverActionReason(entry, canEdit) {
  if (!canEdit) return GATEWAY_ADMIN_ONLY;
  if (!entry?.remote_url?.trim()) return NO_REMOTE_URL;
  return null;
}

export const EMPTY_FILTERS = Object.freeze({
  search: "",
  status: "",
  source: "",
});

// The rows the search (name, description, URL), status and source let
// through.
export function filterEntries(rows, filters) {
  const term = filters.search.trim().toLowerCase();
  return rows.filter(
    (entry) =>
      (!filters.status || entry.review_status === filters.status) &&
      (!filters.source ||
        (filters.source === "mirror") === Boolean(entry.mirror)) &&
      (!term ||
        [entry.name, entry.description, entry.remote_url]
          .filter(Boolean)
          .join(" ")
          .toLowerCase()
          .includes(term)),
  );
}

export const FIELDS = [
  "name",
  "version",
  "description",
  "remote_url",
  "transport",
  "review_status",
];

export const EMPTY_FORM = Object.freeze({
  name: "",
  version: "",
  description: "",
  remote_url: "",
  transport: "streamable-http",
  review_status: "approved",
});

export function formOf(entry) {
  if (!entry) return { ...EMPTY_FORM };
  return {
    name: entry.name || "",
    version: entry.version || "",
    description: entry.description || "",
    remote_url: entry.remote_url || "",
    transport: entry.transport || EMPTY_FORM.transport,
    review_status: entry.review_status || EMPTY_FORM.review_status,
  };
}

function cleaned(form) {
  return {
    name: form.name.trim(),
    version: form.version.trim(),
    description: form.description.trim(),
    remote_url: form.remote_url.trim(),
    transport: form.transport,
    review_status: form.review_status,
  };
}

// The API checks the literal value before it parses it
// (agentcc/serializers/mcp_registry.py validate_remote_url): any whitespace,
// a control character or a backslash is refused. The browser's URL parser
// would quietly encode or drop them instead, so they are refused here first.
// U+0085 is whitespace to the API but not to \s.
function hasForbiddenChar(value) {
  for (const char of value) {
    const code = char.codePointAt(0);
    if (code <= 32 || code === 127 || code === 0x85 || char === "\\")
      return true;
    if (/\s/.test(char)) return true;
  }
  return false;
}

function urlProblem(value) {
  if (!value) return null;
  if (hasForbiddenChar(value)) return URL_ERROR;
  let url;
  try {
    url = new URL(value);
  } catch {
    return URL_ERROR;
  }
  if (!["http:", "https:"].includes(url.protocol) || !url.hostname)
    return URL_ERROR;
  // Any "@" before the path is userinfo to the API, even an empty one.
  const authority = value.slice(url.protocol.length + 2).split(/[/?#]/)[0];
  if (url.username || url.password || authority.includes("@"))
    return URL_USERINFO_ERROR;
  if (value.includes("?") || value.includes("#")) return URL_QUERY_ERROR;
  return null;
}

// What is wrong with a typed value, by field. An empty required field has no
// message (the submit stays disabled); a value that breaks a rule has one.
export function validate(form) {
  const value = cleaned(form);
  const errors = {};
  if (value.name && !NAME_PATTERN.test(value.name)) errors.name = NAME_ERROR;
  if (value.version && !VERSION_PATTERN.test(value.version))
    errors.version = VERSION_ERROR;
  const url = urlProblem(value.remote_url);
  if (url) errors.remote_url = url;
  return errors;
}

export function isComplete(form) {
  return Boolean(form.name.trim() && form.version.trim());
}

const FIELD_LABELS = {
  name: "Name",
  version: "Version",
  description: "Description",
  remote_url: "Remote URL",
};

function joinLabels(labels) {
  if (labels.length <= 1) return labels.join("");
  return `${labels.slice(0, -1).join(", ")} and ${labels.at(-1)}`;
}

// Why the dialog's Add entry or Save changes is disabled, in words, or null
// when it is not: an empty required field, a field breaking a rule, or an
// edit that changes nothing. The role and an in-flight save have their own
// signs (the info alert, the spinner).
export function submitReason(form, errors, { editing, changes } = {}) {
  const goal = editing ? "save" : "add the entry";
  const empty = ["name", "version"].filter((key) => !form[key].trim());
  if (empty.length)
    return `Fill in ${joinLabels(empty.map((key) => FIELD_LABELS[key]))} to ${goal}.`;
  const broken = Object.keys(FIELD_LABELS).filter((key) => errors[key]);
  if (broken.length)
    return `Fix ${joinLabels(broken.map((key) => FIELD_LABELS[key]))} to ${goal}.`;
  if (editing && changes && Object.keys(changes).length === 0)
    return "Change a field to save.";
  return null;
}

// POST /agentcc/mcp-registry/: the six fields, always.
export function createBody(form) {
  return cleaned(form);
}

// PATCH /agentcc/mcp-registry/<id>/: only the fields that changed.
export function changedFields(entry, form) {
  const before = cleaned(formOf(entry));
  const after = cleaned(form);
  return Object.fromEntries(
    FIELDS.filter((key) => after[key] !== before[key]).map((key) => [
      key,
      after[key],
    ]),
  );
}

// A 400's field messages from the typed error envelope (details), for the
// fields the dialog shows. The app's axios (src/utils/axios.js) rejects with
// the response body itself plus statusCode; a raw axios error keeps it under
// response.data.
export function serverFieldErrors(error) {
  const details = error?.details ?? error?.response?.data?.details;
  if (!details || typeof details !== "object") return {};
  const errors = {};
  for (const key of FIELDS) {
    const messages = details[key];
    const first = Array.isArray(messages) ? messages[0] : messages;
    if (typeof first === "string" && first) errors[key] = first;
  }
  return errors;
}
