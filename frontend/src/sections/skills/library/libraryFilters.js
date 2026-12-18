import {
  FRONTMATTER_KEY_PATTERN,
  LIMITS,
  SYSTEM_LABELS,
} from "src/sections/skills/constants";

/**
 * Pure functions behind the library's Filter panel and chips. Every filter
 * lives in the page's query string; readFilters validates it into a filters
 * object, and the list request, the panel rows and the chips are all computed
 * from that one object, so no chip can name a filter the request leaves out.
 * Sorting, paging and the search box text belong to the view, not to this
 * file. The file-text phrase comes from the panel's File text row; the view
 * keeps it in memory and hands it to the functions that take `content`. It
 * never enters the URL, nor the browser storage behind the chips row's Save
 * (writeSavedFilters, readSavedFilters), which holds filter params only.
 */

// Off unless the build sets VITE_SKILL_CONTENT_SEARCH=on. While the phrase is
// sent as content_search in the list request's query string, turn it on only
// where request logs (ingress, APM) strip query strings.
export const contentSearchEnabled = () =>
  import.meta.env.VITE_SKILL_CONTENT_SEARCH === "on";

const PRODUCTION = "production";
// Panel field ids and chip columns for frontmatter keys start with this.
const FM_PREFIX = "fm:";
const UUID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
const CONTROL_CHARACTER = /\p{Cc}/u;
const LOAD_DAYS = /^[0-9]{1,2}$/;

// A term's length as the server measures it: trimmed, in code points.
export const termSize = (term) => Array.from(term.trim()).length;

// Same rule as the server's clean_content_query: a Cc character anywhere
// fails, then the trimmed length must fall within the content-query limits.
export const validContentSearch = (text) => {
  if (typeof text !== "string" || CONTROL_CHARACTER.test(text)) return false;
  const size = termSize(text);
  return LIMITS.MIN_CONTENT_QUERY <= size && size <= LIMITS.MAX_CONTENT_QUERY;
};

const inLoadWindow = (count) => count >= 1 && count <= LIMITS.MAX_NO_LOAD_DAYS;

// One or two digits, inside the server's no_runtime_load_days range.
export const validLoadDays = (days) =>
  LOAD_DAYS.test(String(days ?? "")) && inLoadWindow(Number(days));

export const validAgentId = (id) => UUID.test(id || "");

// Until the agent list has the agent's name, the first 8 characters of its id
// stand in for it.
export const agentLabel = (id, name) => name || `Agent ${id.slice(0, 8)}`;

// The server's frontmatter_key field: a RegexField with a max_length.
export const validFrontmatterKey = (key) =>
  typeof key === "string" &&
  key.length <= LIMITS.MAX_FRONTMATTER_KEY &&
  FRONTMATTER_KEY_PATTERN.test(key);

const validFrontmatterValue = (value) =>
  value.length > 0 && value.length <= LIMITS.MAX_FRONTMATTER_VALUE;

// A URL change that removes every named param.
const nullParams = (names) =>
  Object.fromEntries(names.map((name) => [name, null]));

// The frontmatter triple; a request carries at most one.
const FRONTMATTER_FILTER_PARAMS = [
  "frontmatter_key",
  "frontmatter_op",
  "frontmatter_value",
];
// Every filter param: what rowsToParams sets or nulls and what
// clearedFilterParams nulls. A panel change, the panel's own clear included,
// never reaches the search box, sorting or paging.
export const PANEL_PARAMS = [
  "tag",
  "label",
  "latest_test_failed",
  "regressed_after_last_label_move",
  "no_runtime_load_days",
  ...FRONTMATTER_FILTER_PARAMS,
  "used_by_agent_id",
];

// Display names by field id, shared by panel fields and chips.
const NAMES = {
  tag: "Tag",
  label: "Label",
  latest_test: "Latest test",
  last_production_change: "Last production change",
  not_loaded_days: "Fetched, not loaded (days)",
  used_by_agent_id: "Used by",
  content_search: "File text",
};

