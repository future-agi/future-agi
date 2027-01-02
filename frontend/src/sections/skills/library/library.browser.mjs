/* eslint-env node */
// Preview set and smoke check for the search-first Skills library.
//
// Vite serves the real SkillsLibraryView, NewSkillDialog and ImportSkillsDialog
// with the design-system theme. The data, scope and auth hooks they call are
// swapped for synthetic fixtures, so there is no backend, no sign-in and no real
// data. Playwright drives the page and writes to
// src/sections/skills/library/.screenshots:
//   - numbered 1440x900 screenshots of the library's main states,
//   - walkthrough.webm, a short recording of search, the Filter panel and the chips,
//   - manifest.json, every file with a caption, plus any step that failed,
//   - checks/, the smoke checks: light and dark, 1280 and 390 px, every state.
//
// Run from frontend/, with Playwright installed outside the repository:
//   PLAYWRIGHT_MODULE=/abs/path/to/node_modules/playwright/index.mjs node src/sections/skills/library/library.browser.mjs
// Set SKILLS_CHROME_PATH=/abs/path/to/chrome to use another Chromium build.
import assert from "node:assert/strict";
import { access, mkdir, mkdtemp, readdir, realpath, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { createServer, searchForWorkspaceRoot } from "vite";

const playwrightEntry = process.env.PLAYWRIGHT_MODULE;
assert(playwrightEntry, "Set PLAYWRIGHT_MODULE to the absolute path of Playwright's entry file, installed outside the repository.");
const playwrightModule = await import(pathToFileURL(playwrightEntry).href);
// The ESM entry exports chromium by name; a CommonJS build hangs it off default.
const { chromium } = playwrightModule.chromium ? playwrightModule : playwrightModule.default ?? {};
assert(chromium, `${playwrightEntry} does not export chromium.`);

const root = process.cwd();
const LIBRARY_DIR = path.join(root, "src/sections/skills/library");
const OUTPUT_DIR = path.join(LIBRARY_DIR, ".screenshots");
const CHECKS_DIR = path.join(OUTPUT_DIR, "checks");
const VIEWPORT = { width: 1440, height: 900 };

try {
  await access(path.join(LIBRARY_DIR, "SkillsLibraryView.jsx"));
} catch {
  throw new Error("Run this from frontend/: it finds src/ through the working directory.");
}
// Each run starts from an empty folder, so manifest.json lists only its own files.
await rm(OUTPUT_DIR, { recursive: true, force: true });
await mkdir(CHECKS_DIR, { recursive: true });
// node_modules is shared between VM lanes, so Vite's writable cache stays private to this run.
const cacheRoot = await mkdtemp(path.join(LIBRARY_DIR, ".browser-cache-"));
const videoDir = await mkdtemp(path.join(os.tmpdir(), "skills-library-video-"));

// ---------------------------------------------------------------------------
// Synthetic fixtures: invented skills, agents and owners. No real names, emails
// or keys. Agent ids are UUID-shaped because the Used by filter takes only UUIDs.

const SCOPE = {
  organizationId: "00000000-0000-4000-8000-00000000000a",
  workspaceId: "00000000-0000-4000-8000-00000000000b",
  userId: "00000000-0000-4000-8000-00000000000c",
};
const AGENTS = [
  { key: "support", id: "00000000-0000-4000-8000-0000000000a1", name: "Support triage agent" },
  { key: "billing", id: "00000000-0000-4000-8000-0000000000a2", name: "Billing helper agent" },
];
const PEOPLE = {
  support: { id: "person-support-lead", name: "Support Lead" },
  billing: { id: "person-billing-ops", name: "Billing Ops" },
  platform: { id: "person-platform-team", name: "Platform Team" },
};

// One entry per skill. `labels` maps each label to the version it points at.
// `owner` is the SKILL.md metadata.owner value. `loaded` counts runtime loads in
// 7 days, null meaning the app can't report loads. `file` is the one file that
// file search reads; `withheld` keeps a skill out of file search, as the server
// does for a release holding credential-like text.
const SKILLS = [
  {
    name: "refund-policy",
    description: "Use when a customer asks for money back. Covers the 30-day window, partial refunds and store credit.",
    tags: ["support", "refunds"],
    owner: "support-emea",
    latest: 4,
    labels: { production: 4 },
    draft: true,
    fetched: 1284,
    loaded: 1102,
    agents: ["support", "billing"],
    hoursAgo: 3,
    editor: "support",
    file: {
      path: "SKILL.md",
      version: 4,
      text: "Refunds are allowed within 30 days of delivery. After 30 days, offer store credit instead of a refund and say how long it stays valid. Partial refunds need the order number and the item list.",
    },
  },
  {
    name: "escalation-guide",
    description: "Use when a conversation needs a person. Lists who to page and what to put in the handoff.",
    tags: ["support", "escalation"],
    owner: "support-emea",
    latest: 4,
    labels: { production: 3 },
    testFailed: true,
    fetched: 642,
    loaded: 590,
    move: { verdict: "watching", toVersion: 3 },
    agents: ["support"],
    hoursAgo: 26,
    editor: "support",
    file: {
      path: "SKILL.md",
      version: 4,
      text: "Page the on-call lead when a customer mentions a safety issue, a legal threat or a payment made twice. Write one line on what was tried and paste the ticket link.",
    },
  },
  {
    name: "reply-tone",
    description: "Use when drafting any customer reply. Sets tone, length and sign-off.",
    tags: ["support", "writing"],
    owner: "support-na",
    latest: 7,
    labels: { production: 7 },
    worse: true,
    fetched: 2210,
    loaded: 2034,
    move: { verdict: "worse", toVersion: 7 },
    agents: ["support", "billing"],
    hoursAgo: 50,
    editor: "support",
    file: {
      path: "SKILL.md",
      version: 7,
      text: "Keep replies under 120 words. Open with the answer, not an apology. Sign off with the first name of the agent persona and never promise a delivery date.",
    },
  },
  {
    name: "returns-desk",
    description: "Use when a customer wants to return an item, swap a size or get store credit.",
    tags: ["support", "returns", "refunds"],
    owner: "support-emea",
    latest: 2,
    labels: { production: 2 },
    draft: true,
    fetched: 418,
    loaded: 377,
    agents: ["support"],
    hoursAgo: 5,
    editor: "support",
    file: {
      path: "references/exchanges.md",
      version: 2,
      text: "Exchanges for a different size ship free. If the new size is out of stock, issue store credit for the full price and send the code within one business day.",
    },
  },
  {
    name: "gift-wrapping",
    description: "Use when an order asks for gift wrap, a gift note or a gift receipt.",
    tags: ["orders"],
    owner: "fulfilment",
    latest: 3,
    labels: { production: 2 },
    fetched: 96,
    loaded: 81,
    agents: ["support"],
    hoursAgo: 120,
    editor: null,
    file: {
      path: "references/gift-receipts.md",
      version: 3,
      text: "A gift receipt hides the price. Returns made with a gift receipt are refunded as store credit to the person returning the item, never to the original card.",
    },
  },
  {
    name: "shipping-desk",
    description: "Use when a customer asks where an order is, or about delivery times and carriers.",
    tags: ["orders", "shipping"],
    owner: "fulfilment",
    latest: 5,
    labels: { production: 5 },
    fetched: 57,
    loaded: 0,
    agents: ["support"],
    hoursAgo: 72,
    editor: "platform",
    file: {
      path: "SKILL.md",
      version: 5,
      text: "Look up the tracking number first. Standard delivery takes three to five business days; express takes one to two. Never guess a carrier.",
    },
  },
  {
    name: "billing-desk",
    description: "Use when a customer asks about an invoice, a duplicate charge or refund timing.",
    tags: ["billing"],
    owner: "billing-ops",
    latest: 3,
    labels: { production: 3 },
    fetched: 733,
    loaded: 701,
    agents: ["billing"],
    hoursAgo: 9,
    editor: "billing",
    file: {
      path: "SKILL.md",
      version: 3,
      text: "Duplicate charges are reversed by the payment provider within 5 to 10 business days. Do not promise a faster timeline and do not ask for card details.",
    },
  },
  {
    // File search leaves this one out, so the file-search scene shows the
    // "weren't searched" notice.
    name: "vault-settings",
    description: "Use when explaining where account and security settings live. Never asks for or shares credentials.",
    tags: ["platform", "security"],
    owner: "platform",
    latest: 2,
    labels: { staging: 2 },
    fetched: 12,
    loaded: null,
    agents: [],
    withheld: true,
    hoursAgo: 300,
    editor: "platform",
  },
  {
    name: "handoff-checklist",
    description: "Use when passing a ticket to another team: a short checklist of what to include.",
    tags: ["support"],
    owner: "support-emea",
    latest: null,
    labels: {},
    draft: true,
    fetched: 0,
    loaded: null,
    agents: [],
    hoursAgo: 1,
    editor: "support",
  },
];

const TEMPLATE_IDS = ["support-policy", "code-review", "incident-triage", "research-brief", "trace-debugging", "eval-writer"];
const TEMPLATES = [
  { id: "blank", title: "Blank", description: "Write your own." },
  ...TEMPLATE_IDS.map((id) => {
    const words = id.split("-").join(" ");
    return { id, title: words, description: `Use when reviewing ${words} with your team.` };
  }),
];

// One bundle per import status; only "changed" carries a warning and only
// "invalid" an error, which is what the dialog's checks below rely on.
const IMPORT_COUNTS = {
  new: { errors: 0, warnings: 0 },
  changed: { errors: 0, warnings: 1 },
  unchanged: { errors: 0, warnings: 0 },
  invalid: { errors: 1, warnings: 0 },
};
const SHORT_DESCRIPTION = {
  code: "description_short",
  severity: "warning",
  message: "Describe when to use this skill.",
  path: "SKILL.md",
};
const IMPORT_PREVIEW = {
  bundles: Object.entries(IMPORT_COUNTS).map(([status, counts]) => ({
    key: status,
    name: `skill-${status}`,
    root: `skills/${status}`,
    status,
    fileCount: 3,
    totalBytes: 1024,
    checks: {
      summary: { ...counts, infos: 0 },
      items: counts.warnings ? [SHORT_DESCRIPTION] : [],
    },
  })),
  rejected: [],
  skipped: [".DS_Store"],
};

const FIXTURE = {
  scope: SCOPE,
  agents: AGENTS,
  people: PEOPLE,
  skills: SKILLS,
  templates: TEMPLATES,
  importPreview: IMPORT_PREVIEW,
};

// The browser-side fixture module. Its hooks carry the real hooks' names and
// return shapes. The code is plain JavaScript inside String.raw: no JSX, no
// backticks, no template placeholders and no backslashes, so it reaches the
// browser exactly as written here.
const DATA_MODULE = [
  `const FIXTURE = ${JSON.stringify(FIXTURE)};`,
  String.raw`
// Every hook hands back the same object for the same request, as React Query
// does, so effects that depend on an answer never loop.
const NOW = Date.now();
const HOUR_MS = 60 * 60 * 1000;
// Narrower than the server's snippet, so the short synthetic files still show a trimmed one.
const SNIPPET_WIDTH = 96;
const ELLIPSIS = "…";
const noop = () => {};
const lowered = (value) => (value == null ? "" : String(value)).toLowerCase();
// ?fixture=refreshing answers with rows while a refetch is still running;
// ?fixture=tags serves the 26 tagged skills the Tag filter check pages through.
const fixtureMode = () => new URLSearchParams(window.location.search).get("fixture") || "";

const agentIdByKey = new Map(FIXTURE.agents.map((agent) => [agent.key, agent.id]));
// What a list row does not carry but the filters need, by skill id.
const details = new Map();

function toRow(entry) {
  const id = "skill-" + entry.name;
  const agents = (entry.agents || []).map((key) => agentIdByKey.get(key));
  details.set(id, {
    frontmatter: entry.owner ? { "metadata.owner": entry.owner } : {},
    agents,
    testFailed: Boolean(entry.testFailed),
    worse: Boolean(entry.worse),
    loaded: entry.loaded,
    move: entry.move || null,
    withheld: Boolean(entry.withheld),
    file: entry.file || null,
  });
  const labels = entry.labels || {};
  return {
    id,
    name: entry.name,
    description: entry.description,
    tags: entry.tags || [],
    latestVersion: entry.latest == null ? null : entry.latest,
    labels: Object.keys(labels).map((name) => ({ name, version: labels[name] })),
    hasDraft: Boolean(entry.draft),
    fetches7d: entry.fetched || 0,
    usedBy: agents.length,
    // Each skill was created 30 days before its last update.
    createdAt: new Date(NOW - (entry.hoursAgo + 30 * 24) * HOUR_MS).toISOString(),
    updatedAt: new Date(NOW - entry.hoursAgo * HOUR_MS).toISOString(),
    updatedBy: entry.editor ? FIXTURE.people[entry.editor] : null,
  };
}

const LIBRARY = FIXTURE.skills.map(toRow);
const TAGGED = [];
for (let index = 0; index < 26; index += 1) {
  TAGGED.push(toRow({
    name: "tagged-skill-" + index,
    description: "Use when reviewing tagged skill " + index + " for your team.",
    tags: [index === 25 ? "finance" : "support"],
    latest: 1,
    labels: { production: 1 },
    fetched: index,
    hoursAgo: index + 1,
    editor: "platform",
  }));
}

// The server's frontmatter match: equals compares exactly, the other text
// operators ignore case, and the negated ones also match a missing key, though
// only on a skill that has a published version.
function frontmatterHit(row, value, op, wanted) {
  const present = value !== undefined && value !== null;
  const negated = op === "not_equals" || op === "not_contains" || op === "is_not_set";
  if (op === "is_set") return present;
  if (negated && !row.latestVersion) return false;
  if (op === "is_not_set") return !present;
  if (!present) return negated;
  const have = String(value);
  const want = wanted == null ? "" : String(wanted);
  switch (op) {
    case "not_equals":
      return have !== want;
    case "contains":
      return lowered(have).includes(lowered(want));
    case "not_contains":
      return !lowered(have).includes(lowered(want));
    case "starts_with":
      return lowered(have).startsWith(lowered(want));
    case "ends_with":
      return lowered(have).endsWith(lowered(want));
    default:
      return have === want;
  }
}

// The list filters as the API applies them, read from useSkillsList's camelCase arguments.
function passes(row, options) {
  const detail = details.get(row.id) || {};
  const term = lowered(options.search).trim();
  const searched = [row.name, row.description].concat(row.tags);
  if (term && !searched.some((field) => lowered(field).includes(term))) return false;
  // Tag and label are lists, as the view sends them: any of their values matches.
  const tags = [].concat(options.tag || []);
  const labels = [].concat(options.label || []);
  if (tags.length && !tags.some((tag) => row.tags.includes(tag))) return false;
  if (labels.length && !row.labels.some((label) => labels.includes(label.name))) return false;
  if (options.latestTestFailed && !detail.testFailed) return false;
  if (options.regressedAfterLastLabelMove && !detail.worse) return false;
  if (options.noRuntimeLoadDays && !(row.fetches7d > 0 && detail.loaded === 0)) return false;
  if (options.usedByAgentId && !(detail.agents || []).includes(options.usedByAgentId)) return false;
  if (options.frontmatterKey) {
    const value = (detail.frontmatter || {})[options.frontmatterKey];
    if (!frontmatterHit(row, value, options.frontmatterOp || "equals", options.frontmatterValue)) return false;
  }
  return true;
}

// The server's file match: the phrase, centred in a window of text, with an
// ellipsis wherever the window cuts the file.
function fileMatch(file, phrase) {
  if (!file) return null;
  const at = lowered(file.text).indexOf(lowered(phrase));
  if (at < 0) return null;
  const start = Math.max(0, at - Math.floor((SNIPPET_WIDTH - phrase.length) / 2));
  const end = Math.min(file.text.length, start + SNIPPET_WIDTH);
  const whole = start === 0 && end === file.text.length;
  const snippet = whole
    ? "Match in file"
    : (start > 0 ? ELLIPSIS : "") + file.text.slice(start, end) + (end < file.text.length ? ELLIPSIS : "");
  return { path: file.path, version: file.version, snippet };
}

function ordered(rows, sort, order) {
  const sign = order === "asc" ? 1 : -1;
  const at = sort === "created" ? "createdAt" : "updatedAt";
  const compare = sort === "name"
    ? (a, b) => a.name.localeCompare(b.name)
    : (a, b) => Date.parse(a[at]) - Date.parse(b[at]);
  return rows.slice().sort((a, b) => sign * compare(a, b));
}

function statsOf(pool) {
  return {
    total: pool.length,
    inProduction: pool.filter((row) => row.labels.some((label) => label.name === "production")).length,
    fetches7d: pool.reduce((sum, row) => sum + row.fetches7d, 0),
    myDrafts: pool.filter((row) => row.hasDraft).length,
  };
}

function listAnswer(options, mode) {
  const pool = mode === "tags" ? TAGGED : LIBRARY;
  const phrase = options.contentSearch ? String(options.contentSearch) : "";
  let rows = pool.filter((row) => passes(row, options));
  let withheld = 0;
  if (phrase) {
    const found = [];
    for (const row of rows) {
      const detail = details.get(row.id) || {};
      if (detail.withheld) {
        withheld += 1;
        continue;
      }
      const match = fileMatch(detail.file, phrase);
      if (match) found.push(Object.assign({}, row, { contentMatches: [match] }));
    }
    rows = found;
  }
  rows = ordered(rows, options.sort, options.order);
  const page = Number(options.page) || 1;
  const pageSize = Number(options.pageSize) || 25;
  const data = {
    results: rows.slice((page - 1) * pageSize, page * pageSize),
    count: rows.length,
    page,
    pageSize,
    totalPages: Math.max(1, Math.ceil(rows.length / pageSize)),
    stats: statsOf(pool),
  };
  if (phrase) data.contentSearchWithheld = withheld;
  const refetching = mode === "refreshing";
  return {
    data,
    error: null,
    isError: false,
    isPending: false,
    isSuccess: true,
    isPlaceholderData: false,
    isFetching: refetching,
    status: "success",
    fetchStatus: refetching ? "fetching" : "idle",
    refetch: noop,
  };
}

// One answer per distinct request, built the first time it is asked for.
const listAnswers = new Map();
export function useSkillsList(request) {
  const options = request || {};
  // The checks read the last list request here: the search text goes out in
  // the request only, never in the page URL.
  window.__skillsListRequest = options;
  const mode = fixtureMode();
  const cacheKey = mode + "|" + JSON.stringify(options);
  if (!listAnswers.has(cacheKey)) listAnswers.set(cacheKey, listAnswer(options, mode));
  return listAnswers.get(cacheKey);
}

// A query that has not been asked to run yet.
const NOT_ASKED = {
  data: undefined,
  error: null,
  isError: false,
  isPending: true,
  isFetching: false,
  status: "pending",
  fetchStatus: "idle",
  refetch: noop,
};

function runtimeOf(id) {
  const detail = details.get(id);
  if (!detail || detail.loaded === undefined) return null;
  return detail.move ? { loaded7d: detail.loaded, move: detail.move } : { loaded7d: detail.loaded };
}

const runtimeAnswers = new Map();
export function useLibraryRuntime(request) {
  const ids = (request && request.skillIds) || [];
  if ((request && request.enabled === false) || ids.length === 0) return NOT_ASKED;
  const cacheKey = ids.join(",");
  if (!runtimeAnswers.has(cacheKey)) {
    runtimeAnswers.set(cacheKey, {
      data: { rows: ids.map((skillId) => ({ skillId, runtime: runtimeOf(skillId) })) },
      error: null,
      isError: false,
      isPending: false,
      isFetching: false,
      status: "success",
      fetchStatus: "idle",
      refetch: noop,
    });
  }
  return runtimeAnswers.get(cacheKey);
}
export const useRuntimeFilterValues = () => NOT_ASKED;

const NO_AGENTS_YET = { data: undefined, isError: false, isPending: true, isFetching: false };
const agentAnswers = new Map();
export function useLibraryAgents(search, enabled) {
  if (!enabled) return NO_AGENTS_YET;
  const term = lowered(search).trim();
  if (!agentAnswers.has(term)) {
    agentAnswers.set(term, {
      data: FIXTURE.agents
        .filter((agent) => lowered(agent.name).includes(term))
        .map((agent) => ({ id: agent.id, name: agent.name })),
      isError: false,
      isPending: false,
      isFetching: false,
    });
  }
  return agentAnswers.get(term);
}

// The detail read behind a row's menu: every label movable, archive allowed.
const detailAnswers = new Map();
export function useSkill(id) {
  if (!id) return NOT_ASKED;
  if (!detailAnswers.has(id)) {
    const row = LIBRARY.concat(TAGGED).find((item) => item.id === id) || { id, name: id, labels: [] };
    detailAnswers.set(id, {
      data: Object.assign({}, row, {
        labels: row.labels.map((label) => Object.assign({ canMove: true }, label)),
        protectedLabelNames: ["production"],
        permissions: { canArchive: true, canManageLabelProtection: true },
        releaseRevision: 3,
      }),
      error: null,
      isError: false,
      isPending: false,
      isFetching: false,
      status: "success",
      refetch: noop,
    });
  }
  return detailAnswers.get(id);
}

function mutationHook(result) {
  const handle = {
    mutate: noop,
    mutateAsync: async () => result,
    reset: noop,
    isPending: false,
    isError: false,
    error: null,
  };
  return () => handle;
}
export const useCreateSkill = mutationHook({ id: "skill-new", permissions: { canRunTests: true } });
export const useArchiveSkill = mutationHook(undefined);
export const useImportPreview = mutationHook(FIXTURE.importPreview);
export const useImportSkills = mutationHook({ created: [{}], updated: [{}], unchanged: [{}], failed: [] });

const TEMPLATE_ANSWER = { data: FIXTURE.templates, isPending: false, isError: false, refetch: noop };
export const useSkillTemplates = () => TEMPLATE_ANSWER;
const LIMITS_ANSWER = { data: undefined, isPending: false, isError: false };
export const useSkillsLimits = () => LIMITS_ANSWER;
export const archivedSkillsReady = () => true;
export const downloadSkillsZip = async () => {};
export const getSkillErrorCode = (error) => (error ? error.code : undefined);

// A signed-in workspace admin in the fixture scope, so Import, New skill and
// the row actions all show. The identity string stays the same for the whole
// page, since the library starts over whenever it changes.
const scope = FIXTURE.scope;
const identity = JSON.stringify([scope.organizationId, scope.workspaceId, scope.userId]);
const SCOPE_ANSWER = {
  scope,
  identity,
  current: { current: identity },
  queryIdentity: { current: identity },
  enabled: true,
  headers: { "X-Organization-Id": scope.organizationId, "X-Workspace-Id": scope.workspaceId },
};
export const useSkillV11Scope = () => SCOPE_ANSWER;
const TESTING_OPTIONS = { data: { assistEnabled: false }, isPending: false, isError: false, refetch: noop };
export const useSkillTestingOptions = () => TESTING_OPTIONS;

const ORGANIZATION = {
  currentOrganizationId: scope.organizationId,
  currentOrganizationName: "Preview organization",
  currentOrganizationDisplayName: "Preview organization",
  currentOrganizationRole: "Owner",
  orgLevel: 8,
  isReady: true,
  switchOrganization: async () => {},
  clearOrganization: noop,
};
export const useOrganization = () => ORGANIZATION;
const WORKSPACE = {
  currentWorkspaceId: scope.workspaceId,
  currentWorkspaceName: "Preview workspace",
  currentWorkspaceDisplayName: "Preview workspace",
  currentWorkspaceRole: "workspace_admin",
  wsLevel: 8,
  isReady: true,
  switchWorkspace: async () => {},
};
export const useWorkspace = () => WORKSPACE;
const AUTH = {
  authenticated: true,
  loading: false,
  user: { id: scope.userId, name: "Preview user" },
  role: "Owner",
};
export const useAuthContext = () => AUTH;
`,
].join("\n");

// ---------------------------------------------------------------------------
// Module overlays. Every specifier the library imports its data, scope or auth
// hooks from is aliased, on an exact match only, to a virtual module. That module
// re-exports the real file and then overrides the hooks listed here with the
// fixture ones. A named re-export wins over `export *`, so any export the
// fixtures leave alone still links to the real code. The overlay reaches the
// real file by its full path, which the exact aliases never match.

const VIRTUAL_PREFIX = "virtual:skills-library-preview/";
const DATA_ID = `${VIRTUAL_PREFIX}data`;
const OVERLAYS = [
  {
    specifier: "src/api/skills",
    file: "src/api/skills/index.js",
    hooks: [
      "useSkillsList",
      "useLibraryAgents",
      "useSkill",
      "useArchiveSkill",
      "archivedSkillsReady",
      "downloadSkillsZip",
      "useSkillTemplates",
      "useCreateSkill",
      "getSkillErrorCode",
      "useSkillsLimits",
      "useImportPreview",
      "useImportSkills",
      // index.js re-exports testing.js, so the scope hooks are swapped here too.
      "useSkillV11Scope",
      "useSkillTestingOptions",
    ],
  },
  {
    specifier: "src/api/skills/runtime",
    file: "src/api/skills/runtime.js",
    hooks: ["useLibraryRuntime", "useRuntimeFilterValues"],
  },
  {
    specifier: "src/api/skills/testing",
    file: "src/api/skills/testing.js",
    hooks: ["useSkillV11Scope", "useSkillTestingOptions"],
  },
  {
    specifier: "src/contexts/OrganizationContext",
    file: "src/contexts/OrganizationContext.jsx",
    hooks: ["useOrganization"],
  },
  {
    specifier: "src/contexts/WorkspaceContext",
    file: "src/contexts/WorkspaceContext.jsx",
    hooks: ["useWorkspace"],
  },
  {
    specifier: "src/auth/hooks",
    file: "src/auth/hooks/index.js",
    hooks: ["useAuthContext"],
  },
];
const overlayId = (overlay) => VIRTUAL_PREFIX + overlay.specifier.replaceAll("/", "-");
const VIRTUAL_MODULES = new Map([
  [DATA_ID, DATA_MODULE],
  ...OVERLAYS.map((overlay) => [
    overlayId(overlay),
    `export * from "${overlay.file}";\nexport { ${overlay.hooks.join(", ")} } from "${DATA_ID}";\n`,
  ]),
]);
const escapeForRegExp = (text) => text.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
const OVERLAY_ALIASES = OVERLAYS.map((overlay) => ({
  find: new RegExp(`^${escapeForRegExp(overlay.specifier)}$`),
  replacement: overlayId(overlay),
}));

// The page script: the theme the app builds, a React Query client and a router
// around the library, or around one of its dialogs with ?screen=new|import.
const ENTRY_URL = "/__skills_library_preview.js";
const ENTRY = `
import React from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { CssBaseline } from "@mui/material";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import "@fontsource/inter/400.css";
import "@fontsource/inter/500.css";
import "@fontsource/inter/600.css";
import "@fontsource/inter/700.css";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { dsShape } from "src/theme/ds-tokens";
import { shadows } from "src/theme/shadows";
import { customShadows } from "src/theme/custom-shadows";
import { componentsOverrides } from "src/theme/overrides";
import { setSkillTracesOverride } from "src/sections/skills/runtime/skillTracesFlag";
import SkillsLibraryView from "src/sections/skills/library/SkillsLibraryView";
import NewSkillDialog from "src/sections/skills/library/NewSkillDialog";
import ImportSkillsDialog from "src/sections/skills/library/ImportSkillsDialog";

// Skill traces add the Loaded (7 days) column and the Filter panel's two load-based rows.
setSkillTracesOverride(true);

const query = new URLSearchParams(window.location.search);
const mode = query.get("theme") === "dark" ? "dark" : "light";
const theme = createTheme({
  palette: palette(mode),
  typography,
  shape: dsShape,
  shadows: shadows(mode),
  customShadows: customShadows(mode),
});
theme.components = componentsOverrides(theme);
const dialogs = { new: NewSkillDialog, import: ImportSkillsDialog };
const Screen = dialogs[query.get("screen")] || SkillsLibraryView;
// The shared Filter panel reads through React Query, even while it is closed.
const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
const h = React.createElement;
createRoot(document.getElementById("root")).render(
  h(QueryClientProvider, { client },
    h(BrowserRouter, null,
      h(ThemeProvider, { theme }, h(CssBaseline), h(Screen, { open: true, onClose: () => {} })))),
);
`;
const PAGE_HTML = `<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>Skills library preview</title></head><body><div id="root"></div><script type="module" src="${ENTRY_URL}"></script></body></html>`;

// Vite marks a virtual module's resolved id with a leading NUL byte; a request
// for one can come back through resolveId with or without it.
const virtualKey = (id) => (id.startsWith("\0") ? id.slice(1) : id);
const previewPlugin = {
  name: "skills-library-preview",
  enforce: "pre",
  resolveId(id) {
    if (id === ENTRY_URL) return id;
    const key = virtualKey(id);
    return VIRTUAL_MODULES.has(key) ? `\0${key}` : null;
  },
  load(id) {
    if (id === ENTRY_URL) return ENTRY;
    if (!id.startsWith("\0")) return null;
    return VIRTUAL_MODULES.get(virtualKey(id)) ?? null;
  },
  configureServer(vite) {
    // Every /dashboard/skills URL gets the preview page, whatever its query.
    vite.middlewares.use(async (request, response, next) => {
      if (!request.url.startsWith("/dashboard/skills")) return next();
      try {
        const html = await vite.transformIndexHtml(request.url, PAGE_HTML);
        response.setHeader("Content-Type", "text/html");
        response.end(html);
      } catch (error) {
        next(error);
      }
    });
  },
};

// One server per value of the file-search build flag. The script sets the flag
// itself: Vite reads VITE_* from process.env before any .env file, so nothing
// from the machine it runs on decides which build a scene sees.
async function startServer(fileSearch) {
  process.env.VITE_SKILL_CONTENT_SEARCH = fileSearch ? "on" : "off";
  const allow = [searchForWorkspaceRoot(root)];
  // node_modules can be a link into a shared folder outside the workspace.
  const sharedModules = await realpath(path.join(root, "node_modules")).catch(() => null);
  if (sharedModules) allow.push(sharedModules);
  const server = await createServer({
    configFile: false,
    root,
    cacheDir: path.join(cacheRoot, fileSearch ? "file-search-on" : "file-search-off"),
    logLevel: "warn",
    clearScreen: false,
    server: { host: "127.0.0.1", port: 0, fs: { allow } },
    esbuild: { jsx: "automatic" },
    optimizeDeps: {
      // Scanned up front, so no late dependency makes Vite reload a page mid-scene.
      entries: [
        "src/sections/skills/library/SkillsLibraryView.jsx",
        "src/sections/skills/library/NewSkillDialog.jsx",
        "src/sections/skills/library/ImportSkillsDialog.jsx",
        ...OVERLAYS.map((overlay) => overlay.file),
      ],
      include: [
        "react",
        "react-dom",
        "react-dom/client",
        "react-router-dom",
        "@tanstack/react-query",
        "@mui/material",
        "@mui/material/styles",
      ],
    },
    resolve: {
      alias: [...OVERLAY_ALIASES, { find: /^src\//, replacement: `${root}/src/` }],
    },
    plugins: [previewPlugin],
  });
  await server.listen();
  const { port } = server.httpServer.address();
  return { server, origin: `http://127.0.0.1:${port}` };
}

async function withServer(fileSearch, work) {
  const { server, origin } = await startServer(fileSearch);
  try {
    await work(origin);
  } finally {
    await server.close();
  }
}

// ---------------------------------------------------------------------------
// What the run produces. One caption per file, used by manifest.json and the
// closing summary.

const CAPTIONS = {
  "01-default.png": "The library on first open: 9 skills under one toolbar holding the search box and Filter.",
  "01-default-dark.png": "The same first-open library in the dark theme.",
  "02-search-refund.png": 'Searching "refund" leaves the 3 skills that mention it in their name, description or tags.',
  "03-filter-properties.png": "The Filter panel's property list: Tag, Label, Used by, the frontmatter keys, Latest test, Last production change and Fetched, not loaded (days).",
  "04-latest-test-failed.png": "Latest test = Failed set from the Filter panel: a single skill remains, and a chip under the toolbar names the filter.",
  "05-filter-panel-owner.png": "The Filter panel with two rows: Owner (metadata.owner) equals support-emea, and Latest test = Failed.",
  "06-chips-two-filters.png": "With the panel closed, the chips row names both filters: Owner = support-emea and Latest test = Failed.",
  "07-after-clear.png": "After Clear in the chips row: no filter is left and all 9 skills are listed again.",
  "08-used-by-row.png": "The Filter panel's Used by row opened, listing the workspace's two agents.",
  "09-empty-search.png": 'A search that matches nothing ("pricing-matrix"): the no-results message and its Clear filters button.',
  "10-loading-dimmed.png": "While the next answer loads, the rows already shown stay in place, dimmed, instead of being replaced.",
  "flag-on-11-file-text-row.png": 'File search build only: the Filter panel\'s File text row holding "store credit", with its chip under the toolbar.',
  "flag-on-12-file-matches.png": "File search build only: the 3 skills whose files hold the phrase, each with its file, version and a trimmed snippet, and a notice that 1 skill's files weren't searched.",
  "walkthrough.webm": "A short recording of scenes 01 to 07: search, Latest test = Failed from the Filter panel, adding the Owner filter, the chips row and Clear.",
};
const NOTES = [
  "Synthetic data only: 9 invented skills, 2 invented agents and invented owners. No backend, and no real names, emails or keys.",
  "Skill traces are on for this preview, which adds the Loaded (7 days) column and the Filter panel's Last production change and Fetched, not loaded (days) rows. Deployments keep skill traces off unless they turn them on.",
  "Files 01 to 10 and walkthrough.webm come from a build with file search off, as the first release ships. Files starting flag-on- come from a build with VITE_SKILL_CONTENT_SEARCH=on.",
  "checks/ holds the smoke-check screenshots: light and dark themes, 1280 and 390 px wide, every page state, both dialogs and the Filter panel's Tag row.",
];

// ---------------------------------------------------------------------------
// Bookkeeping. A failed step is recorded and the run carries on, so one broken
// selector never costs the rest of the preview set.

const failures = [];
const saved = [];
const browserErrors = [];
const oneLine = (error) => String(error?.message ?? error).replace(/\s+/g, " ").slice(0, 400);
const fileSlug = (label) => label.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-+|-+$/g, "");

function check(ok, message) {
  if (ok) return;
  failures.push(message);
  process.stderr.write(`FAIL ${message}\n`);
}

async function scene(label, work, page) {
  try {
    await work();
    return true;
  } catch (error) {
    check(false, `${label}: ${oneLine(error)}`);
    // The page as it stood when the step failed, filed with the smoke checks.
    if (page) {
      await page
        .screenshot({ path: path.join(CHECKS_DIR, `failed-${fileSlug(label)}.png`), animations: "disabled" })
        .catch(() => {});
    }
    return false;
  }
}

function instrument(page, label, { record = true } = {}) {
  page.setDefaultTimeout(30000);
  page.setDefaultNavigationTimeout(60000);
  page.on("pageerror", (error) => {
    process.stderr.write(`Browser error (${label}): ${error.message}\n`);
    if (record) browserErrors.push(`${label}: ${error.message}`);
  });
}

// The fixtures are the only source of data. Every XHR and fetch is refused,
// same origin or not, except the Iconify API the icons are drawn from; any
// other request must be for the Vite server.
const ICONIFY_HOST = /(?:^|\.)(?:iconify\.design|simplesvg\.com|unisvg\.com)$/;
function routeRequest(route, origin) {
  const request = route.request();
  let target = null;
  try {
    target = new URL(request.url());
  } catch {
    target = null;
  }
  if (target && ICONIFY_HOST.test(target.hostname)) return route.continue();
  if (["xhr", "fetch"].includes(request.resourceType())) return route.abort();
  return target?.origin === origin ? route.continue() : route.abort();
}

let browser;
async function newContext(origin, options = {}) {
  const context = await browser.newContext({ viewport: VIEWPORT, deviceScaleFactor: 1, ...options });
  await context.route("**/*", (route) => routeRequest(route, origin));
  return context;
}

// ---------------------------------------------------------------------------
// Page helpers, shared by the screenshots, the recording and the smoke checks.

const libraryUrl = (origin, query = {}) =>
  `${origin}/dashboard/skills?${new URLSearchParams({ theme: "light", ...query })}`;
const searchBox = (page) => page.getByRole("textbox", { name: "Search skills", exact: true });
// "Filter" alone while nothing is set; the active count joins the name after that.
const filterTrigger = (page) => page.getByRole("button", { name: /^Filter/ });
// The Filter panel is the popover with "Clear all"; a row's value list opens in a popper of its own.
const filterPanel = (page) =>
  page.locator(".MuiPopover-paper").filter({ has: page.locator('[data-filter-panel-action="clear"]') });
const rowLink = (page, name) => page.getByRole("link", { name, exact: true }).first();
const chips = (page) => page.locator("[data-filter-chip-column]");
const chip = (page, column) => page.locator(`[data-filter-chip-column="${column}"]`).first();
const chipsClear = (page) => page.locator('[data-filter-chips-action="clear"]').first();
// A choice row's value box, which opens its value list.
const valueTrigger = (page, field) => page.locator(`[data-filter-value-trigger="${field}"]`).first();
// Resolves once the page URL's `key` param reads `value`; null waits for it to be gone.
const urlParam = (page, key, value) =>
  page.waitForFunction(({ name, wanted }) => new URLSearchParams(window.location.search).get(name) === wanted, { name: key, wanted: value });
// Resolves once the library's last list request reads `value` for `key`. The
// fixture records it as useSkillsList received it, so the keys are camelCase.
const listRequest = (page, key, value) =>
  page.waitForFunction(({ name, wanted }) => (window.__skillsListRequest || {})[name] === wanted, { name: key, wanted: value });
// Typed text never goes in the page URL, neither as `search` nor anywhere else in it.
async function assertTextNotInUrl(page, text) {
  const search = await page.evaluate(() => window.location.search);
  assert.equal(new URLSearchParams(search).has("search"), false, "the page URL holds search");
  assert.equal(decodeURIComponent(search.replaceAll("+", " ")).includes(text), false, "the page URL holds the typed text");
}
// Resolves once every `key` param in the page URL, in order, reads `values`.
const urlParams = (page, key, values) =>
  page.waitForFunction(({ name, wanted }) => new URLSearchParams(window.location.search).getAll(name).join("\n") === wanted, { name: key, wanted: values.join("\n") });

async function settle(page) {
  await page.waitForLoadState("networkidle", { timeout: 8000 }).catch(() => {});
  // Icons load from the Iconify API at run time; offline they stay blank rather than fail the run.
  await page.locator("svg.component-iconify").first().waitFor({ timeout: 5000 }).catch(() => {});
  await page.evaluate(() => document.fonts.ready.then(() => true)).catch(() => {});
  await page.waitForTimeout(300);
}

async function shoot(page, file) {
  await settle(page);
  await page.screenshot({ path: path.join(OUTPUT_DIR, file), animations: "disabled" });
  saved.push(file);
  process.stdout.write(`saved ${file}\n`);
}

const fitsWidth = (page) => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth);
// Fixture skills that have no name link on the page.
async function missingRows(page) {
  const missing = [];
  for (const { name } of SKILLS) {
    if ((await rowLink(page, name).count()) === 0) missing.push(name);
  }
  return missing;
}

async function openLibrary(page, origin, query = {}) {
  await page.goto(libraryUrl(origin, query));
  await searchBox(page).waitFor();
}

// The library with nothing set, once its two most recently updated rows are drawn.
async function openDefault(page, origin, query = {}) {
  await openLibrary(page, origin, query);
  await rowLink(page, "handoff-checklist").waitFor();
  await rowLink(page, "refund-policy").waitFor();
}

// The box sends `search` with the list request after a 500 ms pause in
// typing, and never writes it to the page URL.
async function searchFor(page, text, delay) {
  await searchBox(page).click();
  await page.keyboard.type(text, { delay });
  await listRequest(page, "search", text);
  await assertTextNotInUrl(page, text);
}

// Deletes the box's text one key at a time, as a person would on camera.
async function clearSearch(page, delay) {
  const typed = await searchBox(page).inputValue();
  if (!typed) return;
  await searchBox(page).click();
  await page.keyboard.press("End");
  for (let left = typed.length; left > 0; left -= 1) {
    await page.keyboard.press("Backspace");
    if (delay) await page.waitForTimeout(delay);
  }
  await listRequest(page, "search", "");
  await rowLink(page, "gift-wrapping").waitFor();
}

// Opens the Filter panel and adds a row for the property `id`.
async function addPanelRow(page, id) {
  await filterTrigger(page).click();
  const panel = filterPanel(page);
  await panel.waitFor();
  await panel.getByRole("button", { name: "Property", exact: true }).click();
  await page.locator(`[data-filter-property-option="${id}"]`).click();
  return panel;
}

// Picks `value` in a choice row's value list, typing it first when `typed` is
// set so that "+ Specify" offers it, then closes the list. A pick applies at once.
async function pickPanelValue(page, field, value, { typed = false } = {}) {
  await valueTrigger(page, field).click();
  if (typed) await page.getByPlaceholder("Search values...").fill(value);
  await page.locator(`[data-filter-value-option="${value}"]`).first().click();
  await page.keyboard.press("Escape");
}

// With Latest test = Failed set: open the panel, add a row, choose Owner and
// type its value. A text row starts on equals and applies after a short pause.
async function addOwnerFilter(page, delay) {
  await filterTrigger(page).click();
  const panel = filterPanel(page);
  await panel.waitFor();
  // The panel builds its rows from the URL as it opens; the existing row comes first.
  await panel.getByText("Latest test", { exact: true }).first().waitFor();
  await panel.getByRole("button", { name: "Add filter", exact: true }).click();
  // Only the new row's property button still reads "Property".
  await panel.getByRole("button", { name: "Property", exact: true }).click();
  await page.locator('[data-filter-property-option="fm:metadata.owner"]').click();
  await panel.getByPlaceholder("Enter text...").last().click();
  await page.keyboard.type("support-emea", { delay });
  await urlParam(page, "frontmatter_value", "support-emea");
  await urlParam(page, "frontmatter_op", "equals");
}

async function closePanel(page) {
  await page.keyboard.press("Escape");
  await filterPanel(page).waitFor({ state: "hidden" });
  await chips(page).nth(1).waitFor();
}

async function clearChips(page) {
  await chipsClear(page).click();
  await chips(page).first().waitFor({ state: "detached" });
  await rowLink(page, "gift-wrapping").waitFor();
}

// ---------------------------------------------------------------------------
// Scenes.

const FAILED_TEST = { latest_test_failed: "true" };
const OWNER = { frontmatter_key: "metadata.owner", frontmatter_op: "equals", frontmatter_value: "support-emea" };

// With a cold cache the first load pre-bundles dependencies, which can take
// minutes. A throwaway page absorbs that before any scene is timed.
async function warmUp(origin, label) {
  const context = await newContext(origin);
  const page = await context.newPage();
  instrument(page, label, { record: false });
  try {
    await scene(label, async () => {
      await page.goto(libraryUrl(origin), { timeout: 180000 });
      await rowLink(page, "refund-policy").waitFor({ timeout: 180000 });
      await settle(page);
    }, page);
  } finally {
    await context.close();
  }
}

async function previewScenes(origin) {
  const context = await newContext(origin);
  const page = await context.newPage();
  instrument(page, "preview");
  try {
    await scene("01 default", async () => {
      await openDefault(page, origin);
      await shoot(page, "01-default.png");
      const missing = await missingRows(page);
      check(missing.length === 0, `01: no row for ${missing.join(", ")}`);
    }, page);

    await scene("01 default, dark", async () => {
      await openDefault(page, origin, { theme: "dark" });
      await shoot(page, "01-default-dark.png");
    }, page);

    await scene("02 name search", async () => {
      await openDefault(page, origin);
      await searchFor(page, "refund", 40);
      await rowLink(page, "gift-wrapping").waitFor({ state: "detached" });
      await rowLink(page, "billing-desk").waitFor();
      await shoot(page, "02-search-refund.png");
      // returns-desk matches on its tag alone.
      check((await rowLink(page, "returns-desk").count()) === 1, "02: returns-desk, tagged refunds, is not listed");
    }, page);

    await scene("03 Filter properties", async () => {
      await openDefault(page, origin);
      await filterTrigger(page).click();
      await filterPanel(page).getByRole("button", { name: "Property", exact: true }).click();
      const notLoaded = page.locator('[data-filter-property-option="not_loaded_days"]');
      await notLoaded.waitFor();
      await shoot(page, "03-filter-properties.png");
      check((await notLoaded.count()) === 1, "03: the panel has no Fetched, not loaded row (are skill traces on?)");
      check((await page.locator('[data-filter-property-option="content_search"]').count()) === 0, "03: the file-search-off build offers File text");
    }, page);

    await scene("04 Latest test = Failed", async () => {
      await openDefault(page, origin);
      await addPanelRow(page, "latest_test");
      await pickPanelValue(page, "latest_test", "failed");
      await urlParam(page, "latest_test_failed", "true");
      await page.keyboard.press("Escape");
      await filterPanel(page).waitFor({ state: "hidden" });
      await rowLink(page, "escalation-guide").waitFor();
      await shoot(page, "04-latest-test-failed.png");
      check((await rowLink(page, "refund-policy").count()) === 0, "04: a skill whose latest test passed is still listed");
      check(/Latest test\s*=\s*Failed/.test(await chip(page, "latest_test").innerText()), "04: no Latest test = Failed chip");
    }, page);

    await scene("05 Filter panel, Owner", async () => {
      await openLibrary(page, origin, { ...FAILED_TEST, ...OWNER });
      await rowLink(page, "escalation-guide").waitFor();
      await filterTrigger(page).click();
      const panel = filterPanel(page);
      await panel.waitFor();
      await panel.getByText("Owner (metadata.owner)").first().waitFor();
      await shoot(page, "05-filter-panel-owner.png");
      // The frontmatter row comes before the Latest test row.
      const ownerValue = await panel.getByPlaceholder("Enter text...").first().inputValue();
      check(ownerValue === "support-emea", `05: the Owner row holds "${ownerValue}", not support-emea`);
    }, page);

    await scene("06 chips row", async () => {
      await openLibrary(page, origin, { ...FAILED_TEST, ...OWNER });
      await chips(page).nth(1).waitFor();
      await rowLink(page, "escalation-guide").waitFor();
      await shoot(page, "06-chips-two-filters.png");
      check((await chips(page).count()) === 2, "06: the chips row does not hold exactly two chips");
      check(/Owner\s*=\s*support-emea/.test(await chip(page, "fm:metadata.owner").innerText()), "06: no Owner = support-emea chip");
    }, page);

    await scene("07 after Clear", async () => {
      await openLibrary(page, origin, { ...FAILED_TEST, ...OWNER });
      await chips(page).nth(1).waitFor();
      await clearChips(page);
      await urlParam(page, "latest_test_failed", null);
      await urlParam(page, "frontmatter_key", null);
      await shoot(page, "07-after-clear.png");
      const missing = await missingRows(page);
      check(missing.length === 0, `07: no row for ${missing.join(", ")} after Clear`);
    }, page);

    await scene("08 Used by row", async () => {
      await openDefault(page, origin);
      await addPanelRow(page, "used_by_agent_id");
      await valueTrigger(page, "used_by_agent_id").click();
      for (const agent of AGENTS) await page.locator(`[data-filter-value-option="${agent.id}"]`).waitFor();
      await shoot(page, "08-used-by-row.png");
    }, page);

    await scene("09 empty search", async () => {
      // An old link's ?search= fills the box once and then leaves the URL.
      await openLibrary(page, origin, { search: "pricing-matrix" });
      await page.getByText('No skills match "pricing-matrix"').first().waitFor();
      await urlParam(page, "search", null);
      check((await searchBox(page).inputValue()) === "pricing-matrix", "09: the link's search did not fill the box");
      await assertTextNotInUrl(page, "pricing-matrix");
      await shoot(page, "09-empty-search.png");
      const clearFilters = page.getByRole("button", { name: "Clear filters", exact: true });
      check((await clearFilters.count()) === 1, "09: the no-results message has no Clear filters button");
    }, page);

    await scene("10 loading, rows dimmed", async () => {
      await openLibrary(page, origin, { fixture: "refreshing" });
      await rowLink(page, "refund-policy").waitFor();
      // The table's overlay over rows it already shows.
      await page.getByRole("progressbar", { name: "Loading", exact: true }).first().waitFor();
      await shoot(page, "10-loading-dimmed.png");
    }, page);
  } finally {
    await context.close();
  }
}

async function fileSearchScenes(origin) {
  const context = await newContext(origin);
  const page = await context.newPage();
  instrument(page, "file search");
  const phrase = "store credit";
  try {
    // One scene for both shots: the phrase lives only in the page's memory,
    // never in the URL, so a reload would lose it.
    await scene("11 and 12 file search", async () => {
      await openDefault(page, origin);
      const panel = await addPanelRow(page, "content_search");
      await panel.getByPlaceholder("Enter text...").last().click();
      await page.keyboard.type(phrase, { delay: 40 });
      // The row applies after a short pause; its chip appears under the toolbar.
      await chip(page, "content_search").waitFor();
      check(!/store|content_search/.test(new URL(page.url()).search), "11: the file phrase reached the URL");
      await shoot(page, "flag-on-11-file-text-row.png");

      await page.keyboard.press("Escape");
      await filterPanel(page).waitFor({ state: "hidden" });
      await page.getByText(/^SKILL\.md \(v4\)/).first().waitFor();
      await page.getByText("Files in 1 skill weren't searched.").first().waitFor();
      await shoot(page, "flag-on-12-file-matches.png");
      // gift-wrapping matched in v3 while production serves v2.
      const unreleased = page.getByText(/latest, not in production yet/);
      check((await unreleased.count()) === 1, "12: no match is marked as from a version not in production yet");
    }, page);
  } finally {
    await context.close();
  }
}

// Scenes 01 to 07 at a viewer's pace, for the recording. Each beat is one
// action and how long the video then lingers on its result, in milliseconds.
async function walk(page, origin) {
  const beats = [
    [
      async () => {
        await openDefault(page, origin);
        await settle(page);
      },
      1800,
    ],
    [
      async () => {
        await searchFor(page, "refund", 120);
        await rowLink(page, "gift-wrapping").waitFor({ state: "detached" });
      },
      1400,
    ],
    [() => clearSearch(page, 70), 600],
    [
      async () => {
        await addPanelRow(page, "latest_test");
        await pickPanelValue(page, "latest_test", "failed");
        await urlParam(page, "latest_test_failed", "true");
        await page.keyboard.press("Escape");
        await filterPanel(page).waitFor({ state: "hidden" });
        await rowLink(page, "refund-policy").waitFor({ state: "detached" });
      },
      1400,
    ],
    [() => addOwnerFilter(page, 110), 1400],
    [() => closePanel(page), 1400],
    [() => clearChips(page), 2200],
  ];
  for (const [action, linger] of beats) {
    await action();
    await page.waitForTimeout(linger);
  }
}

// Runs last on the file-search-off server, guarded on its own: saving a video
// needs Playwright's ffmpeg, which a bare install may lack.
async function recordWalkthrough(origin) {
  let context;
  let video;
  try {
    context = await newContext(origin, { recordVideo: { dir: videoDir, size: VIEWPORT } });
    const page = await context.newPage();
    instrument(page, "walkthrough");
    video = page.video();
    await walk(page, origin);
  } catch (error) {
    check(false, `walkthrough: ${oneLine(error)}`);
  } finally {
    // The video is only complete once its context has closed.
    await context?.close().catch(() => {});
  }
  if (!video) return;
  try {
    await video.saveAs(path.join(OUTPUT_DIR, "walkthrough.webm"));
    saved.push("walkthrough.webm");
    process.stdout.write("saved walkthrough.webm\n");
  } catch (error) {
    check(false, `walkthrough save: ${oneLine(error)}`);
  }
}

// ---------------------------------------------------------------------------
// Smoke checks: each page state and both dialogs in light and dark, at desktop
// and phone width, then the Filter panel's Tag row on 26 tagged skills.

const SMOKE_STATES = ["rows", "empty", "loading", "error", "new", "import"];

function stateQuery(theme, state) {
  if (state === "new" || state === "import") return { theme, screen: state };
  if (state === "rows") return { theme };
  return { theme, state };
}

const STATE_CHECKS = {
  // One toolbar: the search box and the shared Filter button.
  async rows(page, width) {
    await rowLink(page, "refund-policy").waitFor();
    assert.equal(await searchBox(page).inputValue(), "");
    assert.equal(await searchBox(page).getAttribute("placeholder"), "Search skills");
    for (const name of ["Show", "Used by agent"])
      assert.equal(await page.getByRole("combobox", { name, exact: true }).count(), 0, `a ${name} control is in the toolbar`);
    assert.equal(await page.getByRole("button", { name: "Filter", exact: true }).isVisible(), true);
    assert.equal(await chips(page).count(), 0);
    if (width === 1280) {
      // The row menu's icon comes from the Iconify API; offline it stays blank.
      const menuIcon = page.getByRole("button", { name: "Actions for refund-policy" }).locator("svg");
      await menuIcon.waitFor({ timeout: 8000 }).catch(() => {});
    }
  },
  async empty(page) {
    await page.getByRole("button", { name: "Create your first skill" }).waitFor();
  },
  // Desktop shows DataTable's skeleton rows under the real headers; the phone card list has its own skeleton.
  async loading(page, width) {
    const label = width === 1280 ? "Loading" : "Loading skills";
    await page.getByLabel(label, { exact: true }).first().waitFor();
  },
  async error(page) {
    await page.getByRole("button", { name: "Retry" }).waitFor();
  },
  async new(page) {
    await page.getByRole("textbox", { name: "Name", exact: true }).fill("Invalid_Name");
    assert.equal(await page.getByRole("button", { name: "Create skill" }).isEnabled(), false);
  },
  async import(page) {
    const chooseFolder = page.getByRole("button", { name: "Choose folder", exact: true }).first();
    for (const key of ["Enter", "Space"]) {
      await chooseFolder.focus();
      const [chooser] = await Promise.all([
        page.waitForEvent("filechooser", { timeout: 3000 }),
        chooseFolder.press(key),
      ]);
      assert.equal(await chooser.element().getAttribute("webkitdirectory"), "", `${key} opens the folder picker`);
    }
    const looseFiles = page.locator('input[type="file"]:not([webkitdirectory])').first();
    await looseFiles.setInputFiles({ name: "SKILL.md", mimeType: "text/markdown", buffer: Buffer.from("Synthetic skill") });
    await page.getByRole("button", { name: "Preview import" }).click();
    const invalid = page.getByRole("checkbox", { name: "Select skill-invalid" });
    await invalid.waitFor();
    assert.equal((await page.getByRole("combobox", { name: /^Also label as/ }).innerText()).trim(), "None");
    assert.equal(await invalid.isEnabled(), false);
    const importButton = page.getByRole("button", { name: "Import", exact: true });
    assert.equal(await importButton.isEnabled(), false);
    await page.getByRole("checkbox", { name: "I reviewed the warnings for the selected skills." }).check();
    assert.equal(await importButton.isEnabled(), true);
  },
};

// The Tag row of the shared Filter panel applies on its own, with no Apply
// button. tagged-skill-25 is the only "finance" skill and sits on page 2.
async function tagFilterCheck(page, origin, theme) {
  const tagChip = chip(page, "tag");
  await page.goto(libraryUrl(origin, { fixture: "tags", theme }));
  await rowLink(page, "tagged-skill-0").waitFor();
  assert.equal(await rowLink(page, "tagged-skill-25").count(), 0);

  await filterTrigger(page).click();
  await page.getByRole("button", { name: "Property", exact: true }).click();
  await page.locator('[data-filter-property-option="tag"]').click();
  // finance is on no skill on this page, so the value list offers it through "+ Specify".
  await pickPanelValue(page, "tag", "finance", { typed: true });
  await urlParam(page, "tag", "finance");
  // The value list is closed; Escape now closes the panel and keeps its row.
  await page.keyboard.press("Escape");
  await rowLink(page, "tagged-skill-25").waitFor();
  assert.match(await tagChip.innerText(), /Tag\s*=\s*finance/);

  // Clicking the chip reopens the panel on its row. A second tag joins the
  // first: skills with either one are listed.
  await tagChip.click();
  await pickPanelValue(page, "tag", "support", { typed: true });
  await urlParams(page, "tag", ["finance", "support"]);
  await page.keyboard.press("Escape");
  await rowLink(page, "tagged-skill-0").waitFor();
  await rowLink(page, "tagged-skill-25").waitFor();
  assert.match(await tagChip.innerText(), /Tag\s*is one of\s*finance, support/);

  // Unpick both, then pick a tag no skill has.
  await tagChip.click();
  await pickPanelValue(page, "tag", "finance");
  await pickPanelValue(page, "tag", "support");
  await pickPanelValue(page, "tag", "missing-tag", { typed: true });
  await urlParams(page, "tag", ["missing-tag"]);
  await page.keyboard.press("Escape");
  await page.getByText("No skills match your filters").first().waitFor();

  // Clear in the chips row removes every filter.
  await chipsClear(page).click();
  await urlParam(page, "tag", null);
  assert.equal(await chips(page).count(), 0);
  await rowLink(page, "tagged-skill-0").waitFor();
}

async function smokeChecks(origin) {
  const context = await newContext(origin);
  const page = await context.newPage();
  instrument(page, "checks");
  page.setDefaultTimeout(15000);
  try {
    for (const theme of ["light", "dark"]) {
      for (const width of [1280, 390]) {
        await page.setViewportSize({ width, height: 900 });
        for (const state of SMOKE_STATES) {
          await scene(`check ${theme} ${width} ${state}`, async () => {
            await page.goto(libraryUrl(origin, stateQuery(theme, state)));
            await STATE_CHECKS[state](page, width);
            assert.equal(await fitsWidth(page), true, "the page is wider than the viewport");
            await page.screenshot({ path: path.join(CHECKS_DIR, `${theme}-${width}-${state}.png`), fullPage: true, animations: "disabled" });
          }, page);
        }
        await scene(`check ${theme} ${width} tag filter`, async () => {
          await tagFilterCheck(page, origin, theme);
          assert.equal(await fitsWidth(page), true, "the page is wider than the viewport");
          await page.screenshot({ path: path.join(CHECKS_DIR, `${theme}-${width}-tag-filter.png`), fullPage: true, animations: "disabled" });
        }, page);
      }
    }
  } finally {
    await context.close();
  }
}

// ---------------------------------------------------------------------------
// Manifest.

function checkCaption(file) {
  if (file.startsWith("failed-")) return "The page at the moment a step failed; see failures.";
  const [theme, width, ...state] = file.replace(/\.png$/, "").split("-");
  return `Smoke check, ${state.join(" ")}: ${theme} theme, ${width} px wide.`;
}

async function writeManifest() {
  const files = Object.entries(CAPTIONS)
    .filter(([file]) => saved.includes(file))
    .map(([file, caption]) => ({ file, caption }));
  const checkShots = (await readdir(CHECKS_DIR).catch(() => [])).filter((file) => file.endsWith(".png")).sort();
  const manifest = {
    title: "Skills library, search-first toolbar: preview set",
    generatedAt: new Date().toISOString(),
    viewport: VIEWPORT,
    notes: NOTES,
    files,
    missing: Object.keys(CAPTIONS).filter((file) => !saved.includes(file)),
    checks: checkShots.map((file) => ({ file: `checks/${file}`, caption: checkCaption(file) })),
    complete: failures.length === 0,
    failures,
  };
  await writeFile(path.join(OUTPUT_DIR, "manifest.json"), `${JSON.stringify(manifest, null, 2)}\n`);
}

// ---------------------------------------------------------------------------
// Run: the preview with file search off, the file-search scenes with it on,
// then the smoke checks with it off again on a warm cache.

try {
  browser = await chromium.launch({
    headless: true,
    executablePath: process.env.SKILLS_CHROME_PATH || undefined,
    args: ["--disable-dev-shm-usage"],
  });
  await withServer(false, async (origin) => {
    await warmUp(origin, "warm-up, file search off");
    await previewScenes(origin);
    await recordWalkthrough(origin);
  });
  await withServer(true, async (origin) => {
    await warmUp(origin, "warm-up, file search on");
    await fileSearchScenes(origin);
  });
  await withServer(false, async (origin) => {
    await warmUp(origin, "warm-up, smoke checks");
    await smokeChecks(origin);
  });
} catch (error) {
  check(false, `run: ${oneLine(error)}`);
} finally {
  await browser?.close().catch(() => {});
  if (browserErrors.length) failures.push(`Browser runtime errors: ${browserErrors.join(" | ").slice(0, 2000)}`);
  await writeManifest().catch((error) => process.stderr.write(`Could not write manifest.json: ${oneLine(error)}\n`));
  await rm(cacheRoot, { recursive: true, force: true });
  await rm(videoDir, { recursive: true, force: true });
}

const listing = Object.entries(CAPTIONS)
  .filter(([file]) => saved.includes(file))
  .map(([file, caption]) => `  ${file}: ${caption}`)
  .join("\n");
if (failures.length) {
  const problems = failures.map((item) => `  - ${item}`).join("\n");
  process.stdout.write(`FAIL: ${failures.length} problem(s). manifest.json lists the preview files that were saved.\n${problems}\n`);
  process.exitCode = 1;
} else {
  process.stdout.write(`PASS: ${saved.length} preview files and the smoke checks. Output: ${OUTPUT_DIR}\n`);
}
process.stdout.write(`${listing}\n`);
// Vite or the browser can leave a handle open; a cloud run must never hang on it.
setTimeout(() => process.exit(), 2000).unref();
