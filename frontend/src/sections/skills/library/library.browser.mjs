/* eslint-env node */
// Cloud-only component smoke check and preview set for the Search-first Skills
// library. It serves the real SkillsLibraryView with Vite, swaps the modules the
// view reads data from for synthetic fixtures, drives it with Playwright and
// writes numbered 1440x900 screenshots, a short walkthrough video and
// manifest.json to src/sections/skills/library/.screenshots. The older smoke
// checks (states, dialogs, the Tag row) run last and write to .screenshots/checks.
// Real design system, no authenticated app, no backend, no real data.
//
// Run from frontend/, with Playwright installed outside the repository:
//   PLAYWRIGHT_MODULE=/abs/path/to/node_modules/playwright/index.mjs node src/sections/skills/library/library.browser.mjs
// Optional: SKILLS_CHROME_PATH=/abs/path/to/chrome to use another Chromium build.
import assert from "node:assert/strict";
import { access, mkdir, mkdtemp, readdir, realpath, rm, writeFile } from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { pathToFileURL } from "node:url";
import { createServer, searchForWorkspaceRoot } from "vite";

assert(process.env.PLAYWRIGHT_MODULE, "Set PLAYWRIGHT_MODULE to the absolute path of Playwright's entry file, installed outside the repository.");
const playwright = await import(pathToFileURL(process.env.PLAYWRIGHT_MODULE).href);
const chromium = playwright.chromium ?? playwright.default?.chromium;
assert(chromium, "PLAYWRIGHT_MODULE does not export chromium.");

const root = process.cwd();
const libraryDir = path.join(root, "src/sections/skills/library");
await access(path.join(libraryDir, "SkillsLibraryView.jsx")).catch(() => {
  throw new Error("Run this from frontend/ (the folder that holds package.json and src/).");
});
const output = path.join(libraryDir, ".screenshots");
const checksDir = path.join(output, "checks");
// Start from an empty folder, so the manifest lists only this run's files.
await rm(output, { recursive: true, force: true });
await mkdir(checksDir, { recursive: true });
// node_modules is shared across VM lanes; keep Vite's mutable cache private.
const cacheRoot = await mkdtemp(path.join(libraryDir, ".browser-cache-"));
const videoTmp = await mkdtemp(path.join(os.tmpdir(), "skills-library-video-"));
const VIEWPORT = { width: 1440, height: 900 };

// ---------------------------------------------------------------------------
// Synthetic fixtures. Made-up skills, agents and owners: no real names, emails
// or keys. Ids are UUID-shaped because the agent filter only accepts UUIDs.

const ORGANIZATION_ID = "00000000-0000-4000-8000-00000000000a";
const WORKSPACE_ID = "00000000-0000-4000-8000-00000000000b";
const USER_ID = "00000000-0000-4000-8000-00000000000c";
const SUPPORT_AGENT = "00000000-0000-4000-8000-0000000000a1";
const BILLING_AGENT = "00000000-0000-4000-8000-0000000000a2";
const AGENT_NAMES = ["Support triage agent", "Billing helper agent"];
const production = (version) => ({ name: "production", version });

const FIXTURE = {
  ellipsis: "…",
  organizationId: ORGANIZATION_ID,
  workspaceId: WORKSPACE_ID,
  userId: USER_ID,
  agents: [
    { id: SUPPORT_AGENT, name: AGENT_NAMES[0] },
    { id: BILLING_AGENT, name: AGENT_NAMES[1] },
  ],
  people: {
    support: { id: "person-support-lead", name: "Support Lead" },
    billing: { id: "person-billing-ops", name: "Billing Ops" },
    platform: { id: "person-platform-team", name: "Platform Team" },
  },
  skills: [
    {
      id: "skill-refund-policy", name: "refund-policy",
      description: "Use when a customer asks for money back. Covers the 30-day window, partial refunds and store credit.",
      tags: ["support", "refunds"], owner: "support-emea",
      latestVersion: 4, labels: [production(4)], hasDraft: true,
      fetches7d: 1284, loaded7d: 1102, agents: [SUPPORT_AGENT, BILLING_AGENT],
      updatedHoursAgo: 3, updatedBy: "support",
      files: [{ path: "SKILL.md", version: 4, text: "Refunds are allowed within 30 days of delivery. After 30 days, offer store credit instead of a refund and say how long it stays valid. Partial refunds need the order number and the item list." }],
    },
    {
      id: "skill-escalation-guide", name: "escalation-guide",
      description: "Use when a conversation needs a person. Lists who to page and what to put in the handoff.",
      tags: ["support", "escalation"], owner: "support-emea",
      latestVersion: 4, labels: [production(3)], latestTestFailed: true,
      fetches7d: 642, loaded7d: 590, move: { verdict: "watching", toVersion: 3 }, agents: [SUPPORT_AGENT],
      updatedHoursAgo: 26, updatedBy: "support",
      files: [{ path: "SKILL.md", version: 4, text: "Page the on-call lead when a customer mentions a safety issue, a legal threat or a payment made twice. Write one line on what was tried and paste the ticket link." }],
    },
    {
      id: "skill-reply-tone", name: "reply-tone",
      description: "Use when drafting any customer reply. Sets tone, length and sign-off.",
      tags: ["support", "writing"], owner: "support-na",
      latestVersion: 7, labels: [production(7)], regressed: true,
      fetches7d: 2210, loaded7d: 2034, move: { verdict: "worse", toVersion: 7 }, agents: [SUPPORT_AGENT, BILLING_AGENT],
      updatedHoursAgo: 50, updatedBy: "support",
      files: [{ path: "SKILL.md", version: 7, text: "Keep replies under 120 words. Open with the answer, not an apology. Sign off with the first name of the agent persona and never promise a delivery date." }],
    },
    {
      id: "skill-returns-desk", name: "returns-desk",
      description: "Use when a customer wants to return an item, swap a size or get store credit.",
      tags: ["support", "returns", "refunds"], owner: "support-emea",
      latestVersion: 2, labels: [production(2)], hasDraft: true,
      fetches7d: 418, loaded7d: 377, agents: [SUPPORT_AGENT],
      updatedHoursAgo: 5, updatedBy: "support",
      files: [{ path: "references/exchanges.md", version: 2, text: "Exchanges for a different size ship free. If the new size is out of stock, issue store credit for the full price and send the code within one business day." }],
    },
    {
      id: "skill-gift-wrapping", name: "gift-wrapping",
      description: "Use when an order asks for gift wrap, a gift note or a gift receipt.",
      tags: ["orders"], owner: "fulfilment",
      latestVersion: 3, labels: [production(2)],
      fetches7d: 96, loaded7d: 81, agents: [SUPPORT_AGENT],
      updatedHoursAgo: 120, updatedBy: null,
      files: [{ path: "references/gift-receipts.md", version: 3, text: "A gift receipt hides the price. Returns made with a gift receipt are refunded as store credit to the person returning the item, never to the original card." }],
    },
    {
      id: "skill-shipping-desk", name: "shipping-desk",
      description: "Use when a customer asks where an order is, or about delivery times and carriers.",
      tags: ["orders", "shipping"], owner: "fulfilment",
      latestVersion: 5, labels: [production(5)],
      fetches7d: 57, loaded7d: 0, agents: [SUPPORT_AGENT],
      updatedHoursAgo: 72, updatedBy: "platform",
      files: [{ path: "SKILL.md", version: 5, text: "Look up the tracking number first. Standard delivery takes three to five business days; express takes one to two. Never guess a carrier." }],
    },
    {
      id: "skill-billing-desk", name: "billing-desk",
      description: "Use when a customer asks about an invoice, a duplicate charge or refund timing.",
      tags: ["billing"], owner: "billing-ops",
      latestVersion: 3, labels: [production(3)],
      fetches7d: 733, loaded7d: 701, agents: [BILLING_AGENT],
      updatedHoursAgo: 9, updatedBy: "billing",
      files: [{ path: "SKILL.md", version: 3, text: "Duplicate charges are reversed by the payment provider within 5 to 10 business days. Do not promise a faster timeline and do not ask for card details." }],
    },
    {
      // File search leaves this skill out (as it would a release that holds
      // credential-like text), so the flag-on scene shows the "not searched" note.
      id: "skill-vault-settings", name: "vault-settings",
      description: "Use when explaining where account and security settings live. Never asks for or shares credentials.",
      tags: ["platform", "security"], owner: "platform",
      latestVersion: 2, labels: [{ name: "staging", version: 2 }],
      fetches7d: 12, loaded7d: null, agents: [], withheld: true,
      updatedHoursAgo: 300, updatedBy: "platform",
    },
    {
      id: "skill-handoff-checklist", name: "handoff-checklist",
      description: "Use when passing a ticket to another team: a short checklist of what to include.",
      tags: ["support"], owner: "support-emea",
      latestVersion: null, labels: [], hasDraft: true,
      fetches7d: 0, loaded7d: null, agents: [],
      updatedHoursAgo: 1, updatedBy: "support",
    },
  ],
  templates: [
    { id: "blank", title: "Blank", description: "Write your own." },
    ...["support-policy", "code-review", "incident-triage", "research-brief", "trace-debugging", "eval-writer"].map((id) => ({
      id, title: id.replaceAll("-", " "), description: `Use when reviewing ${id.replaceAll("-", " ")} with your team.`,
    })),
  ],
  importPreview: {
    bundles: ["new", "changed", "unchanged", "invalid"].map((status) => ({
      key: status, name: `skill-${status}`, root: `skills/${status}`, status, fileCount: 3, totalBytes: 1024,
      checks: {
        summary: { errors: status === "invalid" ? 1 : 0, warnings: status === "changed" ? 1 : 0, infos: 0 },
        items: status === "changed" ? [{ code: "description_short", severity: "warning", message: "Describe when to use this skill.", path: "SKILL.md" }] : [],
      },
    })),
    rejected: [],
    skipped: [".DS_Store"],
  },
};