// The property picker's category sidebar, as on Tracing. Keys are lowercase
// because each property row shows its category key as it is, as Tracing's
// "system" and "eval" rows do. Every frontmatter key, a typed one included,
// is "frontmatter" (frontmatterField); FIELD_CATEGORY has the rest.
export const FILTER_CATEGORY_LABELS = {
  skill: "Skill",
  frontmatter: "Frontmatter",
  evidence: "Evidence",
  files: "Files",
};
export const FILTER_CATEGORY_ICONS = {
  skill: "solar:book-bookmark-linear",
  frontmatter: "solar:document-text-linear",
  evidence: "solar:test-tube-linear",
  files: "solar:folder-linear",
};
const FIELD_CATEGORY = {
  tag: "skill",
  label: "skill",
  used_by_agent_id: "skill",
  latest_test: "evidence",
  last_production_change: "evidence",
  not_loaded_days: "evidence",
  content_search: "files",
};

// Words for enum values by field id, in FilterChips' fieldLabelMap shape.
// filterFields builds the enum options from the same map.
export const CHIP_VALUE_LABELS = {
  latest_test: { failed: "Failed" },
  last_production_change: { worse: "Made it worse" },
};

const portableKey = (key, label) => ({ key, label, chip: label });

// Built-in frontmatter fields: metadata.owner, then the portable SKILL.md
// keys. `chip` is the shorter name a chip uses. No endpoint lists the keys
// skills actually use, hence a fixed list.
export const FRONTMATTER_FIELDS = [
  { key: "metadata.owner", label: "Owner (metadata.owner)", chip: "Owner" },
  portableKey("license", "License"),
  portableKey("compatibility", "Compatibility"),
  portableKey("allowed-tools", "Allowed tools"),
];
const FRONTMATTER_CHIP_NAMES = new Map(
  FRONTMATTER_FIELDS.map((field) => [field.key, field.chip]),
);
const frontmatterName = (key) =>
  FRONTMATTER_CHIP_NAMES.get(key) ?? `Frontmatter: ${key}`;
// A request carries one frontmatter match, so every frontmatter field, a
// typed key included, shares one panel row group.
const FRONTMATTER_ROW_GROUP = "frontmatter";

// [panel operator, frontmatter_op] pairs, in the order TraceFilterPanel lists
// its string operators. The presence pairs cross on purpose: the panel's
// "is null" asks for skills without the key, which the API calls is_not_set.
const OPERATORS = [
  ["in", "equals"],
  ["not_in", "not_equals"],
  ["contains", "contains"],
  ["not_contains", "not_contains"],
  ["starts_with", "starts_with"],
  ["ends_with", "ends_with"],
  ["is_null", "is_not_set"],
  ["is_not_null", "is_set"],
];
const TEXT_OPERATORS = OPERATORS.map(([panel]) => panel);
// Panel operator to frontmatter_op. A string row can also come back as plain
// equals or not_equals once the panel normalises it, so those map too. Maps,
// not objects, so a name like "toString" never matches.
const API_OP = new Map([
  ...OPERATORS,
  ["equals", "equals"],
  ["not_equals", "not_equals"],
]);
// frontmatter_op to the panel operator a row and a chip show.
const PANEL_OP = new Map(OPERATORS.map(([panel, api]) => [api, panel]));
const PRESENCE_OPS = new Set(["is_set", "is_not_set"]);

// The URL's frontmatter triple as { key, op, value }, with no value for a
// presence op. Null for a key the server would refuse or a value-taking op
// with no usable value. An op outside PANEL_OP falls back to equals, the
// server's own default.
function frontmatterFrom(params) {
  const key = params.get("frontmatter_key") ?? "";
  if (!validFrontmatterKey(key)) return null;
  const asked = params.get("frontmatter_op");
  const op = PANEL_OP.has(asked) ? asked : "equals";
  if (PRESENCE_OPS.has(op)) return { key, op };
  const value = (params.get("frontmatter_value") ?? "").trim();
  return validFrontmatterValue(value) ? { key, op, value } : null;
}

/**
 * Validates the query string into the filters object the rest of this file
 * works from. A value the server would refuse comes back empty, so it is
 * neither requested nor shown as a chip. Without skill traces the day count
 * and the regression flag are ignored. With them, a regression flag next to
 * no label gains label=production; next to any other label it is ignored.
 */