// The browser-side fixture module: hooks with the real hooks' names and return
// shapes. Plain JavaScript, no JSX, no backticks, no template placeholders and
// no backslashes, so String.raw passes it through unchanged.
const DATA_MODULE = "export const FIXTURE = " + JSON.stringify(FIXTURE) + ";\n" + String.raw`
const NOW = Date.now();
const HOUR = 3600000;
const SNIPPET = 96;
const noop = () => {};
const lower = (value) => String(value == null ? "" : value).toLowerCase();
// ?fixture=refreshing answers with rows while a refetch is in flight;
// ?fixture=tags serves the older smoke check's 26 tagged skills.
const fixtureMode = () => new URLSearchParams(window.location.search).get("fixture") || "";
const META = new Map();

function toRow(skill) {
  META.set(skill.id, {
    agents: skill.agents || [],
    frontmatter: skill.owner ? { "metadata.owner": skill.owner } : {},
    latestTestFailed: Boolean(skill.latestTestFailed),
    regressed: Boolean(skill.regressed),
    loaded7d: skill.loaded7d,
    move: skill.move || null,
    withheld: Boolean(skill.withheld),
    files: skill.files || [],
  });
  return {
    id: skill.id,
    name: skill.name,
    description: skill.description,
    tags: skill.tags || [],
    latestVersion: skill.latestVersion == null ? null : skill.latestVersion,
    labels: skill.labels || [],
    hasDraft: Boolean(skill.hasDraft),
    fetches7d: skill.fetches7d || 0,
    usedBy: (skill.agents || []).length,
    updatedAt: new Date(NOW - skill.updatedHoursAgo * HOUR).toISOString(),
    updatedBy: skill.updatedBy ? FIXTURE.people[skill.updatedBy] : null,
  };
}

const SKILLS = FIXTURE.skills.map(toRow);
const TAGGED = Array.from({ length: 26 }, (_, index) => toRow({
  id: "tagged-" + index,
  name: "tagged-skill-" + index,
  description: "Use when reviewing tagged skill " + index + " for your team.",
  tags: [index === 25 ? "finance" : "support"],
  latestVersion: 1,
  labels: [{ name: "production", version: 1 }],
  fetches7d: index,
  updatedHoursAgo: index + 1,
  updatedBy: "platform",
}));

function frontmatterMatches(value, op, wanted) {
  const present = value != null && value !== "";
  if (op === "is_set") return present;
  if (op === "is_not_set") return !present;
  if (!present) return op === "not_equals" || op === "not_contains";
  const text = String(value);
  const target = String(wanted == null ? "" : wanted);
  if (op === "not_equals") return text !== target;
  if (op === "contains") return text.includes(target);
  if (op === "not_contains") return !text.includes(target);
  if (op === "starts_with") return text.startsWith(target);
  if (op === "ends_with") return text.endsWith(target);
  return text === target;
}

// The list request's filters, as the API applies them (camelCase useSkillsList params).
function keep(skill, options) {
  const meta = META.get(skill.id) || {};
  const term = lower(options.search).trim();
  const haystack = [skill.name, skill.description].concat(skill.tags);
  if (term && !haystack.some((value) => lower(value).includes(term))) return false;
  if (options.tag && !skill.tags.includes(options.tag)) return false;
  if (options.label && !skill.labels.some((label) => label.name === options.label)) return false;
  if (options.latestTestFailed && !meta.latestTestFailed) return false;
  if (options.regressedAfterLastLabelMove && !meta.regressed) return false;
  if (options.noRuntimeLoadDays && !(skill.fetches7d > 0 && meta.loaded7d === 0)) return false;
  if (options.usedByAgentId && !(meta.agents || []).includes(options.usedByAgentId)) return false;
  if (options.frontmatterKey && !frontmatterMatches((meta.frontmatter || {})[options.frontmatterKey], options.frontmatterOp, options.frontmatterValue)) return false;
  return true;
}

// Like the server: the first file holding the phrase, with a trimmed snippet
// of safe text around it.
function firstHit(files, phrase) {
  const needle = lower(phrase);
  for (const file of files) {
    const at = lower(file.text).indexOf(needle);
    if (at < 0) continue;
    const start = Math.max(0, at - Math.floor((SNIPPET - needle.length) / 2));
    const end = Math.min(file.text.length, start + SNIPPET);
    const snippet = start === 0 && end === file.text.length
      ? "Match in file"
      : (start > 0 ? FIXTURE.ellipsis : "") + file.text.slice(start, end) + (end < file.text.length ? FIXTURE.ellipsis : "");
    return { path: file.path, version: file.version, snippet };
  }
  return null;
}

function sortRows(rows, sort, order) {
  const direction = order === "asc" ? 1 : -1;
  const value = sort === "name" ? (skill) => skill.name : (skill) => skill.updatedAt;
  return rows.slice().sort((a, b) => (value(a) < value(b) ? -1 : value(a) > value(b) ? 1 : 0) * direction);
}

const statsCache = new Map();
function statsFor(pool) {
  if (!statsCache.has(pool))
    statsCache.set(pool, {
      total: pool.length,
      inProduction: pool.filter((skill) => skill.labels.some((label) => label.name === "production")).length,
      fetches7d: pool.reduce((sum, skill) => sum + skill.fetches7d, 0),
      myDrafts: pool.filter((skill) => skill.hasDraft).length,
    });
  return statsCache.get(pool);
}

function buildList(options, mode) {
  const pool = mode === "tags" ? TAGGED : SKILLS;
  const phrase = options.contentSearch ? String(options.contentSearch) : "";
  let matched = pool.filter((skill) => keep(skill, options));
  let withheld = 0;
  if (phrase) {
    const hits = [];
    matched.forEach((skill) => {
      const meta = META.get(skill.id) || {};
      if (meta.withheld) {
        withheld += 1;
        return;
      }
      const match = firstHit(meta.files || [], phrase);
      if (match) hits.push(Object.assign({}, skill, { contentMatches: [match] }));
    });
    matched = hits;
  }
  const sorted = sortRows(matched, options.sort, options.order);
  const page = Number(options.page) || 1;
  const pageSize = Number(options.pageSize) || 25;
  const data = {
    results: sorted.slice((page - 1) * pageSize, page * pageSize),
    count: sorted.length,
    page,
    pageSize,
    totalPages: Math.max(1, Math.ceil(sorted.length / pageSize)),
    stats: statsFor(pool),
  };
  if (phrase) data.contentSearchWithheld = withheld;
  const refreshing = mode === "refreshing";
  return {
    data,
    error: null,
    isError: false,
    isPending: false,
    isSuccess: true,
    isFetching: refreshing,
    isPlaceholderData: false,
    status: "success",
    fetchStatus: refreshing ? "fetching" : "idle",
    refetch: noop,
  };
}

// One answer object per request, so re-renders see the same data.
const listCache = new Map();
export function useSkillsList(request) {
  const options = request || {};
  // The checks read the last list request here: the search text goes out in
  // the request only, never in the page URL.
  window.__skillsListRequest = options;
  const mode = fixtureMode();
  const key = mode + "|" + JSON.stringify(options);
  if (!listCache.has(key)) listCache.set(key, buildList(options, mode));
  return listCache.get(key);
}

function runtimeFor(id) {
  const meta = META.get(id);
  if (!meta || meta.loaded7d === undefined) return null;
  return meta.move ? { loaded7d: meta.loaded7d, move: meta.move } : { loaded7d: meta.loaded7d };
}

const IDLE = { data: undefined, error: null, isError: false, isPending: true, isFetching: false, status: "pending", fetchStatus: "idle", refetch: noop };
const runtimeCache = new Map();
export function useLibraryRuntime(request) {
  const options = request || {};
  const ids = options.skillIds || [];
  if (options.enabled === false || ids.length === 0) return IDLE;
  const key = ids.join(",");
  if (!runtimeCache.has(key))
    runtimeCache.set(key, {
      data: { rows: ids.map((id) => ({ skillId: id, runtime: runtimeFor(id) })) },
      error: null, isError: false, isPending: false, isFetching: false, status: "success", fetchStatus: "idle", refetch: noop,
    });
  return runtimeCache.get(key);
}
export const useRuntimeFilterValues = () => IDLE;

const IDLE_AGENTS = { data: undefined, isError: false, isPending: true, isFetching: false };
const agentCache = new Map();
export function useLibraryAgents(search, enabled) {
  if (!enabled) return IDLE_AGENTS;
  const term = lower(search).trim();
  if (!agentCache.has(term))
    agentCache.set(term, {
      data: FIXTURE.agents.filter((agent) => !term || lower(agent.name).includes(term)),
      isError: false, isPending: false, isFetching: false,
    });
  return agentCache.get(term);
}

const detailCache = new Map();
export function useSkill(id) {
  if (!id) return IDLE;
  if (!detailCache.has(id)) {
    const skill = SKILLS.concat(TAGGED).find((item) => item.id === id) || { id, name: id, labels: [] };
    detailCache.set(id, {
      data: Object.assign({}, skill, {
        labels: skill.labels.map((label) => Object.assign({}, label, { canMove: true })),
        protectedLabelNames: ["production"],
        permissions: { canArchive: true, canManageLabelProtection: true },
        releaseRevision: 3,
      }),
      error: null, isError: false, isPending: false, isFetching: false, status: "success", refetch: noop,
    });
  }
  return detailCache.get(id);
}

const mutation = (result) => () => ({ mutate: noop, mutateAsync: async () => result, reset: noop, isPending: false, isError: false });
export const useCreateSkill = mutation({ id: "skill-new", permissions: { canRunTests: true } });
export const useArchiveSkill = mutation(undefined);
export const useImportPreview = mutation(FIXTURE.importPreview);
export const useImportSkills = mutation({ created: [{}], updated: [{}], unchanged: [{}], failed: [] });
const TEMPLATES = { data: FIXTURE.templates, isPending: false, isError: false, refetch: noop };
export const useSkillTemplates = () => TEMPLATES;
const LIMITS = { data: undefined, isPending: false, isError: false };
export const useSkillsLimits = () => LIMITS;
export const archivedSkillsReady = () => true;
export const downloadSkillsZip = async () => {};
export const getSkillErrorCode = (error) => (error ? error.code : undefined);

// A signed-in workspace admin, so Import and New skill show.
const IDENTITY = JSON.stringify([FIXTURE.organizationId, FIXTURE.workspaceId, FIXTURE.userId]);
const ACCESS = {
  scope: { organizationId: FIXTURE.organizationId, workspaceId: FIXTURE.workspaceId, userId: FIXTURE.userId },
  identity: IDENTITY,
  current: { current: IDENTITY },
  queryIdentity: { current: IDENTITY },
  enabled: true,
  headers: { "X-Organization-Id": FIXTURE.organizationId, "X-Workspace-Id": FIXTURE.workspaceId },
};
export const useSkillV11Scope = () => ACCESS;
const TESTING_OPTIONS = { data: { assistEnabled: false }, isPending: false, isError: false, refetch: noop };
export const useSkillTestingOptions = () => TESTING_OPTIONS;
const ORGANIZATION = {
  currentOrganizationId: FIXTURE.organizationId,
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
  currentWorkspaceId: FIXTURE.workspaceId,
  currentWorkspaceName: "Preview workspace",
  currentWorkspaceDisplayName: "Preview workspace",
  currentWorkspaceRole: "workspace_admin",
  wsLevel: 8,
  isReady: true,
  switchWorkspace: async () => {},
};
export const useWorkspace = () => WORKSPACE;
const AUTH = { authenticated: true, loading: false, user: { id: FIXTURE.userId, name: "Preview user" }, role: "Owner" };
export const useAuthContext = () => AUTH;
`;