export function readFilters(params, { traces = false } = {}) {
  const read = (name) => (params.get(name) ?? "").trim();
  const filters = {
    tag: read("tag"),
    label: read("label"),
    frontmatter: frontmatterFrom(params),
    latestTestFailed: read("latest_test_failed") === "true",
    regressed: false,
    noRuntimeLoadDays: null,
    agentId: "",
  };
  const agentId = read("used_by_agent_id");
  if (validAgentId(agentId)) filters.agentId = agentId;
  if (!traces) return filters;
  const days = read("no_runtime_load_days");
  if (validLoadDays(days)) filters.noRuntimeLoadDays = Number(days);
  if (
    read("regressed_after_last_label_move") === "true" &&
    (filters.label === "" || filters.label === PRODUCTION)
  ) {
    filters.regressed = true;
    filters.label = PRODUCTION;
  }
  return filters;
}

const FILTER_KEYS = [
  "tag",
  "label",
  "frontmatter",
  "latestTestFailed",
  "regressed",
  "noRuntimeLoadDays",
  "agentId",
];

// Whether any field of the filters object is set.
export const hasFilters = (filters) =>
  FILTER_KEYS.some((name) => Boolean(filters[name]));

/**
 * useSkillsList arguments for the filters. tag and label are always present,
 * possibly empty; every other key is added only when its filter is set, since
 * the server rejects an empty evidence param. contentSearch needs both the
 * build flag and a phrase that validContentSearch accepts.
 */
export function filterRequest(filters, content = "") {
  const request = { tag: filters.tag, label: filters.label };
  const { frontmatter } = filters;
  if (frontmatter) {
    request.frontmatterKey = frontmatter.key;
    request.frontmatterOp = frontmatter.op;
    if (!PRESENCE_OPS.has(frontmatter.op))
      request.frontmatterValue = frontmatter.value;
  }
  if (contentSearchEnabled() && validContentSearch(content))
    request.contentSearch = content.trim();
  if (filters.latestTestFailed) request.latestTestFailed = true;
  if (filters.noRuntimeLoadDays)
    request.noRuntimeLoadDays = filters.noRuntimeLoadDays;
  if (filters.regressed) request.regressedAfterLastLabelMove = true;
  if (filters.agentId) request.usedByAgentId = filters.agentId;
  return request;
}

/**
 * The URL params a filters object stands for, set filters only, in
 * PANEL_PARAMS order: what the chips row's Save stores and what bringing the
 * saved filters back writes. A regression keeps its label=production, as in
 * the URL. The file phrase is not a filter param, so it is never among them.
 */
export function filterParams(filters) {
  const params = {};
  if (filters.tag) params.tag = filters.tag;
  if (filters.label) params.label = filters.label;
  if (filters.latestTestFailed) params.latest_test_failed = "true";
  if (filters.regressed) params.regressed_after_last_label_move = "true";
  if (filters.noRuntimeLoadDays)
    params.no_runtime_load_days = String(filters.noRuntimeLoadDays);
  const { frontmatter } = filters;
  if (frontmatter) {
    params.frontmatter_key = frontmatter.key;
    params.frontmatter_op = frontmatter.op;
    if (!PRESENCE_OPS.has(frontmatter.op))
      params.frontmatter_value = frontmatter.value;
  }
  if (filters.agentId) params.used_by_agent_id = filters.agentId;
  return params;
}

// Tracing's Save on the chips row keeps the filters in this browser. The key
// names this screen and the organization, workspace and user (the Skills
// scope key), so one login's saved filters never reach another's library.
const SAVED_FILTERS_PREFIX = "skills.library.filters";

// The Skills scope key is the JSON identity [organization, workspace, user].
// One whose user slot is empty (signed out, or a session still loading) names
// no one, and every login passing through that state in this browser would
// share its key, so it gets none. A key that is not that identity is used as
// it is.
const scopeNamesUser = (scopeKey) => {
  let identity;
  try {
    identity = JSON.parse(scopeKey);
  } catch {
    return true;
  }
  if (!Array.isArray(identity)) return true;
  const user = identity[2];
  return (typeof user === "string" && user !== "") || typeof user === "number";
};

export const savedFiltersKey = (scopeKey) =>
  scopeKey && scopeNamesUser(scopeKey)
    ? `${SAVED_FILTERS_PREFIX}:${scopeKey}`
    : null;

// Storage is optional: where the browser refuses it (a blocked origin, a full
// quota) every call below does nothing. `storage` stands in for tests. Reading
// window.localStorage can itself throw, so it happens inside each try.
const browserStorage = (storage) => storage ?? window.localStorage;