// Each aliased module keeps every real export (export *) and overrides the
// hooks the library calls; a local export wins over a star export, so a name
// the fixtures do not cover still links. The real files are reached by paths
// the exact aliases below do not match.
const MODULES = {
  "virtual:f1-data": DATA_MODULE,
  "virtual:f1-skills": [
    'export * from "src/api/skills/index.js";',
    "export { useSkillsList, useLibraryAgents, useSkill, useArchiveSkill, archivedSkillsReady, downloadSkillsZip, useSkillTemplates, useCreateSkill, getSkillErrorCode, useSkillsLimits, useImportPreview, useImportSkills, useSkillV11Scope, useSkillTestingOptions } from \"virtual:f1-data\";",
  ].join("\n"),
  "virtual:f1-skills-runtime": [
    'export * from "src/api/skills/runtime.js";',
    'export { useLibraryRuntime, useRuntimeFilterValues } from "virtual:f1-data";',
  ].join("\n"),
  "virtual:f1-skills-testing": [
    'export * from "src/api/skills/testing.js";',
    'export { useSkillV11Scope, useSkillTestingOptions } from "virtual:f1-data";',
  ].join("\n"),
  "virtual:f1-organization": [
    'export * from "src/contexts/OrganizationContext.jsx";',
    'export { useOrganization } from "virtual:f1-data";',
  ].join("\n"),
  "virtual:f1-workspace": [
    'export * from "src/contexts/WorkspaceContext.jsx";',
    'export { useWorkspace } from "virtual:f1-data";',
  ].join("\n"),
  "virtual:f1-auth": [
    'export * from "src/auth/hooks/index.js";',
    'export { useAuthContext } from "virtual:f1-data";',
  ].join("\n"),
};

const ENTRY_URL = "/__f1_entry.js";
const ENTRY = [
  'import React from "react";',
  'import { createRoot } from "react-dom/client";',
  'import { BrowserRouter } from "react-router-dom";',
  'import { QueryClient, QueryClientProvider } from "@tanstack/react-query";',
  'import { CssBaseline } from "@mui/material";',
  'import { ThemeProvider, createTheme } from "@mui/material/styles";',
  'import "@fontsource/inter/400.css";',
  'import "@fontsource/inter/500.css";',
  'import "@fontsource/inter/600.css";',
  'import "@fontsource/inter/700.css";',
  'import { palette } from "src/theme/palette";',
  'import { typography } from "src/theme/typography";',
  'import { dsShape } from "src/theme/ds-tokens";',
  'import { shadows } from "src/theme/shadows";',
  'import { customShadows } from "src/theme/custom-shadows";',
  'import { componentsOverrides } from "src/theme/overrides";',
  'import { setSkillTracesOverride } from "src/sections/skills/runtime/skillTracesFlag";',
  'import SkillsLibraryView from "src/sections/skills/library/SkillsLibraryView";',
  'import NewSkillDialog from "src/sections/skills/library/NewSkillDialog";',
  'import ImportSkillsDialog from "src/sections/skills/library/ImportSkillsDialog";',
  "// The Loaded (7 days) column and the last two Show options need skill traces on.",
  "setSkillTracesOverride(true);",
  "const params = new URLSearchParams(location.search);",
  'const mode = params.get("theme") === "dark" ? "dark" : "light";',
  "const theme = createTheme({ palette: palette(mode), typography, shape: dsShape, shadows: shadows(mode), customShadows: customShadows(mode) });",
  "theme.components = componentsOverrides(theme);",
  "const screens = { new: NewSkillDialog, import: ImportSkillsDialog };",
  'const View = screens[params.get("screen")] || SkillsLibraryView;',
  "// The shared Filter panel reads through React Query even while closed.",
  "const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });",
  "const h = React.createElement;",
  'createRoot(document.getElementById("root")).render(h(QueryClientProvider, { client }, h(BrowserRouter, null, h(ThemeProvider, { theme }, h(CssBaseline), h(View, { open: true, onClose: () => {} })))));',
].join("\n");

const fixturePlugin = {
  name: "f1-library-fixtures",
  enforce: "pre",
  resolveId(id) {
    if (id === ENTRY_URL) return id;
    const key = id.startsWith("\0") ? id.slice(1) : id;
    return Object.hasOwn(MODULES, key) ? `\0${key}` : null;
  },
  load(id) {
    if (id === ENTRY_URL) return ENTRY;
    const key = id.startsWith("\0") ? id.slice(1) : id;
    return Object.hasOwn(MODULES, key) ? MODULES[key] : null;
  },
  configureServer(vite) {
    vite.middlewares.use(async (request, response, next) => {
      if (!request.url.startsWith("/dashboard/skills")) return next();
      response.setHeader("Content-Type", "text/html");
      response.end(await vite.transformIndexHtml(request.url, `<!doctype html><html><head><meta name="viewport" content="width=device-width,initial-scale=1"><title>Skills library preview</title></head><body><div id="root"></div><script type="module" src="${ENTRY_URL}"></script></body></html>`));
    });
  },
};