// Stores filterParams(filters) under `key`; true once stored.
export function writeSavedFilters(key, filters, { storage } = {}) {
  if (!key) return false;
  try {
    browserStorage(storage).setItem(key, JSON.stringify(filterParams(filters)));
    return true;
  } catch {
    return false;
  }
}

/**
 * The filter params stored under `key`, as they were stored: each PANEL_PARAMS
 * name whose value is a string with some text, and nothing else, so never the
 * search text or the file phrase. Their values are not checked here. The view
 * writes them to the URL and reads them back with readFilters and the live
 * skill-traces flag, as it reads a link: a filter the flag holds back applies
 * once the flag is on, and one the server would refuse is dropped there. Null
 * when no such param is stored or storage can't be read.
 */
export function readSavedFilters(key, { storage } = {}) {
  if (!key) return null;
  try {
    const stored = JSON.parse(browserStorage(storage).getItem(key) ?? "null");
    if (!stored || typeof stored !== "object" || Array.isArray(stored))
      return null;
    const params = {};
    PANEL_PARAMS.forEach((name) => {
      const value = Object.prototype.hasOwnProperty.call(stored, name)
        ? stored[name]
        : undefined;
      if (typeof value === "string" && value.trim() !== "")
        params[name] = value;
    });
    return Object.keys(params).length ? params : null;
  } catch {
    return null;
  }
}

export function removeSavedFilters(key, { storage } = {}) {
  if (!key) return;
  try {
    browserStorage(storage).removeItem(key);
  } catch {
    // Storage is optional; nothing was saved where it is refused.
  }
}

const frontmatterField = (key, label) => ({
  id: `${FM_PREFIX}${key}`,
  label,
  type: "text",
  multiple: false,
  operators: TEXT_OPERATORS,
  category: "frontmatter",
});

// Words a typed key is taken to mean something listed by, ignoring case: a
// built-in key, or a field's name ("tag" is the Tag row, "License" the
// built-in license key).
const LISTED_WORDS = new Set(
  [
    ...FRONTMATTER_FIELDS.flatMap((field) => [field.key, field.label]),
    ...Object.values(NAMES),
  ].map((word) => word.toLowerCase()),
);

/**
 * FilterButton's `customField`: any frontmatter key typed into the panel's
 * property search becomes a row of its own, with the same operators as the
 * built-in keys, the way Tracing takes an exact attribute. A built-in key or
 * a field's name, in any case, is already listed, and a key the server would
 * refuse names nothing.
 */
export const FRONTMATTER_KEY_FIELD = {
  label: "Use frontmatter key",
  fromSearch: (text) => {
    const key = String(text ?? "").trim();
    if (!validFrontmatterKey(key) || LISTED_WORDS.has(key.toLowerCase()))
      return null;
    return {
      ...frontmatterField(key, frontmatterName(key)),
      rowGroup: FRONTMATTER_ROW_GROUP,
    };
  },
};

const choiceField = (id, options, more = {}) => ({
  id,
  label: NAMES[id],
  type: "enum",
  options,
  operators: ["equals"],
  ...more,
});
const wordOptions = (words) =>
  Object.entries(words).map(([value, label]) => ({ value, label }));

/**
 * Field schema for FilterButton, in panel order: Tag, Label, Used by, the
 * frontmatter keys, Latest test, then the load-based fields with skill traces
 * and File text when the build allows file search.
 *
 * The URL's own frontmatter key, label and agent are passed in so that a link
 * made elsewhere still has a row to show them in: a valid key missing from
 * FRONTMATTER_FIELDS becomes an extra text field, and a label missing from
 * SYSTEM_LABELS or an agent missing from `agents` becomes an extra option,
 * named `agentName` once the view knows it. `tags` are suggestions only; the
 * Tag row also takes any tag typed into its value list, in its own case, as
 * the server matches tags exactly.
 *
 * With `onAgentSearch`, the Used by value list searches agents on the server:
 * its settled search goes to `onAgentSearch`, `agents` is the answer for
 * `agentSearch`, `agentsLoading` is a first load, and a failed read
 * (`agentsFailed`) shows the panel's read message with Retry calling
 * `onAgentRetry`. While the answer has no agents, or failed, the list says
 * so, even with the URL's agent listed under the words. That agent is listed
 * only while nothing is searched, and its name stays on the row and in a
 * Query token either way.
 *
 * Every filter takes one value and a request one frontmatter match, so each
 * field, and the frontmatter keys together, go on one panel row at a time.
 * Each field also names its picker category (FILTER_CATEGORY_LABELS).
 */
export function filterFields({
  traces = false,
  frontmatterKey = "",
  label = "",
  tags = [],
  agents = [],
  agentId = "",
  agentName = "",
  agentSearch = "",
  onAgentSearch,
  onAgentRetry,
  agentsLoading = false,
  agentsFailed = false,
  contentSearch = false,
} = {}) {
  const labels = [...SYSTEM_LABELS];
  if (label && !labels.includes(label)) labels.push(label);
  const tagOptions = [...new Set(tags)]
    .sort()
    .map((value) => ({ value, label: value }));
  const agentOptions = agents.map((agent) => ({
    value: agent.id,
    label: agent.name || agentLabel(agent.id, ""),
  }));
  const agentNames = Object.fromEntries(
    agentOptions.map((option) => [option.value, option.label]),
  );
  if (agentId && !agentNames[agentId])
    agentNames[agentId] = agentLabel(agentId, agentName);
  const searching = String(agentSearch ?? "").trim() !== "";
  if (
    agentId &&
    !searching &&
    !agentOptions.some((option) => option.value === agentId)
  )
    agentOptions.push({ value: agentId, label: agentNames[agentId] });
  const noAgentsText = agentsFailed
    ? "Couldn't load agents."
    : !agentsLoading && agents.length === 0
      ? searching
        ? "No matching agents"
        : "No agents yet"
      : "";
  const agentSearchProps = onAgentSearch
    ? {
        onSearch: onAgentSearch,
        loading: agentsLoading,
        failed: agentsFailed,
        ...(onAgentRetry ? { onRetry: onAgentRetry } : {}),
        ...(noAgentsText ? { noOptionsText: noAgentsText } : {}),
      }
    : {};
  const keyFields = FRONTMATTER_FIELDS.map((field) =>
    frontmatterField(field.key, field.label),
  );
  if (
    validFrontmatterKey(frontmatterKey) &&
    !FRONTMATTER_CHIP_NAMES.has(frontmatterKey)
  )
    keyFields.push(
      frontmatterField(frontmatterKey, frontmatterName(frontmatterKey)),
    );
  const fields = [
    choiceField("tag", tagOptions, {
      multiple: false,
      allowCustomValue: true,
      caseSensitive: true,
    }),
    choiceField("label", labels.map((value) => ({ value, label: value }))),
    choiceField("used_by_agent_id", agentOptions, {
      multiple: false,
      allowCustomValue: false,
      ...(Object.keys(agentNames).length ? { valueLabels: agentNames } : {}),
      ...agentSearchProps,
    }),
    ...keyFields,
    // valueLabels name the values in a Query token too ("Failed", not "failed").
    choiceField("latest_test", wordOptions(CHIP_VALUE_LABELS.latest_test), {
      valueLabels: CHIP_VALUE_LABELS.latest_test,
    }),
  ];
  if (traces)
    fields.push(
      choiceField(
        "last_production_change",
        wordOptions(CHIP_VALUE_LABELS.last_production_change),
        { valueLabels: CHIP_VALUE_LABELS.last_production_change },
      ),
      {
        id: "not_loaded_days",
        label: NAMES.not_loaded_days,
        type: "number",
        operators: ["equals"],
      },
    );
  if (contentSearch)
    fields.push({
      id: "content_search",
      label: NAMES.content_search,
      type: "text",
      multiple: false,
      operators: ["contains"],
      // The phrase can quote private file text: no session replay of its box.
      blockReplay: true,
    });
  return fields.map((field) => ({
    ...field,
    category: field.category ?? FIELD_CATEGORY[field.id],
    rowGroup: field.id.startsWith(FM_PREFIX) ? FRONTMATTER_ROW_GROUP : field.id,
  }));
}

/**
 * One entry per set filter, in row and chip order: tag, label, frontmatter,
 * latest test, regression, days, agent, then the file phrase. `kind` picks
 * the row type; only text entries carry an operator of their own. The label
 * entry is skipped while `regressed` is set: that label is always production,
 * which the regression entry already implies.
 */