// One server per value of the file-search build flag. The script owns the flag
// (Vite reads VITE_* from process.env first), so nothing leaks in from the sandbox.
async function startServer(contentSearch) {
  process.env.VITE_SKILL_CONTENT_SEARCH = contentSearch ? "on" : "off";
  const allow = [searchForWorkspaceRoot(root)];
  const modules = await realpath(path.join(root, "node_modules")).catch(() => null);
  if (modules) allow.push(modules);
  const server = await createServer({
    configFile: false,
    root,
    cacheDir: path.join(cacheRoot, contentSearch ? "vite-file-search-on" : "vite-file-search-off"),
    logLevel: "warn",
    clearScreen: false,
    server: { host: "127.0.0.1", port: 0, fs: { allow } },
    esbuild: { jsx: "automatic" },
    optimizeDeps: {
      entries: [
        "src/sections/skills/library/SkillsLibraryView.jsx",
        "src/sections/skills/library/NewSkillDialog.jsx",
        "src/sections/skills/library/ImportSkillsDialog.jsx",
        "src/api/skills/index.js",
        "src/api/skills/runtime.js",
        "src/api/skills/testing.js",
        "src/contexts/OrganizationContext.jsx",
        "src/contexts/WorkspaceContext.jsx",
        "src/auth/hooks/index.js",
      ],
      include: ["react", "react-dom", "react-dom/client", "react-router-dom", "@tanstack/react-query", "@mui/material", "@mui/material/styles"],
    },
    resolve: {
      alias: [
        // Exact: only the specifiers the library imports, never their subpaths.
        { find: /^src\/api\/skills$/, replacement: "virtual:f1-skills" },
        { find: /^src\/api\/skills\/runtime$/, replacement: "virtual:f1-skills-runtime" },
        { find: /^src\/api\/skills\/testing$/, replacement: "virtual:f1-skills-testing" },
        { find: /^src\/contexts\/OrganizationContext$/, replacement: "virtual:f1-organization" },
        { find: /^src\/contexts\/WorkspaceContext$/, replacement: "virtual:f1-workspace" },
        { find: /^src\/auth\/hooks$/, replacement: "virtual:f1-auth" },
        { find: /^src\//, replacement: `${root}/src/` },
      ],
    },
    plugins: [fixturePlugin],
  });
  await server.listen();
  return { server, origin: `http://127.0.0.1:${server.httpServer.address().port}` };
}

async function withServer(contentSearch, work) {
  const { server, origin } = await startServer(contentSearch);
  try {
    await work(origin);
  } finally {
    await server.close();
  }
}

// ---------------------------------------------------------------------------
// Captions: one table for the manifest and the run summary.

const CAPTIONS = {
  "01-default.png": "The library as it opens: 9 skills under one toolbar with the search box, Show, Used by agent and Filter.",
  "01-default-dark.png": "The same default library in the dark theme.",
  "02-search-refund.png": 'Typing "refund" in the search box narrows the list to the 3 skills whose name, description or tags mention it.',
  "03-show-menu.png": "The Show menu open: All skills, In production, Latest test failed, Worse since the last production change, and Fetched, not loaded (7 days).",
  "04-show-latest-test-failed.png": "Show set to Latest test failed: one skill is left, and a chip under the toolbar names the filter.",
  "05-filter-panel-owner.png": "The Filter panel open with two rows: Owner (metadata.owner) equals support-emea, and Latest test = Failed.",
  "06-chips-two-filters.png": "With the panel closed, the chips row shows both active filters: Owner = support-emea and Latest test = Failed.",
  "07-after-clear.png": "After Clear in the chips row: no filters are left and all 9 skills are back.",
  "08-agent-picker.png": "The Used by agent picker open, listing the workspace's two agents.",
  "09-empty-search.png": 'A search with no match ("pricing-matrix") shows a no-results message with a Clear filters button.',
  "10-loading-dimmed.png": "While the next results load, the rows already on screen are dimmed instead of being replaced.",
  "flag-on-11-search-inside-files.png": 'File search build only: after typing "store credit", a Search inside files link appears under the box while the name search narrows the list.',
  "flag-on-12-file-matches.png": "File search build only: 3 skills whose files hold the phrase, each with its file, version and a trimmed snippet, plus a note that one skill's files weren't searched.",
  "walkthrough.webm": "A short video of scenes 01 to 07: search, the Show menu, Latest test failed, adding the Owner filter, the chips and Clear.",
};
const NOTES = [
  "Synthetic data only: 9 made-up skills, 2 made-up agents and made-up owners. No backend, no real names, emails or keys.",
  "Skill traces are switched on for this preview. That adds the Loaded (7 days) column and the last two Show options; the deployment default for skill traces is off.",
  "Files 01 to 10 and walkthrough.webm come from a build with file search off, as phase 1 ships. Files starting flag-on- come from a build with VITE_SKILL_CONTENT_SEARCH=on.",
  "checks/ holds the older smoke-check screenshots: light and dark, 1280 and 390 px, each page state, both dialogs and the Tag row.",
];

// ---------------------------------------------------------------------------
// Run bookkeeping: every step records its failure and the run goes on, so one
// bad selector never costs the rest of the preview.

const failures = [];
const captured = [];
const browserErrors = [];
const brief = (error) => String(error?.message ?? error).replace(/\s+/g, " ").slice(0, 400);
const slug = (label) => label.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");

async function scene(label, work, page) {
  try {
    await work();
    return true;
  } catch (error) {
    const message = `${label}: ${brief(error)}`;
    failures.push(message);
    process.stderr.write(`FAIL ${message}\n`);
    if (page) await page.screenshot({ path: path.join(checksDir, `failed-${slug(label)}.png`), animations: "disabled" }).catch(() => {});
    return false;
  }
}

function check(ok, message) {
  if (ok) return;
  failures.push(message);
  process.stderr.write(`FAIL ${message}\n`);
}

function watch(page, label, { record = true } = {}) {
  page.setDefaultTimeout(30000);
  page.setDefaultNavigationTimeout(60000);
  page.on("pageerror", (error) => {
    process.stderr.write(`Browser error (${label}): ${error.message}\n`);
    if (record) browserErrors.push(`${label}: ${error.message}`);
  });
}

// Only the fixtures answer data requests: XHR and fetch are blocked, same-origin
// or not, except the Iconify API that draws the icons. Everything else must come
// from the Vite server.
const ICON_HOSTS = /(^|\.)(iconify\.design|simplesvg\.com|unisvg\.com)$/;
function guardRoute(route, origin) {
  const request = route.request();
  const url = request.url();
  let host = "";
  try {
    host = new URL(url).hostname;
  } catch {
    host = "";
  }
  if (ICON_HOSTS.test(host)) return route.continue();
  if (["xhr", "fetch"].includes(request.resourceType())) return route.abort();
  return url.startsWith(origin) ? route.continue() : route.abort();
}

let browser;
async function newContext(origin, options = {}) {
  const context = await browser.newContext({ viewport: VIEWPORT, deviceScaleFactor: 1, ...options });
  await context.route("**/*", (route) => guardRoute(route, origin));
  return context;
}

// ---------------------------------------------------------------------------
// Page helpers, shared by the screenshots, the video and the older checks.

const libraryUrl = (origin, query = {}) => `${origin}/dashboard/skills?${new URLSearchParams({ theme: "light", ...query })}`;
const searchBox = (page) => page.getByRole("textbox", { name: "Search skills", exact: true });
const showSelect = (page) => page.getByRole("combobox", { name: "Show", exact: true });
const agentPicker = (page) => page.getByRole("combobox", { name: "Used by agent", exact: true });
const filterButton = (page) => page.getByRole("button", { name: /^Filter/ });
// The Filter panel is the open popover that holds "Clear all"; the Show menu is a popover too.
const filterPanel = (page) => page.locator(".MuiPopover-paper").filter({ has: page.locator('[data-filter-panel-action="clear"]') });
const rowLink = (page, name) => page.getByRole("link", { name, exact: true }).first();
const chips = (page) => page.locator("[data-filter-chip-column]");
const chip = (page, column) => page.locator(`[data-filter-chip-column="${column}"]`).first();
const clearChipsButton = (page) => page.locator('[data-filter-chips-action="clear"]').first();
const fileSearchOffer = (page) => page.getByRole("button", { name: /^Search inside files for/ });
const urlParam = (page, key, value) =>
  page.waitForFunction(([name, expected]) => new URLSearchParams(location.search).get(name) === expected, [key, value]);
// The fixture records the library's last list request (camelCase useSkillsList params).
const listRequest = (page, key, value) =>
  page.waitForFunction(([name, expected]) => (window.__skillsListRequest || {})[name] === expected, [key, value]);
// Typed text never goes in the page URL, neither as `search` nor anywhere else in it.
async function assertTextNotInUrl(page, text) {
  const search = await page.evaluate(() => location.search);
  assert.equal(new URLSearchParams(search).has("search"), false, "the page URL holds search");
  assert.equal(decodeURIComponent(search.replaceAll("+", " ")).includes(text), false, "the page URL holds the typed text");
}

async function settle(page) {
  await page.waitForLoadState("networkidle", { timeout: 8000 }).catch(() => {});
  // Icons come from the Iconify API at runtime; offline they stay blank instead of failing the run.
  await page.locator("svg.component-iconify").first().waitFor({ timeout: 5000 }).catch(() => {});
  await page.evaluate(() => document.fonts.ready.then(() => true)).catch(() => {});
  await page.waitForTimeout(300);
}

async function shoot(page, file) {
  await settle(page);
  await page.screenshot({ path: path.join(output, file), animations: "disabled" });
  captured.push(file);
  process.stdout.write(`saved ${file}\n`);
}

async function openLibrary(page, origin, query = {}) {
  await page.goto(libraryUrl(origin, query));
  await searchBox(page).waitFor();
}

async function openDefault(page, origin, query = {}) {
  await openLibrary(page, origin, query);
  await rowLink(page, "refund-policy").waitFor();
  await rowLink(page, "handoff-checklist").waitFor();
}

// The box sends `search` with the list request after a 500 ms pause in
// typing, and never writes it to the page URL.
async function searchFor(page, text, delay) {
  await searchBox(page).click();
  await page.keyboard.type(text, { delay });
  await listRequest(page, "search", text);
  await assertTextNotInUrl(page, text);
}

async function clearSearch(page, delay) {
  const length = (await searchBox(page).inputValue()).length;
  if (!length) return;
  await searchBox(page).click();
  await page.keyboard.press("End");
  for (let index = 0; index < length; index += 1) {
    await page.keyboard.press("Backspace");
    if (delay) await page.waitForTimeout(delay);
  }
  await listRequest(page, "search", "");
  await rowLink(page, "gift-wrapping").waitFor();
}

async function openShowMenu(page) {
  await showSelect(page).click();
  await page.getByRole("option", { name: "All skills", exact: true }).waitFor();
}

async function chooseShow(page, name) {
  await page.getByRole("option", { name }).click();
  await page.getByRole("listbox").waitFor({ state: "hidden" });
}

// From Show = Latest test failed: open the panel, add a row, pick Owner, type the value.
async function addOwnerFilter(page, delay) {
  await filterButton(page).click();
  const panel = filterPanel(page);
  await panel.waitFor();
  // The panel loads its rows from the URL when it opens; wait for the existing row first.
  await panel.getByText("Latest test", { exact: true }).first().waitFor();
  await panel.getByRole("button", { name: "Add filter", exact: true }).click();
  await panel.getByRole("button", { name: "Property", exact: true }).click();
  await page.locator('[data-filter-property-option="fm:metadata.owner"]').click();
  await panel.getByPlaceholder("Enter text...").last().click();
  await page.keyboard.type("support-emea", { delay });
  // Rows apply on their own after a short pause; equals is the default operator.
  await urlParam(page, "frontmatter_value", "support-emea");
  await urlParam(page, "frontmatter_op", "equals");
}

async function closePanel(page) {
  await page.keyboard.press("Escape");
  await filterPanel(page).waitFor({ state: "hidden" });
  await chips(page).nth(1).waitFor();
}

async function clearChips(page) {
  await clearChipsButton(page).click();
  await chips(page).first().waitFor({ state: "detached" });
  await rowLink(page, "gift-wrapping").waitFor();
}

async function openAgentPicker(page) {
  await agentPicker(page).click();
  const first = page.getByRole("option", { name: AGENT_NAMES[0], exact: true });
  try {
    await first.waitFor({ timeout: 3000 });
  } catch {
    await page.keyboard.press("ArrowDown");
    await first.waitFor();
  }
  await page.getByRole("option", { name: AGENT_NAMES[1], exact: true }).waitFor();
}

// ---------------------------------------------------------------------------
// Scenes.

const FAILED_TEST = { latest_test_failed: "true" };
const OWNER = { frontmatter_key: "metadata.owner", frontmatter_op: "equals", frontmatter_value: "support-emea" };

// A cold cache prebundles dependencies on the first load, which can take minutes.
async function warmUp(origin, label) {
  const context = await newContext(origin);
  const page = await context.newPage();
  watch(page, label, { record: false });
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
  watch(page, "preview");
  try {
    await scene("01 default", async () => {
      await openDefault(page, origin);
      await shoot(page, "01-default.png");
      check((await page.getByRole("link").filter({ hasText: /-/ }).count()) >= 9, "01: fewer than 9 skill rows");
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
      check((await rowLink(page, "returns-desk").count()) === 1, "02: returns-desk (tagged refunds) is missing");
      // Proves the build flag really is off for scenes 01 to 10.
      check((await fileSearchOffer(page).count()) === 0, "02: the file-search-off build shows Search inside files");
    }, page);

    await scene("03 Show menu", async () => {
      await openDefault(page, origin);
      await openShowMenu(page);
      await shoot(page, "03-show-menu.png");
      check((await page.getByRole("option", { name: /^Fetched, not loaded/ }).count()) === 1, "03: Show lacks Fetched, not loaded (skill traces off?)");
    }, page);

    await scene("04 Show = Latest test failed", async () => {
      await openLibrary(page, origin, FAILED_TEST);
      await rowLink(page, "escalation-guide").waitFor();
      await shoot(page, "04-show-latest-test-failed.png");
      check((await showSelect(page).innerText()).trim() === "Latest test failed", "04: Show does not read Latest test failed");
      check((await rowLink(page, "refund-policy").count()) === 0, "04: rows without a failed test are still listed");
      check(/Latest test\s*=\s*Failed/.test(await chip(page, "latest_test").innerText()), "04: no Latest test = Failed chip");
    }, page);

    await scene("05 Filter panel, Owner", async () => {
      await openLibrary(page, origin, { ...FAILED_TEST, ...OWNER });
      await rowLink(page, "escalation-guide").waitFor();
      await filterButton(page).click();
      const panel = filterPanel(page);
      await panel.waitFor();
      await panel.getByText("Owner (metadata.owner)").first().waitFor();
      await shoot(page, "05-filter-panel-owner.png");
      check((await panel.getByPlaceholder("Enter text...").first().inputValue()) === "support-emea", "05: the Owner row does not hold support-emea");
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
      check((await showSelect(page).innerText()).trim() === "All skills", "07: Show does not read All skills after Clear");
    }, page);

    await scene("08 agent picker", async () => {
      await openDefault(page, origin);
      await openAgentPicker(page);
      await shoot(page, "08-agent-picker.png");
    }, page);

    await scene("09 empty search", async () => {
      // An old link's ?search= fills the box once and then leaves the URL.
      await openLibrary(page, origin, { search: "pricing-matrix" });
      await page.getByText('No skills match "pricing-matrix"').first().waitFor();
      await urlParam(page, "search", null);
      check((await searchBox(page).inputValue()) === "pricing-matrix", "09: the link's search did not fill the box");
      await assertTextNotInUrl(page, "pricing-matrix");
      await shoot(page, "09-empty-search.png");
      check((await page.getByRole("button", { name: "Clear filters" }).count()) === 1, "09: no Clear filters button");
    }, page);

    await scene("10 loading, rows dimmed", async () => {
      await openLibrary(page, origin, { fixture: "refreshing" });
      await rowLink(page, "refund-policy").waitFor();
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
  watch(page, "file search");
  const phrase = "store credit";
  try {
    // 12 continues from 11: the submitted phrase lives only in memory.
    await scene("11 and 12 file search", async () => {
      await openDefault(page, origin);
      await searchBox(page).click();
      await page.keyboard.type(phrase, { delay: 40 });
      await fileSearchOffer(page).waitFor();
      // Until it is submitted, the typed text is a name search, sent in the request only.
      await listRequest(page, "search", phrase);
      await assertTextNotInUrl(page, phrase);
      await rowLink(page, "gift-wrapping").waitFor({ state: "detached" });
      await rowLink(page, "returns-desk").waitFor();
      await shoot(page, "flag-on-11-search-inside-files.png");

      await fileSearchOffer(page).click();
      await chip(page, "content_search").waitFor();
      await listRequest(page, "contentSearch", phrase);
      await listRequest(page, "search", "");
      await assertTextNotInUrl(page, phrase);
      await page.getByText(/^SKILL\.md \(v4\)/).first().waitFor();
      await page.getByText("Files in 1 skill weren't searched.").first().waitFor();
      await shoot(page, "flag-on-12-file-matches.png");
      check((await page.getByText(/latest, not in production yet/).count()) === 1, "12: no match from a version that is not in production");
    }, page);
  } finally {
    await context.close();
  }
}

async function walk(page, origin) {
  const pause = (ms = 1400) => page.waitForTimeout(ms);
  await openDefault(page, origin);
  await settle(page);
  await pause(1800);
  await searchFor(page, "refund", 120);
  await rowLink(page, "gift-wrapping").waitFor({ state: "detached" });
  await pause();
  await clearSearch(page, 70);
  await pause(600);
  await openShowMenu(page);
  await pause();
  await chooseShow(page, /^Latest test failed/);
  await urlParam(page, "latest_test_failed", "true");
  await rowLink(page, "refund-policy").waitFor({ state: "detached" });
  await pause();
  await addOwnerFilter(page, 110);
  await pause();
  await closePanel(page);
  await pause();
  await clearChips(page);
  await pause(2200);
}

// Last on the flag-off server, in its own guard: video needs Playwright's ffmpeg.
async function recordWalkthrough(origin) {
  let context;
  let video;
  try {
    context = await newContext(origin, { recordVideo: { dir: videoTmp, size: VIEWPORT } });
    const page = await context.newPage();
    watch(page, "walkthrough");
    video = page.video();
    await walk(page, origin);
  } catch (error) {
    check(false, `walkthrough video: ${brief(error)}`);
  } finally {
    await context?.close().catch(() => {});
  }
  if (!video) return;
  try {
    await video.saveAs(path.join(output, "walkthrough.webm"));
    captured.push("walkthrough.webm");
    process.stdout.write("saved walkthrough.webm\n");
  } catch (error) {
    check(false, `walkthrough video save: ${brief(error)}`);
  }
}

// The older smoke checks, updated for the new library: every page state in both
// themes at desktop and phone width, the two dialogs, and the Filter panel's Tag row.
async function legacyChecks(origin) {
  const context = await newContext(origin);
  const page = await context.newPage();
  watch(page, "checks");
  page.setDefaultTimeout(15000);
  try {
    for (const theme of ["light", "dark"]) {
      for (const width of [1280, 390]) {
        await page.setViewportSize({ width, height: 900 });
        for (const state of ["rows", "empty", "loading", "error", "new", "import"]) {
          await scene(`check ${theme} ${width} ${state}`, async () => {
            const query = { theme };
            if (state === "new" || state === "import") query.screen = state;
            else if (state !== "rows") query.state = state;
            await page.goto(libraryUrl(origin, query));
            if (state === "rows") {
              await rowLink(page, "refund-policy").waitFor();
              // One toolbar row: the search box, Show, Used by and the shared Filter button.
              assert.equal(await searchBox(page).inputValue(), "");
              assert.equal(await searchBox(page).getAttribute("placeholder"), "Search skills");
              assert.equal((await showSelect(page).innerText()).trim(), "All skills");
              assert.equal(await agentPicker(page).getAttribute("placeholder"), "Any agent");
              assert.equal(await page.getByRole("button", { name: "Filter", exact: true }).isVisible(), true);
              assert.equal(await chips(page).count(), 0);
              if (width === 1280) await page.getByRole("button", { name: "Actions for refund-policy" }).locator("svg").waitFor({ timeout: 8000 }).catch(() => {});
            }
            if (state === "empty") await page.getByRole("button", { name: "Create your first skill" }).waitFor();
            // Desktop: DataTable's skeleton rows under the real headers. Phone: the card list's skeleton.
            if (state === "loading") await page.getByLabel(width === 1280 ? "Loading" : "Loading skills", { exact: true }).first().waitFor();
            if (state === "error") await page.getByRole("button", { name: "Retry" }).waitFor();
            if (state === "new") {
              await page.getByRole("textbox", { name: "Name", exact: true }).fill("Invalid_Name");
              assert.equal(await page.getByRole("button", { name: "Create skill" }).isEnabled(), false);
            }
            if (state === "import") {
              const chooseFolder = page.getByRole("button", { name: "Choose folder", exact: true }).first();
              for (const key of ["Enter", "Space"]) {
                await chooseFolder.focus();
                const [chooser] = await Promise.all([
                  page.waitForEvent("filechooser", { timeout: 3000 }),
                  chooseFolder.press(key),
                ]);
                assert.equal(await chooser.element().getAttribute("webkitdirectory"), "", `${key} opens the directory picker`);
              }
              await page.locator('input[type="file"]:not([webkitdirectory])').first().setInputFiles({ name: "SKILL.md", mimeType: "text/markdown", buffer: Buffer.from("Synthetic skill") });
              await page.getByRole("button", { name: "Preview import" }).click();
              await page.getByRole("checkbox", { name: "Select skill-invalid" }).waitFor();
              assert.equal((await page.getByRole("combobox", { name: /^Also label as/ }).innerText()).trim(), "None");
              assert.equal(await page.getByRole("checkbox", { name: "Select skill-invalid" }).isEnabled(), false);
              assert.equal(await page.getByRole("button", { name: "Import", exact: true }).isEnabled(), false);
              await page.getByRole("checkbox", { name: "I reviewed the warnings for the selected skills." }).check();
              assert.equal(await page.getByRole("button", { name: "Import", exact: true }).isEnabled(), true);
            }
            assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, "page overflow");
            await page.screenshot({ path: path.join(checksDir, `${theme}-${width}-${state}.png`), fullPage: true, animations: "disabled" });
          }, page);
        }

        await scene(`check ${theme} ${width} tag filter`, async () => {
          await page.goto(libraryUrl(origin, { fixture: "tags", theme }));
          await rowLink(page, "tagged-skill-0").waitFor();
          assert.equal(await rowLink(page, "tagged-skill-25").count(), 0);
          // The Tag row of the shared Filter panel: it applies on its own, with no Apply button.
          const tagParam = (value) => urlParam(page, "tag", value);
          const tagChip = chip(page, "tag");
          await filterButton(page).click();
          await page.getByRole("button", { name: "Property", exact: true }).click();
          await page.locator('[data-filter-property-option="tag"]').click();
          const tagValue = page.getByPlaceholder("Enter text...").first();
          await tagValue.fill("finance");
          await tagParam("finance");
          // Escape closes the panel and keeps its row.
          await page.keyboard.press("Escape");
          await rowLink(page, "tagged-skill-25").waitFor();
          assert.match(await tagChip.innerText(), /Tag\s*=\s*finance/);
          // A chip reopens the panel on its row.
          await tagChip.click();
          await tagValue.fill("support");
          await tagParam("support");
          await page.keyboard.press("Escape");
          await rowLink(page, "tagged-skill-0").waitFor();
          assert.equal(await rowLink(page, "tagged-skill-25").count(), 0);
          await tagChip.click();
          await tagValue.fill("missing-tag");
          await tagParam("missing-tag");
          await page.keyboard.press("Escape");
          await page.getByText("No skills match your filters").first().waitFor();
          // The chips row's Clear removes every filter.
          await clearChipsButton(page).click();
          await tagParam(null);
          assert.equal(await chips(page).count(), 0);
          await rowLink(page, "tagged-skill-0").waitFor();
          assert.equal(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth), true, "page overflow");
          await page.screenshot({ path: path.join(checksDir, `${theme}-${width}-tag-filter.png`), fullPage: true, animations: "disabled" });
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
  const [theme, width, ...rest] = file.replace(/\.png$/, "").split("-");
  return `Older smoke check: ${rest.join(" ")}, ${theme} theme, ${width} px wide.`;
}

async function writeManifest() {
  const files = Object.keys(CAPTIONS)
    .filter((file) => captured.includes(file))
    .map((file) => ({ file, caption: CAPTIONS[file] }));
  const checkFiles = (await readdir(checksDir).catch(() => [])).filter((file) => file.endsWith(".png")).sort();
  const manifest = {
    title: "Skills library (Search-first): preview set",
    generatedAt: new Date().toISOString(),
    viewport: VIEWPORT,
    notes: NOTES,
    files,
    missing: Object.keys(CAPTIONS).filter((file) => !captured.includes(file)),
    checks: checkFiles.map((file) => ({ file: `checks/${file}`, caption: checkCaption(file) })),
    complete: failures.length === 0,
    failures,
  };
  await writeFile(path.join(output, "manifest.json"), `${JSON.stringify(manifest, null, 2)}\n`);
}

// ---------------------------------------------------------------------------
// Run: the preview first (file search off), then the file-search scenes (on),
// then the older checks (off again, on a warm cache).

try {
  browser = await chromium.launch({ headless: true, executablePath: process.env.SKILLS_CHROME_PATH || undefined, args: ["--disable-dev-shm-usage"] });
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
    await warmUp(origin, "warm-up, older checks");
    await legacyChecks(origin);
  });
} catch (error) {
  check(false, `run: ${brief(error)}`);
} finally {
  await browser?.close().catch(() => {});
  if (browserErrors.length) failures.push(`Browser runtime errors: ${browserErrors.join(" | ").slice(0, 2000)}`);
  await writeManifest().catch((error) => process.stderr.write(`Could not write manifest.json: ${brief(error)}\n`));
  await rm(cacheRoot, { recursive: true, force: true });
  await rm(videoTmp, { recursive: true, force: true });
}

const summary = Object.keys(CAPTIONS)
  .filter((file) => captured.includes(file))
  .map((file) => `  ${file}: ${CAPTIONS[file]}`)
  .join("\n");
if (failures.length) {
  process.stdout.write(`FAIL: ${failures.length} problem(s); the preview files that were saved are listed in manifest.json.\n${failures.map((item) => `  - ${item}`).join("\n")}\n`);
  process.exitCode = 1;
} else {
  process.stdout.write(`PASS: ${captured.length} preview files and the older smoke checks. Output: ${output}\n`);
}
process.stdout.write(`${summary}\n`);
// Vite or the browser can leave a handle open; never let the cloud run hang.
setTimeout(() => process.exit(), 2000).unref();