function activeEntries(filters, content = "") {
  const entries = [];
  const add = (key, field, kind, value, more = {}) =>
    entries.push({ key, field, kind, value, name: NAMES[field], ...more });
  if (filters.tag) add("tag", "tag", "choice", filters.tag);
  if (filters.label && !filters.regressed)
    add("label", "label", "choice", filters.label);
  if (filters.frontmatter) {
    const { key, op, value = "" } = filters.frontmatter;
    add("frontmatter", `${FM_PREFIX}${key}`, "text", value, {
      name: frontmatterName(key),
      operator: PANEL_OP.get(op),
    });
  }
  if (filters.latestTestFailed)
    add("latest_test", "latest_test", "choice", "failed");
  if (filters.regressed)
    add("regressed", "last_production_change", "choice", "worse");
  if (filters.noRuntimeLoadDays)
    add("days", "not_loaded_days", "number", String(filters.noRuntimeLoadDays));
  if (filters.agentId)
    add("agent", "used_by_agent_id", "choice", filters.agentId);
  if (content)
    add("content", "content_search", "text", content, {
      operator: "contains",
    });
  return entries;
}

const ROW_TYPE = { text: "string", choice: "categorical", number: "number" };

// activeEntries as FilterButton `value` rows. A text value stays a plain
// string for the panel's free-text box; an enum value becomes a one-item list.
// `content` is the file phrase, which has a File text row of its own. The
// frontmatter row carries its row group itself: a key outside the built-in
// list stops being a listed field once its value is cleared, and the row
// must still hold the group so no second frontmatter row can be added.
export function filtersToRows(filters, { content = "" } = {}) {
  return activeEntries(filters, content).map((entry) => ({
    field: entry.field,
    fieldType: ROW_TYPE[entry.kind],
    operator: entry.operator ?? "equals",
    value: entry.kind === "choice" ? [entry.value] : entry.value,
    ...(entry.key === "frontmatter" ? { rowGroup: FRONTMATTER_ROW_GROUP } : {}),
  }));
}

// A row's first value as a trimmed string, "" when there is none.
const rowValue = (value) => {
  const first = Array.isArray(value) ? value[0] : value;
  return first == null ? "" : String(first).trim();
};

// The frontmatter triple for one panel row, or {} when the server would
// refuse it: a bad key, an unknown operator, or a missing or oversized value.
function frontmatterParams(row) {
  if (!row?.op || !validFrontmatterKey(row.key)) return {};
  const match = { frontmatter_key: row.key, frontmatter_op: row.op };
  if (PRESENCE_OPS.has(row.op)) return match;
  return validFrontmatterValue(row.value)
    ? { ...match, frontmatter_value: row.value }
    : {};
}

/**
 * The URL change for the panel's rows, `rows` being null after the panel's
 * own clear. It starts from every PANEL_PARAMS key at null and fills in what
 * the rows ask for, so the panel's clear also clears the agent. A request
 * carries one frontmatter triple, and the panel offers the frontmatter keys
 * on one row at a time (their shared rowGroup, in the Basic tab and as Query
 * tokens), so one fm: row arrives;
 * should several ever arrive, the last one counts. A
 * regression row writes its flag together with label=production, unless a
 * Label row asks for another label; then the flag stays off. The File text
 * row writes no param: rowsToContent reads it.
 */
export function rowsToParams(rows, { traces = false } = {}) {
  const next = nullParams(PANEL_PARAMS);
  let worse = false;
  let lastFrontmatter = null;
  for (const row of rows ?? []) {
    const field = typeof row?.field === "string" ? row.field : "";
    const value = rowValue(row?.value);
    if (field.startsWith(FM_PREFIX)) {
      lastFrontmatter = {
        key: field.slice(FM_PREFIX.length),
        op: API_OP.get(row.operator),
        value,
      };
      continue;
    }
    switch (field) {
      case "tag":
      case "label":
        if (value) next[field] = value;
        break;
      case "latest_test":
        if (value === "failed") next.latest_test_failed = "true";
        break;
      case "last_production_change":
        if (traces && value === "worse") worse = true;
        break;
      case "not_loaded_days":
        if (traces && validLoadDays(value))
          next.no_runtime_load_days = String(Number(value));
        break;
      case "used_by_agent_id":
        if (validAgentId(value)) next.used_by_agent_id = value;
        break;
      default:
        break;
    }
  }
  if (worse && (next.label === null || next.label === PRODUCTION)) {
    next.label = PRODUCTION;
    next.regressed_after_last_label_move = "true";
  }
  return { ...next, ...frontmatterParams(lastFrontmatter) };
}

// The file phrase from the panel's last File text row, trimmed. "" when the
// build has no file search, when there is no such row, or when the server
// would refuse the text (too short, too long, or with a control character).
export function rowsToContent(rows) {
  const row = [...(rows ?? [])]
    .reverse()
    .find((item) => item?.field === "content_search");
  const value = row ? rowValue(row.value) : "";
  return contentSearchEnabled() && validContentSearch(value) ? value : "";
}

const FILE_TEXT_TOOLTIP = "Searches each skill's latest published version.";

const chipItem = ({ key, field, name, operator, value }, tooltip) => ({
  key,
  column_id: field,
  display_name: name,
  filter_config: {
    filter_type: "text",
    filter_op: operator,
    // A presence match has no value to show.
    filter_value: value === "" ? "" : [value],
  },
  ...(tooltip ? { tooltip } : {}),
});

/**
 * extraFilters items for FilterChips, one per activeEntries entry and in the
 * same order as the panel rows. `key` is what the view passes to
 * chipRemovalParams, and the view also checks it for "content". The file
 * chip's tooltip is fixed text: a MUI tooltip is portalled out of the
 * ph-no-capture box that keeps the phrase away from PostHog.
 */
export function filterChips(filters, { content = "" } = {}) {
  return activeEntries(filters, content).map((entry) =>
    chipItem(
      // FilterChips prints "in" with a single value as "=".
      { ...entry, operator: entry.operator ?? "in" },
      entry.key === "content" ? FILE_TEXT_TOOLTIP : undefined,
    ),
  );
}

// Params nulled per chip key. "regressed" takes label with it, or readFilters
// would keep label=production as a filter of its own. "content" has no entry:
// the phrase is view state, and the view clears it.
const CHIP_PARAMS = new Map([
  ["tag", ["tag"]],
  ["label", ["label"]],
  ["frontmatter", FRONTMATTER_FILTER_PARAMS],
  ["latest_test", ["latest_test_failed"]],
  ["regressed", ["regressed_after_last_label_move", "label"]],
  ["days", ["no_runtime_load_days"]],
  ["agent", ["used_by_agent_id"]],
]);

export function chipRemovalParams(key) {
  return nullParams(CHIP_PARAMS.get(key) ?? []);
}

export const clearedFilterParams = () => nullParams(PANEL_PARAMS);

const RETRY_LINE = "Try a different search or clear the filters.";
const FILE_SEARCH_LINE =
  "File text search looks in each skill's latest published version.";

// Empty-list copy for one filter set on its own, by activeEntries key.
function singleFilterCopy(entry, { filters, agentName }) {
  switch (entry.key) {
    case "latest_test":
      return { title: "No skill's latest test failed.", lines: [RETRY_LINE] };
    case "regressed":
      return {
        title: "No skill got worse after its last production change.",
        lines: [RETRY_LINE],
      };
    case "days": {
      const days = filters.noRuntimeLoadDays;
      const span = days === 1 ? "day" : `${days} days`;
      return {
        title: `Every skill fetched by an app that reports loads was loaded in the last ${span}.`,
        lines: ["Apps that can't report loads aren't counted."],
      };
    }
    case "agent":
      return {
        title: `${agentName || "This agent"} doesn't use any skills yet.`,
        lines: [RETRY_LINE],
      };
    default:
      return null;
  }
}

/**
 * Title and lines for the empty list. In order of precedence: a typed search;
 * the copy for a latest-test, regression, days or agent filter set on its
 * own; otherwise the generic title. A file phrase adds FILE_SEARCH_LINE to
 * the search and generic copy. Every call returns new arrays.
 */
export function noResultsCopy({
  search = "",
  filters,
  content = "",
  agentName = "",
}) {
  const term = search.trim();
  const fileLines = content ? [FILE_SEARCH_LINE] : [];
  if (term)
    return {
      title: `No skills match "${term}"`,
      lines: [RETRY_LINE, ...fileLines],
    };
  const entries = activeEntries(filters, content);
  const single =
    entries.length === 1
      ? singleFilterCopy(entries[0], { filters, agentName })
      : null;
  if (single) return single;
  return {
    title: "No skills match your filters",
    lines: [RETRY_LINE, ...fileLines],
  };
}
