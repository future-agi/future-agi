import { afterEach, beforeEach, describe, expect, it, onTestFinished, vi } from "vitest";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderWithRouter } from "src/utils/test-utils";
import SkillsLibraryView from "./SkillsLibraryView";
import NewSkillDialog from "./NewSkillDialog";
import ImportSkillsDialog from "./ImportSkillsDialog";
import ArchivedSkillsView from "./ArchivedSkillsView";
import { enqueueSnackbar } from "notistack";
import { setSkillTracesOverride } from "../runtime/skillTracesFlag";
import { savedFiltersKey } from "./libraryFilters";

const api = vi.hoisted(() => ({
  isViewer: false, canAdmin: true, restoreReady: false, canArchive: true, list: vi.fn(), templates: vi.fn(), create: vi.fn(), archive: vi.fn(),
  assistEnabled: true, canMove: true, preview: vi.fn(), importSkills: vi.fn(), download: vi.fn(), refetch: vi.fn(), limits: vi.fn(),
  // The organization, workspace and user the library belongs to, whether that scope names a signed-in user yet, and
  // the agents for the Used by filter.
  scopeKey: "scope-a", scopeReady: true, agents: vi.fn(),
}));
// Whether the Omega Console is offered here; off unless a test turns it on.
const omega = vi.hoisted(() => ({ enabled: false }));
vi.mock("src/sections/omega/shell/useOmegaConsole", () => ({
  useOmegaConsole: () => ({ enabled: omega.enabled }),
}));
vi.mock("src/sections/omega/shell/useOmegaProducts", () => ({
  useOmegaProductStatus: () => "admitted",
}));
const AGENT_ID = "00000000-1111-2222-3333-444444444444";
// One list for every render, as a loaded query keeps its data.
const AGENTS = [{ id: AGENT_ID, name: "Reader" }];
vi.mock("src/api/skills/runtime", () => ({ useLibraryRuntime: () => ({ data: { rows: [] }, isPending: false, isError: false, fetchStatus: 'idle' }) }));
vi.mock("src/api/skills", () => ({
  // The generated contract decides whether the archive confirm promises a way back.
  archivedSkillsReady: () => api.restoreReady,
  useSkillsList: api.list,
  useLibraryAgents: (search, open) => api.agents(search, open),
  useSkill: () => ({ data: { ...skill, labels: skill.labels.map((label) => ({ ...label, canMove: api.canMove })), protectedLabelNames: ["production"], permissions: { canArchive: api.canArchive, canManageLabelProtection: api.canMove }, releaseRevision: 3 } }),
  useSkillTemplates: api.templates,
  useCreateSkill: () => ({ mutateAsync: api.create, isPending: false }),
  useArchiveSkill: () => ({ mutateAsync: api.archive, isPending: false }),
  useImportPreview: () => ({ mutateAsync: api.preview, isPending: false }),
  useImportSkills: () => ({ mutateAsync: api.importSkills, isPending: false }),
  useSkillsLimits: api.limits,
  downloadSkillsZip: api.download,
  getSkillErrorCode: (error) => error.code,
}));
vi.mock("../utils/access", () => ({ useSkillsAccess: () => ({ ready: true, isViewer: api.isViewer, canWrite: !api.isViewer, canAdmin: api.canAdmin, scopeKey: api.scopeKey, scopeReady: api.scopeReady }) }));
// The real Filter panel behind a double that keeps the props it got last, so
// a test can read which element the panel opens next to.
const panelProps = vi.hoisted(() => ({ last: null }));
vi.mock("src/components/filter/FilterPanel", async (importOriginal) => {
  const actual = await importOriginal();
  const Panel = actual.default;
  return {
    ...actual,
    default: function RecordedFilterPanel(props) {
      panelProps.last = props;
      return <Panel {...props} />;
    },
  };
});
// Only the toast is replaced. The Filter panel's imports reach the app snackbar, whose styles wrap notistack's own components.
vi.mock("notistack", async (importOriginal) => ({ ...(await importOriginal()), enqueueSnackbar: vi.fn() }));
// Ask AI's answer, and the field list the panel last gave it.
const ai = vi.hoisted(() => ({ parse: vi.fn(), schema: [] }));
vi.mock("src/hooks/use-ai-filter", () => ({
  useAIFilter: (schema) => {
    ai.schema = schema;
    return { parseQuery: ai.parse, loading: false, error: null };
  },
}));
// CTX5 rewrites the restore dialog's own copy in parallel, so this lane tests the view against a stand-in.
// The stand-in runs the real operation hook, so the retained key and retry behave as they do in the dialog.
vi.mock("../contexts/ContextSafetyDialog", async () => {
  const { useAuthoringOperation } = await vi.importActual(
    "../editor/HotfixHeadReview",
  );
  return {
    default: function Dialog({
      scopeKey,
      resource,
      review,
      canAct,
      onApply,
      onApplied,
      onClose,
    }) {
      const operation = useAuthoringOperation(scopeKey);
      const input = {
        expectedReleaseRevision: review.releaseRevision,
        note: "",
        expectedReviewFingerprint: review.reviewFingerprint,
      };
      const done = (result) => {
        if (result) onApplied(result);
      };
      return (
        <div role="dialog" aria-label={`Restore ${resource.name}`}>
          {review.labels.map((label) => (
            <p key={label.name}>
              {label.name} v{label.version}
            </p>
          ))}
          {review.blockers.map((blocker) => (
            <p key={blocker}>{blocker}</p>
          ))}
          <p data-testid="can-act">{String(canAct)}</p>
          <button
            disabled={review.blocked}
            onClick={async () => done(await operation.run(onApply, input))}
          >
            Confirm restore
          </button>
          <button onClick={async () => done(await operation.retry())}>
            Retry restore
          </button>
          <button onClick={onClose}>Close</button>
        </div>
      );
    },
  };
});

const skill = {
  id: "skill-1",
  name: "support-policy",
  description: "Use when answering customer refund questions.",
  tags: ["support"],
  latestVersion: 3,
  labels: [{ name: "production", version: 2 }],
  hasDraft: true,
  fetches7d: 12,
  updatedAt: "2026-11-06T12:00:00Z",
  updatedBy: { id: "user-1", name: "Sam" },
};
const stats = { total: 82, inProduction: 42, fetches7d: 719, myDrafts: 17 };
const templates = [
  { id: "blank", title: "Blank", description: "Write your own." },
  {
    id: "support-policy",
    title: "Support policy",
    description: "Use when answering refund questions.",
  },
];
const listResult = (overrides = {}) => ({
  data: {
    results: [skill],
    count: 1,
    page: 1,
    pageSize: 25,
    totalPages: 1,
    stats,
    ...overrides,
  },
  isPending: false,
  isError: false,
  isFetching: false,
  refetch: api.refetch,
});
const bundle = (key, status = "new", warnings = 0, errors = 0) => ({
  key,
  root: key,
  name: key,
  status,
  fileCount: 1,
  totalBytes: 128,
  checks: {
    summary: { errors, warnings, infos: 0 },
    items: warnings
      ? [
          {
            code: "description_short",
            severity: "warning",
            message: "Describe when to use this skill.",
            path: "SKILL.md",
          },
        ]
      : [],
  },
});

beforeEach(() => {
  vi.clearAllMocks();
  omega.enabled = false;
  // Filters saved from the chips row would come back in every later test.
  window.localStorage.clear();
  api.isViewer = false; api.canAdmin = true; api.restoreReady = false; api.canArchive = true;
  api.canMove = true; api.assistEnabled = true; api.scopeKey = "scope-a"; api.scopeReady = true;
  // As with the real hook, agents arrive only once the panel, or a link, asks for them.
  api.agents.mockImplementation((_search, open) => ({
    data: open ? AGENTS : undefined,
    isFetching: false,
    isError: false,
  }));
  api.list.mockReturnValue(listResult());
  api.templates.mockReturnValue({
    data: templates,
    isPending: false,
    isError: false,
    refetch: vi.fn(),
  });
  api.create.mockResolvedValue({
    id: "created-1",
    permissions: { canRunTests: true },
  });
  api.archive.mockResolvedValue(undefined);
  api.preview.mockResolvedValue({
    bundles: [bundle("valid-skill")],
    rejected: [],
    skipped: [],
  });
  api.importSkills.mockResolvedValue({
    created: [{ name: "valid-skill" }],
    updated: [],
    unchanged: [],
    failed: [],
  });
  api.limits.mockReturnValue({ data: undefined });
});

// An answer with no rows; the workspace stats still come back.
const emptyPage = (more = {}) => listResult({ results: [], count: 0, ...more });

// FilterButton's panel runs React Query hooks even while it is closed.
const libraryUi = () => (
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <SkillsLibraryView />
  </QueryClientProvider>
);
function renderLibrary(search = "") {
  return renderWithRouter(libraryUi(), { route: `/dashboard/skills${search}` });
}
const url = () => new URLSearchParams(window.location.search);
const searchBox = () => screen.getByRole("textbox", { name: "Search skills" });
const chip = (column) => document.querySelector(`[data-filter-chip-column="${column}"]`);
const removeChip = (column) => fireEvent.click(chip(column).querySelector(".MuiChip-deleteIcon"));
// The chips row's "+" (the panel's own Add filter has no aria-label), found
// whether or not a closing panel still hides the page from the accessibility tree.
const chipsPlus = () => document.querySelector('button[aria-label="Add filter"]');
// The open panel is modal and hides the rest of the page from the accessibility tree.
const filterButton = () => screen.getByRole("button", { name: /^Filter/, hidden: true });
// Tracing's red dot on the Filter pill, there while any filter is set.
const filterDot = () => filterButton().querySelector(".MuiBadge-dot:not(.MuiBadge-invisible)");
// Ask AI in the open panel: the page's own example, a sentence and Enter. The mocked answer comes at once.
const AI_PLACEHOLDER = "Ask AI — e.g. 'skills tagged billing whose latest test failed'";
const askAi = (text) => {
  const box = screen.getByPlaceholderText(AI_PLACEHOLDER);
  fireEvent.change(box, { target: { value: text } });
  fireEvent.keyDown(box, { key: "Enter" });
};
// The field the panel last described to Ask AI.
const aiField = (field) => ai.schema.find((item) => item.field === field);
// Escape inside the panel closes it and applies anything still pending. While
// a row's value list is open, the first Escape closes only that list.
const closePanel = (inside) => fireEvent.keyDown(inside, { key: "Escape" });
const pickProperty = (id) => {
  fireEvent.click(screen.getByRole("button", { name: "Property" }));
  fireEvent.click(document.querySelector(`[data-filter-property-option="${id}"]`));
};
// A choice row's value box, which opens its value list.
const valueTrigger = (field) => document.querySelector(`[data-filter-value-trigger="${field}"]`);
// A choice row's value list: open it, optionally type to get "+ Specify", then pick.
// The list stays open after the pick.
const pickValue = (field, value, { typed = false } = {}) => {
  fireEvent.click(valueTrigger(field));
  if (typed) fireEvent.change(screen.getByPlaceholderText("Search values..."), { target: { value } });
  fireEvent.click(document.querySelector(`[data-filter-value-option="${value}"]`));
};
// The Query tab: one step types, takes the highlighted option and waits for
// the next phase's placeholder.
const openQueryTab = () => {
  fireEvent.click(filterButton());
  fireEvent.click(screen.getByRole("tab", { name: "Query" }));
};
const queryStep = async (typed, nextPlaceholder) => {
  const input = screen.getByRole("combobox");
  fireEvent.focus(input);
  fireEvent.change(input, { target: { value: typed } });
  fireEvent.keyDown(input, { key: "ArrowDown" });
  fireEvent.keyDown(input, { key: "Enter" });
  await waitFor(() => expect(input).toHaveAttribute("placeholder", nextPlaceholder));
  return input;
};
const queryTokens = () => [...document.querySelectorAll(".MuiAutocomplete-root .MuiChip-root")];
const queryValueStatus = () => document.querySelector("[data-query-value-status]");
// Below sm: every max-width media query matches, as on a phone.
const phoneScreen = () =>
  vi.stubGlobal("matchMedia", (query) => ({ matches: /max-width/.test(query), media: query, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} }));

function renderCreate(onClose = vi.fn()) {
  return renderWithRouter(<NewSkillDialog open onClose={onClose} />, {
    route: "/dashboard/skills",
  });
}

function fillCreate(name = "my-skill") {
  fireEvent.change(screen.getByRole("textbox", { name: "Name" }), {
    target: { value: name },
  });
  fireEvent.change(screen.getByRole("textbox", { name: "Description" }), {
    target: { value: "Use when reviewing a support request for a refund." },
  });
}

function chooseFolder() {
  const file = new File(
    ["---\nname: valid-skill\n---\nInstructions"],
    "SKILL.md",
    { type: "text/markdown" },
  );
  Object.defineProperty(file, "webkitRelativePath", {
    value: "valid-skill/SKILL.md",
  });
  fireEvent.change(screen.getByLabelText("Choose skill folder"), {
    target: { files: [file] },
  });
}

async function renderImport() {
  renderWithRouter(<ImportSkillsDialog open onClose={vi.fn()} />);
  chooseFolder();
  fireEvent.click(screen.getByRole("button", { name: "Preview import" }));
  await screen.findByRole("button", { name: "Import", exact: true });
}

describe("Skills library", () => {
  it("shows each Langfuse lock note in its own preview row", async () => {
    const notes = [
      "Langfuse lock matched (v3). File contents unverified.",
      "Langfuse lock entry missing for this path.",
      "Langfuse lock mismatch. Check the skill name and pinned version.",
      "Langfuse lockfile invalid.",
    ];
    const bundles = notes.map((message, index) => {
      const item = bundle(`skill-${index}`);
      item.checks.items.push({
        code: "langfuse_lock",
        severity: "info",
        message,
      });
      item.checks.summary.infos = 1;
      return item;
    });
    api.preview.mockResolvedValueOnce({ bundles, rejected: [], skipped: [] });
    await renderImport();
    notes.forEach((note, index) => {
      const checkbox = screen.getByRole("checkbox", {
        name: `Select skill-${index}`,
      });
      expect(checkbox.closest("tr")).toHaveTextContent(note);
      expect(screen.getAllByText(note)).toHaveLength(1);
    });
    expect(api.importSkills).not.toHaveBeenCalled();
  });

  it("renders rows, production and unpublished versions, and workspace-wide metrics", () => {
    api.list.mockReturnValue(
      listResult({
        results: [
          skill,
          {
            ...skill,
            id: "skill-2",
            name: "new-skill",
            latestVersion: null,
            labels: [],
          },
        ],
      }),
    );
    renderLibrary();
    expect(
      screen.getByRole("link", { name: "support-policy" }),
    ).toHaveAttribute("href", "/dashboard/skills/skill-1");
    expect(screen.getByText("Not published")).toBeInTheDocument();
    expect(screen.getByText("v2")).toBeInTheDocument();
    expect(screen.getByText("v3")).toBeInTheDocument();
    expect(screen.getByText(/82 skills/)).toBeInTheDocument();
    expect(screen.getByText(/42 in production/)).toBeInTheDocument();
    expect(screen.getByText(/719 fetches in 7 days/)).toBeInTheDocument();
    expect(screen.getByText(/17 drafts/)).toBeInTheDocument();
    expect(screen.getByText(/drafts/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("link", { name: "support-policy" }));
    expect(window.location.pathname).toBe("/dashboard/skills/skill-1");
  });

  it("opens template selection inside the first-run create dialog", () => {
    api.list.mockReturnValue(
      listResult({
        results: [],
        count: 0,
        stats: { total: 0, inProduction: 0, fetches7d: 0, myDrafts: 0 },
      }),
    );
    renderLibrary();
    expect(
      screen.getByRole("button", { name: "Create your first skill" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Import a folder or ZIP" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "New skill" }),
    ).not.toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Create your first skill" }),
    );
    expect(
      screen.getByRole("combobox", { name: "Start from" }),
    ).toHaveTextContent("Blank");
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Start from" }));
    fireEvent.click(screen.getByRole("option", { name: "Support policy" }));
    expect(
      screen.getByRole("combobox", { name: "Start from" }),
    ).toHaveTextContent("Support policy");
  });

  it("keeps workspace metrics when search returns no results and clears the search and filters", () => {
    api.list.mockReturnValue(listResult({ results: [], count: 0 }));
    renderLibrary("?search=missing&tag=support&label=production&page=3&sort=name&order=asc&keep=yes");
    expect(screen.getByText('No skills match "missing"')).toBeInTheDocument();
    expect(screen.getByText("Try a different search or clear the filters.")).toBeInTheDocument();
    expect(screen.getByText(/719 fetches in 7 days/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Write from scratch" })).not.toBeInTheDocument();
    expect(searchBox()).toHaveValue("missing");
    // The link's search text left the URL as soon as it filled the box.
    expect(url().has("search")).toBe(false);
    expect(url().get("page")).toBe("3");
    fireEvent.click(screen.getByRole("button", { name: /Clear filters/i }));
    for (const key of ["search", "page", "tag", "label"]) expect(url().get(key)).toBeNull();
    expect(url().get("keep")).toBe("yes");
    expect(url().get("sort")).toBe("name");
    expect(searchBox()).toHaveValue("");
    expect(api.list.mock.lastCall[0]).toMatchObject({ search: "", page: 1 });
    expect(chip("tag")).toBeNull();
  });

  it("has one toolbar row: the search box and Filter", () => {
    renderLibrary();
    expect(searchBox()).toHaveAttribute("placeholder", "Search skills");
    // Tracing's Filter pill: the word alone, and no dot while nothing is set.
    expect(filterButton()).toHaveAccessibleName("Filter");
    expect(filterButton()).toHaveTextContent(/^Filter$/);
    expect(filterButton()).toHaveAttribute("aria-expanded", "false");
    expect(filterDot()).toBeNull();
    // The pill is the button's own look; the panel never gets it.
    expect(panelProps.last).not.toHaveProperty("appearance");
    // Every filter is a row in the Filter panel, so no other control sits beside the box.
    const field = (name) => screen.queryByRole("textbox", { name }) ?? screen.queryByRole("combobox", { name });
    for (const name of ["Show", "Used by agent", "Tag", "Label", "Frontmatter key", "Match", "Value", "Sort", "Sort by", "Search file text"]) expect(field(name)).toBeNull();
    for (const name of ["More filters", "Search files", "Clear filters"]) expect(screen.queryByRole("button", { name })).toBeNull();
    expect(screen.queryByRole("button", { name: /Search inside files/ })).toBeNull();
    // No badge while rows load, and no chips row while nothing is set.
    expect(screen.queryByText("Updating…")).toBeNull();
    expect(chip("tag")).toBeNull();
  });

  it("marks the filters from a link with the pill's dot, and names their count", () => {
    renderLibrary(`?tag=support&used_by_agent_id=${AGENT_ID}`);
    // As on Tracing the pill reads "Filter" alone; its name keeps the count.
    expect(filterButton()).toHaveTextContent(/^Filter$/);
    expect(filterButton()).toHaveAccessibleName("Filter, 2 active");
    expect(filterDot()).not.toBeNull();
  });

  it("opens the panel on Ask AI and Basic | Query, as Tracing does, with an example from this page", () => {
    renderLibrary();
    fireEvent.click(filterButton());
    expect(filterButton()).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByPlaceholderText(AI_PLACEHOLDER)).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Basic" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tab", { name: "Query" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Property" })).toBeInTheDocument();
    // Ask AI works from the panel's own fields, not from Tracing's trace data.
    expect(panelProps.last).toMatchObject({ showAi: true, aiGrounding: "schema", aiPlaceholder: AI_PLACEHOLDER });
  });

  it("offers each field, and the frontmatter keys together, as one Query token at a time, and Tag again for its own list", async () => {
    renderLibrary("?tag=support&frontmatter_key=license&frontmatter_value=mit&used_by_agent_id=" + AGENT_ID);
    fireEvent.click(filterButton());
    fireEvent.click(screen.getByRole("tab", { name: "Query" }));
    const fieldOptions = () => [...document.querySelectorAll("[data-query-field-options-list] li")].map((item) => item.textContent);
    const offered = (name) => fieldOptions().some((text) => text.startsWith(name));
    fireEvent.focus(screen.getByRole("combobox"));
    await waitFor(() => expect(fieldOptions().length).toBeGreaterThan(0));
    // The License and Used by rows are tokens here, so no frontmatter key and
    // no second agent is offered for another token. The Tag token is a list,
    // so Tag is offered again: its next tag joins that token.
    for (const name of ["Owner (metadata.owner)", "License", "Compatibility", "Allowed tools", "Used by"]) expect(offered(name)).toBe(false);
    for (const name of ["Tag", "Label", "Latest test"]) expect(offered(name)).toBe(true);
  });

  it("adds a tag from the Query tab to the one Tag token, any of which matches, from page 1", async () => {
    api.list.mockReturnValue(listResult({ results: [{ ...skill, tags: ["support", "finance"] }] }));
    renderLibrary("?tag=support&page=2&keep=yes");
    openQueryTab();
    await queryStep("Tag", "pick operator...");
    const input = await queryStep("equals", "type or pick value...");
    // A tag no skill on the page has, typed.
    fireEvent.change(input, { target: { value: "billing" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(url().getAll("tag")).toEqual(["support", "billing"]));
    expect(url().get("keep")).toBe("yes");
    await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ tag: ["support", "billing"], page: 1 }));
    // Still one Tag token, as the one Tag row; nothing was refused.
    const tagTokens = queryTokens().filter((token) => token.textContent.startsWith("Tag "));
    expect(tagTokens).toHaveLength(1);
    expect(tagTokens[0]).toHaveTextContent("Tag equals support – billing");
    expect(screen.queryByText(/was not added/)).toBeNull();
    // Its × takes the whole list.
    fireEvent.click(tagTokens[0].querySelector(".MuiChip-deleteIcon"));
    await waitFor(() => expect(url().getAll("tag")).toEqual([]));
  });

  it("takes several typed tags on the Tag row while the page has no tags to suggest", async () => {
    api.list.mockReturnValue(listResult({ results: [{ ...skill, tags: [] }] }));
    renderLibrary("?keep=yes");
    fireEvent.click(filterButton());
    pickProperty("tag");
    // The value list, not a text box, so "+ Specify" can take one tag after another.
    expect(screen.queryByPlaceholderText("Enter text...")).toBeNull();
    pickValue("tag", "billing", { typed: true });
    await waitFor(() => expect(url().getAll("tag")).toEqual(["billing"]));
    // The applied tag is now a suggestion; the row is still the same value list.
    fireEvent.change(screen.getByPlaceholderText("Search values..."), { target: { value: "finance" } });
    fireEvent.click(document.querySelector('[data-filter-value-option="finance"]'));
    await waitFor(() => expect(url().getAll("tag")).toEqual(["billing", "finance"]));
    expect(api.list.mock.lastCall[0]).toMatchObject({ tag: ["billing", "finance"], page: 1 });
    expect(url().get("keep")).toBe("yes");
  });

  it("renders a recoverable error without a misleading empty state", () => {
    api.list.mockReturnValue({ ...listResult(), isError: true });
    renderLibrary();
    expect(screen.getByText("Couldn't load skills.")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(api.refetch).toHaveBeenCalledOnce();
  });

  it.each(["loading", "error", "empty"])("allows the %s state through the URL", (state) => {
    renderLibrary(`?state=${state}`);
    if (state === "loading") {
      // The only loader: DataTable's skeleton rows, under the real column headers.
      expect(screen.getByLabelText("Loading")).toBeInTheDocument();
      expect(screen.getByText("Name", { selector: ".MuiDataGrid-columnHeaderTitle" })).toBeInTheDocument();
    } else {
      const copy = { error: "Couldn't load skills.", empty: "Give your agents a shared library" };
      expect(screen.getByText(copy[state])).toBeInTheDocument();
    }
    expect(screen.queryByRole("link", { name: "support-policy" })).not.toBeInTheDocument();
  });

  it("parses URL filters and sends the search after a pause, from page 1, without writing it to the URL", async () => {
    renderLibrary("?tag=support&label=staging&sort=name&order=asc&page=4&page_size=50&keep=yes");
    // Tag and label go to the list as lists, any of whose values matches.
    expect(api.list).toHaveBeenLastCalledWith({ search: "", tag: ["support"], label: ["staging"], sort: "name", order: "asc", page: 4, pageSize: 50 });
    fireEvent.change(searchBox(), { target: { value: "refund " } });
    // Typing alone sends nothing, and writes nothing to the URL.
    expect(api.list).toHaveBeenLastCalledWith(expect.objectContaining({ search: "", page: 4 }));
    expect(window.location.search).not.toContain("refund");
    await waitFor(() =>
      expect(api.list).toHaveBeenLastCalledWith({ search: "refund", tag: ["support"], label: ["staging"], sort: "name", order: "asc", page: 1, pageSize: 50 }),
    { timeout: 2000 });
    // The search went out in the request only: the URL keeps the filters and loses the page.
    expect(url().has("search")).toBe(false);
    expect(window.location.search).not.toContain("refund");
    expect(url().has("page")).toBe(false);
    expect(url().get("tag")).toBe("support");
    expect(url().get("keep")).toBe("yes");
    // The typed text is kept as typed.
    expect(searchBox()).toHaveValue("refund ");
  });

  it("fills the box once from an old link and removes the text from the URL", () => {
    renderLibrary("?search=support-policy&tag=support&page=2");
    expect(searchBox()).toHaveValue("support-policy");
    expect(api.list.mock.lastCall[0]).toMatchObject({ search: "support-policy", tag: ["support"], page: 2 });
    expect(url().has("search")).toBe(false);
    expect(window.location.search).not.toContain("support-policy");
    // The rest of the link stays as it was.
    expect(url().get("tag")).toBe("support");
    expect(url().get("page")).toBe("2");
  });

  it("filters by any tag from the Filter panel's Tag row, from page 1, and shows it as a chip", async () => {
    const workspaceSkills = Array.from({ length: 26 }, (_, index) => ({
      ...skill,
      id: `skill-${index}`,
      name: `skill-${index}`,
      tags: [index === 25 ? "finance" : "support"],
    }));
    api.list.mockImplementation(({ tag, page, pageSize }) => {
      const matches = workspaceSkills.filter(
        (item) => !tag.length || tag.some((one) => item.tags.includes(one)),
      );
      return listResult({
        results: matches.slice((page - 1) * pageSize, page * pageSize),
        count: matches.length,
        totalPages: Math.ceil(matches.length / pageSize),
      });
    });
    renderLibrary("?search=skill&keep=yes");
    // The one finance skill is the 26th, past the first page.
    expect(screen.queryByRole("link", { name: "skill-25" })).not.toBeInTheDocument();
    fireEvent.click(filterButton());
    pickProperty("tag");
    // The value list suggests this page's tags; "+ Specify" takes any other.
    pickValue("tag", "finance", { typed: true });
    // The panel has no Apply button: a picked value applies at once.
    await waitFor(() => expect(api.list).toHaveBeenLastCalledWith(expect.objectContaining({ tag: ["finance"], search: "skill", page: 1 })));
    expect(url().get("tag")).toBe("finance");
    expect(url().get("keep")).toBe("yes");
    // The first Escape closes the value list, the second the panel.
    closePanel(valueTrigger("tag"));
    closePanel(valueTrigger("tag"));
    await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
    expect(screen.getByRole("link", { name: "skill-25" })).toBeInTheDocument();
    expect(chip("tag")).toHaveTextContent(/Tag\s*=\s*finance/);
    expect(filterButton()).toHaveAccessibleName("Filter, 1 active");
    expect(filterDot()).not.toBeNull();
  });

  it("suggests the page's tags in the Tag row", () => {
    renderLibrary();
    fireEvent.click(filterButton());
    pickProperty("tag");
    fireEvent.click(valueTrigger("tag"));
    const option = document.querySelector('[data-filter-value-option="support"]');
    expect(option).not.toBeNull();
    // A skill list takes several tags, any of which matches.
    expect(option).toHaveAttribute("role", "checkbox");
  });

  it("filters by two tags on the one Tag row, any of which matches, and shows them on one chip", async () => {
    api.list.mockReturnValue(listResult({ results: [{ ...skill, tags: ["support", "finance"] }] }));
    renderLibrary("?page=2&keep=yes");
    fireEvent.click(filterButton());
    pickProperty("tag");
    // The value list stays open after a pick, so a second pick adds to the first.
    pickValue("tag", "support");
    fireEvent.click(document.querySelector('[data-filter-value-option="finance"]'));
    await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ tag: ["support", "finance"], page: 1 }));
    // The URL repeats the key once per tag.
    expect(url().getAll("tag")).toEqual(["support", "finance"]);
    expect(url().get("keep")).toBe("yes");
    closePanel(valueTrigger("tag"));
    closePanel(valueTrigger("tag"));
    await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
    // One chip, as Tracing's "is one of", and one active filter.
    expect(chip("tag")).toHaveTextContent(/Tag\s*is one of\s*support, finance/);
    expect(filterButton()).toHaveAccessibleName("Filter, 1 active");
  });

  it("reads two tags and two labels from a link, one chip each, and the chip's × takes its whole list", () => {
    renderLibrary("?tag=support&tag=finance&label=production&label=staging&keep=yes");
    expect(api.list.mock.lastCall[0]).toMatchObject({ tag: ["support", "finance"], label: ["production", "staging"], page: 1 });
    expect(chip("tag")).toHaveTextContent(/Tag\s*is one of\s*support, finance/);
    expect(chip("label")).toHaveTextContent(/Label\s*is one of\s*production, staging/);
    expect(filterButton()).toHaveAccessibleName("Filter, 2 active");
    removeChip("tag");
    expect(url().getAll("tag")).toEqual([]);
    expect(url().getAll("label")).toEqual(["production", "staging"]);
    expect(url().get("keep")).toBe("yes");
    expect(api.list.mock.lastCall[0]).toMatchObject({ tag: [], label: ["production", "staging"] });
  });

  it("shows a link's two tags in one Query token", () => {
    api.list.mockReturnValue(listResult({ results: [{ ...skill, tags: ["support", "finance"] }] }));
    renderLibrary("?tag=support&tag=finance");
    openQueryTab();
    const tagTokens = queryTokens().filter((token) => token.textContent.startsWith("Tag "));
    expect(tagTokens).toHaveLength(1);
    expect(tagTokens[0]).toHaveTextContent(/support/);
    expect(tagTokens[0]).toHaveTextContent(/finance/);
  });

  it("opens a two-tag chip with both tags on its row, and leaves the link as it was", async () => {
    api.list.mockReturnValue(listResult({ results: [{ ...skill, tags: ["support", "finance"] }] }));
    renderLibrary("?tag=support&tag=finance&label=production&label=staging");
    const link = window.location.search;
    fireEvent.click(chip("tag"));
    await waitFor(() => expect(valueTrigger("tag")).toHaveTextContent(/support/));
    expect(valueTrigger("tag")).toHaveTextContent(/finance/);
    expect(valueTrigger("label")).toHaveTextContent(/production/);
    expect(valueTrigger("label")).toHaveTextContent(/staging/);
    fireEvent.click(valueTrigger("tag"));
    expect(document.querySelector('[data-filter-value-option="support"]')).toHaveAttribute("aria-checked", "true");
    expect(document.querySelector('[data-filter-value-option="finance"]')).toHaveAttribute("aria-checked", "true");
    closePanel(valueTrigger("tag"));
    closePanel(valueTrigger("tag"));
    await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
    // Opening and closing the panel changes nothing: the rows go back to the same link.
    expect(window.location.search).toBe(link);
  });

  it("takes a typed tag that differs from a suggestion only in case, as the server matches tags exactly", async () => {
    api.list.mockReturnValue(listResult({ results: [{ ...skill, tags: ["Finance"] }] }));
    renderLibrary();
    fireEvent.click(filterButton());
    pickProperty("tag");
    fireEvent.click(valueTrigger("tag"));
    fireEvent.change(screen.getByPlaceholderText("Search values..."), { target: { value: "finance" } });
    // The suggestion stays, and "+ Specify" offers the typed case beside it.
    expect(document.querySelector('[data-filter-value-option="Finance"]')).not.toBeNull();
    const typed = document.querySelector('[data-filter-value-option="finance"]');
    expect(typed).toHaveTextContent("+ Specify: finance");
    fireEvent.click(typed);
    await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ tag: ["finance"], page: 1 }));
    expect(url().get("tag")).toBe("finance");
  });

  it("keeps a Query tag in the case it was typed, as the Tag row does", async () => {
    api.list.mockReturnValue(listResult({ results: [{ ...skill, tags: ["Finance"] }] }));
    renderLibrary();
    openQueryTab();
    await queryStep("Tag", "pick operator...");
    // The suggestion "Finance" is listed, and typed text is a tag of its own.
    // Tag's one operator is the list operator, which the panel words as
    // "equals", as on a Tracing string row.
    const input = await queryStep("equals", "type or pick value...");
    fireEvent.change(input, { target: { value: "finance" } });
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ tag: ["finance"] }));
    expect(url().get("tag")).toBe("finance");
  });

  it("removes one chip, keeping the other filters and the search", () => {
    renderLibrary(`?search=policy&tag=support&label=staging&used_by_agent_id=${AGENT_ID}&page=2&keep=yes`);
    expect(chip("tag")).toHaveTextContent(/Tag\s*=\s*support/);
    expect(chip("label")).toHaveTextContent(/Label\s*=\s*staging/);
    removeChip("tag");
    expect(chip("tag")).toBeNull();
    expect(url().get("tag")).toBeNull();
    expect(url().get("keep")).toBe("yes");
    // Sent again from page 1, with the label, the search and the agent unchanged.
    expect(api.list).toHaveBeenLastCalledWith(expect.objectContaining({ tag: [], label: ["staging"], search: "policy", usedByAgentId: AGENT_ID, page: 1 }));
  });

  it("clears every filter and the agent from the chips row, and keeps the search box", () => {
    renderLibrary(`?search=policy&tag=support&frontmatter_key=license&frontmatter_value=mit&used_by_agent_id=${AGENT_ID}&sort=name`);
    fireEvent.click(document.querySelector('[data-filter-chips-action="clear"]'));
    for (const key of ["tag", "frontmatter_key", "frontmatter_value", "used_by_agent_id"]) expect(url().get(key)).toBeNull();
    expect(url().has("search")).toBe(false);
    expect(url().get("sort")).toBe("name");
    expect(searchBox()).toHaveValue("policy");
    expect(api.list.mock.lastCall[0]).toMatchObject({ search: "policy" });
    expect(api.list.mock.lastCall[0]).not.toHaveProperty("usedByAgentId");
    expect(api.list.mock.lastCall[0]).not.toHaveProperty("frontmatterKey");
    expect(document.querySelector("[data-filter-chip-column]")).toBeNull();
  });

  it("opens the Filter panel from a chip and from +", async () => {
    renderLibrary("?tag=support");
    fireEvent.click(chip("tag"));
    expect(filterButton()).toHaveAttribute("aria-expanded", "true");
    // The panel's Tag row holds the tag from the URL.
    await waitFor(() => expect(valueTrigger("tag")).toHaveTextContent("support"));
    closePanel(valueTrigger("tag"));
    await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
    expect(url().get("tag")).toBe("support");
    fireEvent.click(chipsPlus());
    expect(filterButton()).toHaveAttribute("aria-expanded", "true");
  });

  it("anchors the panel at the chip or + that opened it, and under Filter otherwise", async () => {
    renderLibrary("?tag=support&label=staging");
    const anchor = () => panelProps.last.anchorEl;
    const close = async () => {
      closePanel(screen.getByRole("tab", { name: "Basic" }));
      await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
    };
    // A chip opens the panel next to itself.
    fireEvent.click(chip("tag"));
    expect(panelProps.last.open).toBe(true);
    expect(anchor()).toBe(chip("tag"));
    await close();
    // So does the chips row's "+".
    const plus = chipsPlus();
    fireEvent.click(plus);
    expect(panelProps.last.open).toBe(true);
    expect(anchor()).toBe(plus);
    await close();
    // The Filter button passes no anchor, so the panel opens under it.
    fireEvent.click(filterButton());
    expect(panelProps.last.open).toBe(true);
    expect(anchor()).toBe(filterButton());
    await close();
    // Removing a chip forgets the chip the panel last opened at.
    fireEvent.click(chip("label"));
    expect(anchor()).toBe(chip("label"));
    await close();
    removeChip("label");
    expect(anchor()).toBe(filterButton());
    // So does the chips row's Clear.
    fireEvent.click(chip("tag"));
    expect(anchor()).toBe(chip("tag"));
    await close();
    fireEvent.click(document.querySelector('[data-filter-chips-action="clear"]'));
    expect(anchor()).toBe(filterButton());
  });

  it("sorts from the Name, Created and Updated headers and shows no sort for the default order", () => {
    renderLibrary("?page=2");
    const columnHeader = (title) => screen.getByText(title, { selector: ".MuiDataGrid-columnHeaderTitle" }).closest('[role="columnheader"]');
    // Newest update first is the default; it marks no header, and the table has no Sort select.
    expect(columnHeader("Updated")).not.toHaveAttribute("aria-sort", "descending");
    expect(screen.queryByRole("combobox", { name: "Sort" })).toBeNull();
    expect(screen.queryByRole("combobox", { name: "Sort by" })).toBeNull();
    fireEvent.click(columnHeader("Name"));
    expect(url().get("sort")).toBe("name");
    expect(url().get("order")).toBe("asc");
    expect(api.list).toHaveBeenLastCalledWith(expect.objectContaining({ sort: "name", order: "asc", page: 1 }));
    expect(columnHeader("Name")).toHaveAttribute("aria-sort", "ascending");
    fireEvent.click(columnHeader("Created"));
    expect(url().get("sort")).toBe("created");
    expect(url().get("order")).toBe("asc");
    expect(api.list).toHaveBeenLastCalledWith(expect.objectContaining({ sort: "created", order: "asc", page: 1 }));
  });

  describe("on a phone", () => {
    afterEach(() => vi.unstubAllGlobals());

    it("sorts the cards from a Sort by select", () => {
      phoneScreen();
      renderLibrary("?page=2");
      const sortBy = () => screen.getByRole("combobox", { name: "Sort by" });
      // The cards have no headers; the select names the default order.
      expect(sortBy()).toHaveTextContent("Recently updated");
      fireEvent.mouseDown(sortBy());
      // Named as the product's other sorts are: "A to Z".
      expect(screen.getByRole("option", { name: "Name A to Z" })).toBeInTheDocument();
      expect(screen.getByRole("option", { name: "Name Z to A" })).toBeInTheDocument();
      fireEvent.click(screen.getByRole("option", { name: "Newest first" }));
      expect(url().get("sort")).toBe("created");
      expect(url().get("order")).toBe("desc");
      expect(api.list).toHaveBeenLastCalledWith(expect.objectContaining({ sort: "created", order: "desc", page: 1 }));
      expect(sortBy()).toHaveTextContent("Newest first");
    });
  });

  it("normalizes malformed pagination and moves between server pages", () => {
    api.list.mockReturnValue(listResult({ count: 82, totalPages: 4 }));
    renderLibrary("?page=-3&page_size=1000");
    expect(api.list).toHaveBeenLastCalledWith(
      expect.objectContaining({ page: 1, pageSize: 25 }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    expect(api.list).toHaveBeenLastCalledWith(
      expect.objectContaining({ page: 2 }),
    );
    fireEvent.change(screen.getByRole("combobox", { name: "Rows per page" }), {
      target: { value: "100" },
    });
    expect(api.list).toHaveBeenLastCalledWith(
      expect.objectContaining({ page: 1, pageSize: 100 }),
    );
  });

  it("recovers from an empty last page after archiving", () => {
    api.list.mockReturnValue(
      listResult({ results: [], count: 25, totalPages: 1 }),
    );
    renderLibrary("?page=2");
    expect(
      screen.getByText("This page is no longer available"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Go to first page" }));
    expect(api.list).toHaveBeenLastCalledWith(
      expect.objectContaining({ page: 1 }),
    );
  });

  it("offers Run in Omega Console in the row menu only with its flag on", () => {
    const openMenu = () =>
      fireEvent.click(
        screen.getByRole("button", { name: "Actions for support-policy" }),
      );
    omega.enabled = true;
    const { unmount } = renderLibrary();
    openMenu();
    expect(
      screen.queryByRole("menuitem", { name: "Run in Omega Console" }),
    ).toBeNull();
    unmount();

    vi.stubGlobal("__FUTURE_AGI_CONFIG__", { VITE_OMEGA_CONSOLE_SKILLS: "1" });
    onTestFinished(() => vi.unstubAllGlobals());
    renderLibrary();
    openMenu();
    fireEvent.click(
      screen.getByRole("menuitem", { name: "Run in Omega Console" }),
    );
    expect(window.location.pathname).toBe("/dashboard/console/chat");
    expect(window.location.search).toBe(
      "?platformSkill=skill-1&skillName=support-policy",
    );
  });

  it("opens New skill at /dashboard/skills/new and returns to the library on Cancel", async () => {
    renderWithRouter(libraryUi(), { route: "/dashboard/skills/new" });
    const dialog = screen.getByRole("dialog");
    expect(within(dialog).getByText("New skill")).toBeInTheDocument();
    fireEvent.click(within(dialog).getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(window.location.pathname).toBe("/dashboard/skills");
  });

  it("opens the editor of a skill created at /dashboard/skills/new", async () => {
    renderWithRouter(libraryUi(), { route: "/dashboard/skills/new" });
    fillCreate("refund-policy");
    fireEvent.click(screen.getByRole("button", { name: "Create skill" }));
    await waitFor(() =>
      expect(window.location.pathname).toBe("/dashboard/skills/created-1/edit"),
    );
  });

  it("shows a viewer the library at /dashboard/skills/new", () => {
    api.isViewer = true;
    renderWithRouter(libraryUi(), { route: "/dashboard/skills/new" });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("requires archive confirmation and keeps portal clicks from opening the row", async () => {
    renderLibrary();
    fireEvent.click(
      screen.getByRole("button", { name: "Actions for support-policy" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Archive" }));
    expect(api.archive).not.toHaveBeenCalled();
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Cancel",
      }),
    );
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(window.location.pathname).toBe("/dashboard/skills");
    fireEvent.click(
      screen.getByRole("button", { name: "Actions for support-policy" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Archive" }));
    fireEvent.click(
      within(screen.getByRole("dialog")).getByRole("button", {
        name: "Archive",
      }),
    );
    await waitFor(() =>
      expect(api.archive).toHaveBeenCalledWith({
        id: "skill-1",
        expectedReleaseRevision: 3,
      }),
    );
    expect(window.location.pathname).toBe("/dashboard/skills");
  });

  it("says what archiving does here: no restore path, and which labels stop resolving", () => {
    renderLibrary();
    fireEvent.click(
      screen.getByRole("button", { name: "Actions for support-policy" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Archive" }));
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByText("Archive support-policy?")).toBeInTheDocument();
    expect(
      dialog.getByText(
        "Agents can no longer fetch it, including through labels.",
      ),
    ).toBeInTheDocument();
    expect(
      dialog.getByText(
        "Production points at v2. Agents following production will stop receiving this skill.",
      ),
    ).toBeInTheDocument();
    expect(
      dialog.getByText(
        "Restoring an archived skill isn't available in this workspace; contact support to restore it.",
      ),
    ).toBeInTheDocument();
    expect(
      dialog.queryByText(/More → Archived skills/),
    ).not.toBeInTheDocument();
    expect(dialog.getByRole("button", { name: "Archive" })).toHaveClass(
      "MuiButton-contained",
    );
  });

  it("points an admin to Archived skills when the workspace can restore, and omits the label line without labels", () => {
    api.restoreReady = true;
    api.list.mockReturnValue(
      listResult({ results: [{ ...skill, labels: [] }] }),
    );
    renderLibrary();
    fireEvent.click(
      screen.getByRole("button", { name: "Actions for support-policy" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Archive" }));
    const dialog = within(screen.getByRole("dialog"));
    expect(
      dialog.getByText("You can restore it from More → Archived skills."),
    ).toBeInTheDocument();
    expect(
      dialog.queryByText(/isn't available in this workspace/),
    ).not.toBeInTheDocument();
    expect(dialog.queryByText(/points at/)).not.toBeInTheDocument();
  });

  it("sends someone who can archive but is not an admin to a workspace admin", () => {
    api.restoreReady = true;
    api.canAdmin = false;
    renderLibrary();
    fireEvent.click(
      screen.getByRole("button", { name: "Actions for support-policy" }),
    );
    fireEvent.click(screen.getByRole("menuitem", { name: "Archive" }));
    const dialog = within(screen.getByRole("dialog"));
    expect(
      dialog.getByText(
        "A workspace admin can restore it from More → Archived skills.",
      ),
    ).toBeInTheDocument();
    expect(dialog.queryByText(/contact support/)).not.toBeInTheDocument();
  });

  it("names the fetch column by what it counts: a server fetch, never a use (UX-18)", () => {
    renderLibrary();
    expect(screen.getAllByText("Fetched (7 days)").length).toBeGreaterThan(0);
    expect(screen.queryByText("Used (7 days)")).not.toBeInTheDocument();
    expect(screen.queryByText("Fetches (7 days)")).not.toBeInTheDocument();
    // The runtime column is a separate, flagged change; nothing here claims a load.
    expect(screen.queryByText("Loaded (7 days)")).not.toBeInTheDocument();
    expect(screen.queryByText(/\buses? in 7 days/)).not.toBeInTheDocument();
  });

  it("keeps inapplicable row actions visible but disabled", () => {
    api.list.mockReturnValue(
      listResult({ results: [{ ...skill, latestVersion: null, labels: [] }] }),
    );
    renderLibrary();
    fireEvent.click(
      screen.getByRole("button", { name: "Actions for support-policy" }),
    );
    expect(
      screen.getByRole("menuitem", { name: "Copy install command" }),
    ).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByRole("menuitem", { name: "Download" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
  });

  it("sends a frontmatter filter from the URL, names it as a chip and clears all three params with its ×", () => {
    api.list.mockReturnValue(emptyPage());
    renderLibrary("?frontmatter_key=metadata.owner&frontmatter_op=contains&frontmatter_value=ali&page=3&keep=yes");
    expect(api.list).toHaveBeenLastCalledWith(expect.objectContaining({ frontmatterKey: "metadata.owner", frontmatterOp: "contains", frontmatterValue: "ali", page: 3 }));
    expect(chip("fm:metadata.owner")).toHaveTextContent(/Owner\s*contains\s*ali/);
    expect(screen.getByText("No skills match your filters")).toBeInTheDocument();
    removeChip("fm:metadata.owner");
    // The key, operator and value go together, and the list starts again from page 1.
    for (const name of ["frontmatter_key", "frontmatter_op", "frontmatter_value", "page"]) expect(url().has(name)).toBe(false);
    expect(url().get("keep")).toBe("yes");
    expect(api.list.mock.lastCall[0]).not.toHaveProperty("frontmatterKey");
  });

  it("reads a missing owner as Owner is null and sends is_not_set without a value", () => {
    // A presence match takes no value, so the one left in the link is dropped.
    renderLibrary("?frontmatter_key=metadata.owner&frontmatter_op=is_not_set&frontmatter_value=old");
    const request = api.list.mock.lastCall[0];
    expect(request).toMatchObject({ frontmatterKey: "metadata.owner", frontmatterOp: "is_not_set" });
    expect(request).not.toHaveProperty("frontmatterValue");
    expect(chip("fm:metadata.owner")).toHaveTextContent(/Owner\s*is null/);
  });

  it.each(["bad key", "1", "-1", "1_0", "metadata..owner"])("neither sends nor shows the invalid frontmatter key %j", (key) => {
    renderLibrary(`?frontmatter_key=${encodeURIComponent(key)}&frontmatter_value=alice`);
    expect(api.list.mock.calls.at(-1)[0]).not.toHaveProperty("frontmatterKey");
    // No chip names it, and Filter counts nothing.
    expect(document.querySelector("[data-filter-chip-column]")).toBeNull();
    expect(filterButton()).toHaveAccessibleName("Filter");
    expect(filterDot()).toBeNull();
  });

  it("names too many frontmatter search terms on the search field instead of offering a retry", () => {
    api.list.mockReturnValue({
      isPending: false,
      isError: true,
      isFetching: false,
      error: { statusCode: 400, code: "invalid_selector" },
      refetch: api.refetch,
    });
    renderLibrary(
      `?search=${encodeURIComponent(Array.from({ length: 6 }, (_, index) => `frontmatter.metadata.owner:${index}`).join(" "))}`,
    );
    expect(
      screen.getByText("Use up to 5 frontmatter terms."),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("textbox", { name: "Search skills" }),
    ).toHaveAttribute("aria-invalid", "true");
    expect(screen.queryByText("Couldn't load skills.")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Retry" }),
    ).not.toBeInTheDocument();
  });

  it("waits for a value before sending a frontmatter match", () => {
    renderLibrary("?frontmatter_key=metadata.owner");
    expect(api.list.mock.calls.at(-1)[0]).not.toHaveProperty("frontmatterKey");
    // A chip would claim a filter that was never sent.
    expect(chip("fm:metadata.owner")).toBeNull();
  });

  it("offers a key from the URL outside the built-in list as its own panel row", async () => {
    renderLibrary("?frontmatter_key=team.lead&frontmatter_op=starts_with&frontmatter_value=Ops");
    expect(api.list.mock.lastCall[0]).toMatchObject({ frontmatterKey: "team.lead", frontmatterOp: "starts_with", frontmatterValue: "Ops" });
    expect(chip("fm:team.lead")).toHaveTextContent(/Frontmatter: team\.lead\s*starts with\s*Ops/);
    fireEvent.click(filterButton());
    const panelRow = (await screen.findByDisplayValue("Ops")).closest(".MuiStack-root");
    expect(within(panelRow).getByText("Frontmatter: team.lead")).toBeInTheDocument();
    expect(within(panelRow).getByRole("combobox")).toHaveTextContent("starts with");
  });

  describe("a frontmatter key typed into the property search", () => {
    const searchProperties = (text) => {
      fireEvent.click(screen.getByRole("button", { name: "Property" }));
      fireEvent.change(screen.getByPlaceholderText("Search properties..."), { target: { value: text } });
    };
    const typedOption = () => document.querySelector("[data-filter-property-typed]");

    it("filters by any key, with the same params the old Frontmatter key row sent", async () => {
      renderLibrary("?page=2&keep=yes");
      fireEvent.click(filterButton());
      searchProperties("team.lead");
      // Offered the way Tracing offers an exact attribute.
      expect(typedOption()).toHaveAttribute("data-filter-property-option", "fm:team.lead");
      expect(typedOption()).toHaveTextContent("Use frontmatter key: team.lead");
      fireEvent.click(typedOption());
      const box = screen.getByPlaceholderText("Enter text...");
      const row = box.closest(".MuiStack-root");
      expect(within(row).getByText("Frontmatter: team.lead")).toBeInTheDocument();
      // A text key starts on equals, as the built-in keys do.
      expect(within(row).getByRole("combobox")).toHaveTextContent("equals");
      fireEvent.change(box, { target: { value: "Ops" } });
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ frontmatterKey: "team.lead", frontmatterOp: "equals", frontmatterValue: "Ops", page: 1 }));
      expect(url().get("frontmatter_key")).toBe("team.lead");
      expect(url().get("keep")).toBe("yes");
      // Every operator of the built-in keys, here starts with.
      fireEvent.mouseDown(within(row).getByRole("combobox"));
      fireEvent.click(screen.getByRole("option", { name: "starts with" }));
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ frontmatterKey: "team.lead", frontmatterOp: "starts_with", frontmatterValue: "Ops" }));
      closePanel(box);
      await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
      expect(chip("fm:team.lead")).toHaveTextContent(/Frontmatter: team\.lead\s*starts with\s*Ops/);
    });

    it("offers nothing extra for a built-in key or a key the server would refuse", () => {
      renderLibrary();
      fireEvent.click(filterButton());
      searchProperties("license");
      // The listed License row answers the search instead.
      expect(typedOption()).toBeNull();
      expect(document.querySelector('[data-filter-property-option="fm:license"]')).not.toBeNull();
      // So it does in another case, and a field's own name means that field.
      for (const [text, listed] of [["License", "fm:license"], ["tag", "tag"]]) {
        fireEvent.change(screen.getByPlaceholderText("Search properties..."), { target: { value: text } });
        expect(typedOption()).toBeNull();
        expect(document.querySelector(`[data-filter-property-option="${listed}"]`)).not.toBeNull();
      }
      fireEvent.change(screen.getByPlaceholderText("Search properties..."), { target: { value: "bad key" } });
      expect(typedOption()).toBeNull();
      expect(screen.getByText("No properties found")).toBeInTheDocument();
    });

    it("offers the frontmatter keys, and each other filter, on one row at a time", async () => {
      renderLibrary("?tag=support&frontmatter_key=license&frontmatter_value=mit");
      fireEvent.click(filterButton());
      await screen.findByDisplayValue("mit");
      fireEvent.click(screen.getByRole("button", { name: "Add filter" }));
      // The request takes one frontmatter match, and the Tag row holds every
      // tag, so a second row offers neither, typed keys included; everything
      // else stays.
      searchProperties("");
      for (const id of ["fm:metadata.owner", "fm:license", "fm:compatibility", "fm:allowed-tools", "tag"])
        expect(document.querySelector(`[data-filter-property-option="${id}"]`)).toBeNull();
      for (const id of ["label", "used_by_agent_id", "latest_test"])
        expect(document.querySelector(`[data-filter-property-option="${id}"]`)).not.toBeNull();
      fireEvent.change(screen.getByPlaceholderText("Search properties..."), { target: { value: "team.lead" } });
      expect(typedOption()).toBeNull();
    });

    it("keeps a linked key's row holding the frontmatter keys after its value is cleared", async () => {
      renderLibrary("?frontmatter_key=team.lead&frontmatter_value=Ops");
      fireEvent.click(filterButton());
      const box = await screen.findByDisplayValue("Ops");
      // With no value the key leaves the URL, so the panel no longer lists it.
      fireEvent.change(box, { target: { value: "" } });
      await waitFor(() => expect(url().get("frontmatter_key")).toBeNull());
      // Its row is still there and still holds the group: a new row offers
      // no frontmatter key, typed keys included, so no match is dropped.
      fireEvent.click(screen.getByRole("button", { name: "Add filter" }));
      searchProperties("");
      for (const id of ["fm:metadata.owner", "fm:license", "fm:compatibility", "fm:allowed-tools"])
        expect(document.querySelector(`[data-filter-property-option="${id}"]`)).toBeNull();
      expect(document.querySelector('[data-filter-property-option="tag"]')).not.toBeNull();
      fireEvent.change(screen.getByPlaceholderText("Search properties..."), { target: { value: "owner" } });
      expect(typedOption()).toBeNull();
    });
  });

  describe("File text in the Filter panel", () => {
    afterEach(() => vi.unstubAllEnvs());
    const fileChip = () => chip("content_search");
    const fileTextOption = () => document.querySelector('[data-filter-property-option="content_search"]');
    // Opens the panel, adds a File text row and types into it.
    const typeFileText = (text) => {
      fireEvent.click(filterButton());
      pickProperty("content_search");
      const box = screen.getByPlaceholderText("Enter text...");
      fireEvent.change(box, { target: { value: text } });
      return box;
    };

    it("offers a File text row only when the build turns file search on", () => {
      const off = renderLibrary();
      fireEvent.click(filterButton());
      fireEvent.click(screen.getByRole("button", { name: "Property" }));
      expect(fileTextOption()).toBeNull();
      off.unmount();
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      renderLibrary();
      fireEvent.click(filterButton());
      fireEvent.click(screen.getByRole("button", { name: "Property" }));
      expect(fileTextOption()).not.toBeNull();
    });

    it("searches inside files from the File text row, from page 1, and keeps the phrase out of the URL", async () => {
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      api.list.mockReturnValue(emptyPage());
      renderLibrary("?page=3&sort=name&page_size=50");
      const box = typeFileText("handoff");
      // The panel has no Apply button: a complete row applies by itself after a short pause.
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ contentSearch: "handoff", page: 1 }));
      expect(window.location.search).toBe("?sort=name&page_size=50");
      closePanel(box);
      await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
      expect(fileChip()).toHaveTextContent(/File text\s*contains\s*handoff/);
      // The chip repeats the phrase, so PostHog neither captures nor replays it.
      expect(fileChip().closest(".ph-no-capture")).not.toBeNull();
      expect(screen.getByText("File text search looks in each skill's latest published version.")).toBeInTheDocument();
      removeChip("content_search");
      expect(fileChip()).toBeNull();
      expect(api.list.mock.lastCall[0]).not.toHaveProperty("contentSearch");
    });

    it("keeps the File text box out of session replay, and only that box", async () => {
      const blocked = "[data-sentry-block], .ph-no-capture";
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      const view = renderLibrary();
      const box = typeFileText("handoff");
      // The panel is portalled out of the page, so the box carries both
      // recorders' block marks itself.
      expect(box.closest("[data-sentry-block]")).not.toBeNull();
      expect(box.closest(".ph-no-capture")).not.toBeNull();
      // A Query token can hold the phrase, so the Query input carries both marks too.
      fireEvent.click(screen.getByRole("tab", { name: "Query" }));
      const queryInput = screen.getByRole("combobox");
      expect(queryInput.closest("[data-sentry-block]")).not.toBeNull();
      expect(queryInput.closest(".ph-no-capture")).not.toBeNull();
      view.unmount();
      // A frontmatter value is not file text; its box records as before.
      renderLibrary("?frontmatter_key=license&frontmatter_value=mit");
      fireEvent.click(filterButton());
      expect((await screen.findByDisplayValue("mit")).closest(blocked)).toBeNull();
    });

    it("records the Query input as before in a build without file search", () => {
      renderLibrary();
      fireEvent.click(filterButton());
      fireEvent.click(screen.getByRole("tab", { name: "Query" }));
      expect(screen.getByRole("combobox").closest("[data-sentry-block], .ph-no-capture")).toBeNull();
    });

    it("clears the file phrase with the chips row's Clear, with the other filters", async () => {
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      api.list.mockReturnValue(emptyPage());
      renderLibrary("?tag=support");
      fireEvent.click(filterButton());
      fireEvent.click(await screen.findByRole("button", { name: "Add filter" }));
      pickProperty("content_search");
      const box = screen.getByPlaceholderText("Enter text...");
      fireEvent.change(box, { target: { value: "handoff" } });
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ contentSearch: "handoff", tag: ["support"] }));
      closePanel(box);
      await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
      expect(fileChip()).not.toBeNull();
      fireEvent.click(document.querySelector('[data-filter-chips-action="clear"]'));
      expect(api.list.mock.lastCall[0]).not.toHaveProperty("contentSearch");
      expect(api.list.mock.lastCall[0]).toMatchObject({ tag: [] });
      expect(document.querySelector("[data-filter-chip-column]")).toBeNull();
    });

    it("sends no phrase shorter than 3 characters", async () => {
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      renderLibrary();
      const box = typeFileText("ab");
      // Longer than the panel's pause before a row applies.
      await act(() => new Promise((resolve) => setTimeout(resolve, 400)));
      expect(api.list.mock.lastCall[0]).not.toHaveProperty("contentSearch");
      expect(fileChip()).toBeNull();
      fireEvent.change(box, { target: { value: "abc" } });
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ contentSearch: "abc" }));
    });

    it("drops the file phrase when the workspace or user changes", async () => {
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      const view = renderLibrary();
      typeFileText("handoff");
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ contentSearch: "handoff" }));
      // Another scope remounts the library, and the phrase lived only in memory.
      api.scopeKey = "scope-b";
      view.rerender(libraryUi());
      expect(fileChip()).toBeNull();
      expect(api.list.mock.lastCall[0]).not.toHaveProperty("contentSearch");
    });

    it("opens the Filter panel from the file chip, with the phrase in its row", async () => {
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      renderLibrary();
      const box = typeFileText("handoff");
      await waitFor(() => expect(fileChip()).not.toBeNull());
      closePanel(box);
      await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
      fireEvent.click(fileChip());
      expect(filterButton()).toHaveAttribute("aria-expanded", "true");
      expect(await screen.findByDisplayValue("handoff")).toBeInTheDocument();
    });

    it("keeps the search box out of PostHog autocapture and replay with file search on or off", () => {
      const view = renderLibrary();
      expect(searchBox().closest(".ph-no-capture")).not.toBeNull();
      view.unmount();
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      renderLibrary();
      expect(searchBox().closest(".ph-no-capture")).not.toBeNull();
    });

    it("keeps the no-results title, which repeats the name search, out of PostHog with file search off", () => {
      api.list.mockReturnValue(emptyPage());
      renderLibrary("?search=missing");
      const title = screen.getByText('No skills match "missing"');
      expect(title.closest(".ph-no-capture")).not.toBeNull();
    });

    it("keeps the search box a name search while file search is on, never writing it to the URL", async () => {
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      renderLibrary();
      fireEvent.change(searchBox(), { target: { value: "handoff" } });
      fireEvent.keyDown(searchBox(), { key: "Enter" });
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ search: "handoff" }), { timeout: 2000 });
      expect(api.list.mock.lastCall[0]).not.toHaveProperty("contentSearch");
      expect(fileChip()).toBeNull();
      expect(url().has("search")).toBe(false);
      expect(window.location.search).not.toContain("handoff");
      expect(searchBox().closest(".ph-no-capture")).not.toBeNull();
    });
  });

  describe("Evidence filters in the panel", () => {
    afterEach(() => setSkillTracesOverride(null));
    const propertyOption = (id) => document.querySelector(`[data-filter-property-option="${id}"]`);

    it("filters by a failed latest test from the panel, from page 1", async () => {
      renderLibrary("?page=2");
      fireEvent.click(filterButton());
      pickProperty("latest_test");
      pickValue("latest_test", "failed");
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ latestTestFailed: true, page: 1 }));
      expect(url().get("latest_test_failed")).toBe("true");
      expect(chip("latest_test")).toHaveTextContent(/Latest test\s*=\s*Failed/);
    });

    it("names the evidence values in Query tokens as the chips do", () => {
      setSkillTracesOverride(true);
      renderLibrary("?latest_test_failed=true&regressed_after_last_label_move=true");
      openQueryTab();
      const tokenText = queryTokens().map((token) => token.textContent);
      expect(tokenText.some((text) => /^Latest test .* Failed$/.test(text))).toBe(true);
      expect(tokenText.some((text) => /^Last production change .* Made it worse$/.test(text))).toBe(true);
      // Never the raw values ("is failed", "is worse").
      for (const text of tokenText) expect(text).not.toMatch(/ is (failed|worse)$/);
    });

    it("reads a regression link as production made worse, with no label chip", () => {
      setSkillTracesOverride(true);
      renderLibrary("?regressed_after_last_label_move=true");
      expect(api.list.mock.lastCall[0]).toMatchObject({ label: ["production"], regressedAfterLastLabelMove: true });
      // The regression chip stands in for the production label it brings with it.
      expect(chip("last_production_change")).toHaveTextContent(/Last production change\s*=\s*Made it worse/);
      expect(chip("label")).toBeNull();
    });

    it("never sends a regression beside several labels, which the server refuses: the labels stand", () => {
      setSkillTracesOverride(true);
      renderLibrary("?regressed_after_last_label_move=true&label=production&label=staging");
      const request = api.list.mock.lastCall[0];
      expect(request).toMatchObject({ label: ["production", "staging"] });
      expect(request).not.toHaveProperty("regressedAfterLastLabelMove");
      expect(chip("last_production_change")).toBeNull();
      expect(chip("label")).toHaveTextContent(/Label\s*is one of\s*production, staging/);
    });

    it("drops the regression row once the Label row holds a second label, and says so", async () => {
      const note = "Last production change was left off: it needs Label to be production alone.";
      setSkillTracesOverride(true);
      renderLibrary("?regressed_after_last_label_move=true");
      fireEvent.click(chip("last_production_change"));
      fireEvent.click(await screen.findByRole("button", { name: "Add filter" }));
      pickProperty("label");
      // production alone keeps the regression; production and staging do not.
      pickValue("label", "production");
      await waitFor(() => expect(url().getAll("label")).toEqual(["production"]));
      expect(url().get("regressed_after_last_label_move")).toBe("true");
      expect(screen.queryByText(note)).toBeNull();
      fireEvent.click(document.querySelector('[data-filter-value-option="staging"]'));
      await waitFor(() => expect(url().getAll("label")).toEqual(["production", "staging"]));
      expect(url().get("regressed_after_last_label_move")).toBeNull();
      expect(api.list.mock.lastCall[0]).not.toHaveProperty("regressedAfterLastLabelMove");
      // The row is still in the panel, so the page says why it does not apply.
      expect(screen.getByText(note)).toHaveAttribute("role", "status");
      // production alone again: the regression applies and the note goes.
      fireEvent.click(document.querySelector('[data-filter-value-option="staging"]'));
      await waitFor(() => expect(url().get("regressed_after_last_label_move")).toBe("true"));
      expect(screen.queryByText(note)).toBeNull();
    });

    it("ends the regression note when a chip is removed", async () => {
      const note = "Last production change was left off: it needs Label to be production alone.";
      setSkillTracesOverride(true);
      renderLibrary("?regressed_after_last_label_move=true&tag=support");
      fireEvent.click(chip("last_production_change"));
      fireEvent.click(await screen.findByRole("button", { name: "Add filter" }));
      pickProperty("label");
      pickValue("label", "staging");
      await waitFor(() => expect(url().getAll("label")).toEqual(["staging"]));
      expect(screen.getByText(note)).toBeInTheDocument();
      closePanel(valueTrigger("label"));
      closePanel(valueTrigger("label"));
      await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
      // Still there once the panel is closed, until the filters change elsewhere.
      expect(screen.getByText(note)).toBeInTheDocument();
      removeChip("tag");
      expect(screen.queryByText(note)).toBeNull();
    });

    it("offers the load-based rows only while skill traces are on", () => {
      const loadRows = ["last_production_change", "not_loaded_days"];
      setSkillTracesOverride(false);
      const off = renderLibrary();
      fireEvent.click(filterButton());
      fireEvent.click(screen.getByRole("button", { name: "Property" }));
      for (const id of loadRows) expect(propertyOption(id)).toBeNull();
      off.unmount();
      setSkillTracesOverride(true);
      renderLibrary();
      fireEvent.click(filterButton());
      fireEvent.click(screen.getByRole("button", { name: "Property" }));
      for (const id of loadRows) expect(propertyOption(id)).not.toBeNull();
    });

    it("names a label from a link in a chip", () => {
      renderLibrary("?label=staging");
      expect(chip("label")).toHaveTextContent(/Label\s*=\s*staging/);
    });

    it("neither sends nor shows a link's load and regression params while skill traces are off", () => {
      setSkillTracesOverride(false);
      renderLibrary("?regressed_after_last_label_move=true&no_runtime_load_days=7");
      const request = api.list.mock.lastCall[0];
      expect(request).not.toHaveProperty("noRuntimeLoadDays");
      expect(request).not.toHaveProperty("regressedAfterLastLabelMove");
      // No chip, and no count or dot on Filter.
      expect(document.querySelector("[data-filter-chip-column]")).toBeNull();
      expect(filterButton()).toHaveAccessibleName("Filter");
      expect(filterDot()).toBeNull();
    });

    it.each([
      ["latest_test_failed=true", "No skill's latest test failed."],
      ["regressed_after_last_label_move=true&label=production", "No skill got worse after its last production change."],
      ["no_runtime_load_days=7", "Every skill fetched by an app that reports loads was loaded in the last 7 days."],
      ["no_runtime_load_days=14", "Every skill fetched by an app that reports loads was loaded in the last 14 days."],
    ])("says what an empty %s means", (link, title) => {
      setSkillTracesOverride(true);
      api.list.mockReturnValue(emptyPage());
      renderLibrary(`?${link}`);
      expect(screen.getByText(title)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: /Clear filters/i })).toBeInTheDocument();
    });

    it("waits on the skeleton, not an empty state, while an empty previous answer stands in", () => {
      setSkillTracesOverride(true);
      api.list.mockReturnValue({ ...emptyPage(), isFetching: true, isPlaceholderData: true });
      renderLibrary("?regressed_after_last_label_move=true&label=production");
      // That empty answer was for an earlier request, so nothing yet says this one is empty.
      expect(screen.queryByText("No skill got worse after its last production change.")).toBeNull();
      expect(screen.queryByRole("button", { name: /Clear filters/i })).toBeNull();
      expect(screen.getByLabelText("Loading")).toBeInTheDocument();
    });
  });

  describe("Used by in the panel", () => {
    it("asks for agents only once the panel opens", () => {
      renderLibrary();
      expect(api.agents).toHaveBeenLastCalledWith("", false);
      fireEvent.click(filterButton());
      expect(api.agents).toHaveBeenLastCalledWith("", true);
    });

    it("sends an agent picked in the panel from page 1 and names it in a chip that opens the panel", async () => {
      renderLibrary("?page=2");
      fireEvent.click(filterButton());
      pickProperty("used_by_agent_id");
      pickValue("used_by_agent_id", AGENT_ID);
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ usedByAgentId: AGENT_ID, page: 1 }));
      expect(url().get("used_by_agent_id")).toBe(AGENT_ID);
      // The first Escape closes the value list, the second the panel.
      closePanel(valueTrigger("used_by_agent_id"));
      closePanel(valueTrigger("used_by_agent_id"));
      await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
      expect(chip("used_by_agent_id")).toHaveTextContent(/Used by\s*=\s*Reader/);
      fireEvent.click(chip("used_by_agent_id"));
      expect(filterButton()).toHaveAttribute("aria-expanded", "true");
      await waitFor(() => expect(valueTrigger("used_by_agent_id")).not.toBeNull());
      closePanel(valueTrigger("used_by_agent_id"));
      await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
      removeChip("used_by_agent_id");
      expect(api.list.mock.lastCall[0]).not.toHaveProperty("usedByAgentId");
    });

    it("searches agents on the server from the value list, so an agent past the first page can be picked", async () => {
      const opsAgent = { id: "11111111-2222-4333-8444-555555555555", name: "Ops agent" };
      const OPS = [opsAgent];
      // The first page of agents leaves the ops agent out; a search finds it.
      api.agents.mockImplementation((search, open) => ({
        data: open ? (search === "ops" ? OPS : AGENTS) : undefined,
        isFetching: false,
        isError: false,
      }));
      renderLibrary("?page=2");
      fireEvent.click(filterButton());
      pickProperty("used_by_agent_id");
      fireEvent.click(valueTrigger("used_by_agent_id"));
      expect(document.querySelector(`[data-filter-value-option="${opsAgent.id}"]`)).toBeNull();
      fireEvent.change(screen.getByPlaceholderText("Search values..."), { target: { value: "ops" } });
      // One request per pause in typing, with the typed name.
      await waitFor(() => expect(api.agents).toHaveBeenLastCalledWith("ops", true), { timeout: 2000 });
      fireEvent.click(document.querySelector(`[data-filter-value-option="${opsAgent.id}"]`));
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ usedByAgentId: opsAgent.id, page: 1 }));
      closePanel(valueTrigger("used_by_agent_id"));
      closePanel(valueTrigger("used_by_agent_id"));
      await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
      // The search ends with the panel, and the chip keeps the agent's name.
      expect(api.agents).toHaveBeenLastCalledWith("", true);
      expect(chip("used_by_agent_id")).toHaveTextContent(/Used by\s*=\s*Ops agent/);
    });

    it("says while agents load, when none match and when they can't load", async () => {
      const NONE = [];
      api.agents.mockImplementation((search, open) => ({
        data: open ? (search ? NONE : AGENTS) : undefined,
        isFetching: false,
        isError: false,
      }));
      const view = renderLibrary();
      fireEvent.click(filterButton());
      pickProperty("used_by_agent_id");
      fireEvent.click(valueTrigger("used_by_agent_id"));
      fireEvent.change(screen.getByPlaceholderText("Search values..."), { target: { value: "zzz" } });
      const valueList = () => document.querySelector("[data-filter-value-options-list]");
      await waitFor(() => expect(valueList()).toHaveTextContent("No matching agents"), { timeout: 2000 });
      // Never "enter an exact value": the row takes only a listed agent.
      expect(valueList()).not.toHaveTextContent(/exact value/);
      expect(valueTrigger("used_by_agent_id")).not.toHaveTextContent(/exact value/);
      view.unmount();
      api.agents.mockImplementation((_search, open) => ({ data: undefined, isFetching: open, isError: false }));
      const loading = renderLibrary();
      fireEvent.click(filterButton());
      pickProperty("used_by_agent_id");
      expect(valueTrigger("used_by_agent_id")).toHaveTextContent("Loading...");
      fireEvent.click(valueTrigger("used_by_agent_id"));
      expect(screen.getByText("Loading values…")).toBeInTheDocument();
      loading.unmount();
      const refetch = vi.fn();
      api.agents.mockImplementation((_search, open) => ({ data: undefined, isFetching: false, isError: open, refetch }));
      renderLibrary();
      fireEvent.click(filterButton());
      pickProperty("used_by_agent_id");
      expect(valueTrigger("used_by_agent_id")).toHaveTextContent("Couldn't load agents.");
      // The list says so with the read message and Retry of Tracing's value lists.
      fireEvent.click(valueTrigger("used_by_agent_id"));
      const errorList = document.querySelector("[data-filter-value-options-list]");
      expect(errorList).toHaveTextContent("Suggestions are temporarily unavailable. Retry.");
      // The row takes only a listed agent, so the message asks for no exact value.
      expect(errorList).not.toHaveTextContent(/exact value/);
      fireEvent.click(within(errorList).getByRole("button", { name: "Retry" }));
      expect(refetch).toHaveBeenCalled();
    });

    // Used by, then "is", in the Query tab.
    const toUsedByValue = async (nextPlaceholder) => {
      openQueryTab();
      await queryStep("Used by", "pick operator...");
      return queryStep("is", nextPlaceholder);
    };

    it("takes no typed agent in the Query tab while none are listed, and says why under the input", async () => {
      const NONE = [];
      api.agents.mockImplementation((_search, open) => ({ data: open ? NONE : undefined, isFetching: false, isError: false }));
      renderLibrary();
      const input = await toUsedByValue("pick value...");
      fireEvent.change(input, { target: { value: "Reader" } });
      fireEvent.keyDown(input, { key: "Enter" });
      // No token, so nothing reaches the URL or the request.
      expect(queryTokens()).toHaveLength(0);
      expect(input).toHaveValue("Reader");
      expect(queryValueStatus()).toHaveTextContent("No agents yet");
      expect(url().get("used_by_agent_id")).toBeNull();
      expect(api.list.mock.lastCall[0]).not.toHaveProperty("usedByAgentId");
    });

    it("says while agents load or can't load under the Query input, with Retry", async () => {
      api.agents.mockImplementation((_search, open) => ({ data: undefined, isFetching: open, isError: false }));
      const loading = renderLibrary();
      await toUsedByValue("loading values...");
      expect(queryValueStatus()).toHaveTextContent("Loading values…");
      loading.unmount();
      const refetch = vi.fn();
      api.agents.mockImplementation((_search, open) => ({ data: undefined, isFetching: false, isError: open, refetch }));
      renderLibrary();
      await toUsedByValue("pick value...");
      expect(queryValueStatus()).toHaveTextContent("Suggestions are temporarily unavailable. Retry.");
      expect(queryValueStatus()).not.toHaveTextContent(/exact value/);
      fireEvent.click(within(queryValueStatus()).getByRole("button", { name: "Retry" }));
      expect(refetch).toHaveBeenCalled();
    });

    it("edits a Used by Query token by the agent's name, never its id", () => {
      renderLibrary(`?used_by_agent_id=${AGENT_ID}`);
      openQueryTab();
      const token = queryTokens().find((item) => item.textContent.startsWith("Used by"));
      expect(token).toHaveTextContent(/Reader$/);
      fireEvent.click(token);
      expect(screen.getByRole("combobox")).toHaveValue("Reader");
      expect(screen.getByRole("combobox")).not.toHaveValue(AGENT_ID);
    });

    it("shows the loader on the first load only, keeping the agents on screen while they load again", () => {
      api.agents.mockImplementation((_search, open) => ({ data: open ? AGENTS : undefined, isFetching: open, isError: false }));
      renderLibrary();
      fireEvent.click(filterButton());
      pickProperty("used_by_agent_id");
      fireEvent.click(valueTrigger("used_by_agent_id"));
      expect(screen.queryByText("Loading values…")).toBeNull();
      expect(document.querySelector(`[data-filter-value-option="${AGENT_ID}"]`)).not.toBeNull();
    });

    it("says a workspace has no agents yet before anything is searched, with a linked agent listed under the words", async () => {
      const NONE = [];
      api.agents.mockImplementation((_search, open) => ({ data: open ? NONE : undefined, isFetching: false, isError: false }));
      const empty = renderLibrary();
      fireEvent.click(filterButton());
      pickProperty("used_by_agent_id");
      expect(valueTrigger("used_by_agent_id")).toHaveTextContent("No agents yet");
      empty.unmount();
      // A link's agent is still listed, and picked, under the words.
      renderLibrary(`?used_by_agent_id=${AGENT_ID}`);
      fireEvent.click(filterButton());
      await waitFor(() => expect(valueTrigger("used_by_agent_id")).not.toBeNull());
      fireEvent.click(valueTrigger("used_by_agent_id"));
      const valueList = document.querySelector("[data-filter-value-options-list]");
      expect(valueList).toHaveTextContent("No agents yet");
      expect(document.querySelector(`[data-filter-value-option="${AGENT_ID}"]`)).toHaveAttribute("aria-checked", "true");
    });

    it("lists only what a search found, and keeps the linked agent's name on its row", async () => {
      const NONE = [];
      api.agents.mockImplementation((search, open) => ({ data: open ? (search ? NONE : AGENTS) : undefined, isFetching: false, isError: false }));
      renderLibrary(`?used_by_agent_id=${AGENT_ID}`);
      fireEvent.click(filterButton());
      await waitFor(() => expect(valueTrigger("used_by_agent_id")).toHaveTextContent("Reader"));
      fireEvent.click(valueTrigger("used_by_agent_id"));
      fireEvent.change(screen.getByPlaceholderText("Search values..."), { target: { value: "zzz" } });
      const valueList = () => document.querySelector("[data-filter-value-options-list]");
      await waitFor(() => expect(valueList()).toHaveTextContent("No matching agents"), { timeout: 2000 });
      // The picked agent does not match the search, so it is not listed...
      expect(document.querySelector(`[data-filter-value-option="${AGENT_ID}"]`)).toBeNull();
      // ...and its row still reads by name, not by id.
      expect(valueTrigger("used_by_agent_id")).toHaveTextContent("Reader");
      expect(valueTrigger("used_by_agent_id")).not.toHaveTextContent(AGENT_ID);
    });

    it("names a linked agent once the agents load", () => {
      renderLibrary(`?used_by_agent_id=${AGENT_ID}`);
      expect(api.list.mock.lastCall[0]).toMatchObject({ usedByAgentId: AGENT_ID });
      expect(api.agents).toHaveBeenLastCalledWith("", true);
      expect(chip("used_by_agent_id")).toHaveTextContent(/Used by\s*=\s*Reader/);
    });

    it("names a linked agent by the start of its id until the agents load", () => {
      api.agents.mockReturnValue({ data: undefined, isFetching: true, isError: false });
      renderLibrary(`?used_by_agent_id=${AGENT_ID}`);
      expect(chip("used_by_agent_id")).toHaveTextContent(/Used by\s*=\s*Agent 00000000/);
    });

    it("says an agent alone uses no skills yet", () => {
      api.list.mockReturnValue(emptyPage());
      renderLibrary(`?used_by_agent_id=${AGENT_ID}`);
      expect(screen.getByText("Reader doesn't use any skills yet.")).toBeInTheDocument();
    });

    it("does not send a malformed agent id", () => {
      renderLibrary("?used_by_agent_id=not-an-id");
      expect(api.list.mock.lastCall[0]).not.toHaveProperty("usedByAgentId");
      expect(chip("used_by_agent_id")).toBeNull();
    });
  });

  describe("file matches and unsearched files", () => {
    afterEach(() => vi.unstubAllGlobals());
    // The library over a single list answer.
    const showAnswer = (data, search = "") => {
      api.list.mockReturnValue(listResult(data));
      return renderLibrary(search);
    };

    it.each([false, true])("renders a content match as text and says when it is not the production version (mobile=%s)", (mobile) => {
      if (mobile) phoneScreen();
      showAnswer({
        count: 2,
        results: [
          { ...skill, contentMatches: [{ path: "guide.md", version: 2, snippet: "<b>handoff</b>" }] },
          { ...skill, id: "skill-2", name: "shift-notes", contentMatches: [{ path: "SKILL.md", version: 3, snippet: "owner: handoff-team" }] },
        ],
      });
      // Production serves v2, so only the v3 match is called newer. Markup in a snippet stays plain text.
      const served = screen.getByText("guide.md (v2): <b>handoff</b>");
      const newer = screen.getByText("SKILL.md (v3 · latest, not in production yet): owner: handoff-team");
      // File contents stay out of PostHog autocapture and replay.
      for (const line of [served, newer]) expect(line).toHaveClass("ph-no-capture");
    });

    it("says how many skills' files went unsearched, above the empty result it can explain", () => {
      showAnswer({ results: [], count: 0, contentSearchWithheld: 2 }, "?tag=support");
      const unsearched = screen.getByText("Files in 2 skills weren't searched.");
      expect(unsearched).toHaveAttribute("role", "status");
      const noMatches = screen.getByText("No skills match your filters");
      expect(unsearched.compareDocumentPosition(noMatches)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
    });

    it("counts one unsearched skill in the singular", () => {
      showAnswer({ contentSearchWithheld: 1 });
      expect(screen.getByText("Files in 1 skill weren't searched.")).toBeInTheDocument();
    });

    it.each([[0], [undefined]])("shows no unsearched-files notice when the count is %s", (count) => {
      showAnswer({ contentSearchWithheld: count });
      expect(screen.queryByText(/weren't searched/)).toBeNull();
    });
  });

  it.each([
    ["content_search_too_large", "Too many skills to search inside files.", "Pick an agent or add a filter, then search again."],
    ["runtime_read_too_large", "Too many skills to check at once.", "Pick an agent or add a filter, then try again."],
    ["runtime_read_budget_exceeded", "Too many skills to check at once.", "Pick an agent or add a filter, then try again."],
  ])("asks to narrow a request the API calls too broad (%s)", (code, title, detail) => {
    api.list.mockReturnValue({ ...listResult(), isError: true, error: { code, statusCode: 503 } });
    renderLibrary();
    expect(screen.getByText(title)).toBeInTheDocument();
    expect(screen.getByText(detail)).toBeInTheDocument();
    // The API would refuse the same request again, so there is no Retry.
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    for (const text of ["Couldn't load skills.", "No skills match your filters"]) expect(screen.queryByText(text)).toBeNull();
    expect(screen.queryByText(/weren't searched/)).toBeNull();
  });

  it("keeps the rows on screen, dimmed, while the next request loads", () => {
    // The first page's answer stands in while the second page loads.
    api.list.mockReturnValue({ ...listResult({ count: 30, totalPages: 2 }), isFetching: true, isPlaceholderData: true });
    renderLibrary("?page=2");
    expect(screen.getByRole("link", { name: "support-policy" })).toBeInTheDocument();
    expect(screen.getByLabelText("Loading")).toBeInTheDocument();
    expect(screen.queryByText("Updating…")).toBeNull();
    // An answer for another page can't show that this page is gone.
    expect(screen.queryByText("This page is no longer available")).toBeNull();
  });

  it("sends Owner is not null from the panel as is_set, with no value", async () => {
    renderLibrary("?frontmatter_key=metadata.owner&frontmatter_value=old&keep=yes");
    fireEvent.click(filterButton());
    const ownerRow = (await screen.findByDisplayValue("old")).closest(".MuiStack-root");
    expect(within(ownerRow).getByText("Owner (metadata.owner)")).toBeInTheDocument();
    fireEvent.mouseDown(within(ownerRow).getByRole("combobox"));
    fireEvent.click(screen.getByRole("option", { name: "is not null" }));
    // A presence check takes no value, so the row loses its text box.
    expect(within(ownerRow).queryByPlaceholderText("Enter text...")).toBeNull();
    await waitFor(() => expect(url().get("frontmatter_op")).toBe("is_set"));
    expect(url().get("frontmatter_key")).toBe("metadata.owner");
    expect(url().get("frontmatter_value")).toBeNull();
    expect(url().get("keep")).toBe("yes");
    const request = api.list.mock.lastCall[0];
    expect(request).toMatchObject({ frontmatterKey: "metadata.owner", frontmatterOp: "is_set" });
    expect(request).not.toHaveProperty("frontmatterValue");
    // Chips are read back from the URL, so this one names what was sent. The
    // URL changes before the transition that re-renders the strip commits.
    await waitFor(() => expect(chip("fm:metadata.owner")).toHaveTextContent(/Owner\s*is not null/));
  });

  describe("the property picker's categories", () => {
    afterEach(() => {
      setSkillTracesOverride(null);
      vi.unstubAllEnvs();
    });
    // A sidebar entry's count, labelled as Tracing labels it; its parent is the entry itself.
    const propertyCount = (category) => screen.getByLabelText(`${category} property count`);
    const listed = () => [...document.querySelectorAll("[data-filter-property-option]")].map((option) => option.getAttribute("data-filter-property-option"));

    it("sorts the properties into Tracing's category sidebar, with a count for each", () => {
      setSkillTracesOverride(true);
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      renderLibrary();
      // This screen names the categories and gives each a Solar icon.
      expect(panelProps.last.categoryLabels).toEqual({ skill: "Skill", frontmatter: "Frontmatter", evidence: "Evidence", files: "Files" });
      expect(Object.keys(panelProps.last.categoryIcons)).toEqual(["skill", "frontmatter", "evidence", "files"]);
      for (const icon of Object.values(panelProps.last.categoryIcons)) expect(icon).toMatch(/^solar:[a-z0-9-]+-linear$/);
      fireEvent.click(filterButton());
      fireEvent.click(screen.getByRole("button", { name: "Property" }));
      expect(["All", "Skill", "Frontmatter", "Evidence", "Files"].map((category) => propertyCount(category).textContent)).toEqual(["11", "3", "4", "3", "1"]);
      // Each property names its category, as Tracing's rows do.
      expect(document.querySelector('[data-filter-property-option="used_by_agent_id"]')).toHaveAttribute("data-filter-property-category", "skill");
      expect(document.querySelector('[data-filter-property-option="fm:license"]')).toHaveAttribute("data-filter-property-category", "frontmatter");
      // A category lists its own properties only.
      fireEvent.click(propertyCount("Evidence").parentElement);
      expect(listed()).toEqual(["latest_test", "last_production_change", "not_loaded_days"]);
      fireEvent.click(propertyCount("Files").parentElement);
      expect(listed()).toEqual(["content_search"]);
      fireEvent.click(propertyCount("All").parentElement);
      expect(listed()).toHaveLength(11);
    });
  });

  describe("Ask AI in the panel", () => {
    afterEach(() => vi.unstubAllEnvs());
    // One answer row as the backend's field-list mode returns it.
    const answer = (field, value) => ({ field, operator: "is", value });

    it("turns a sentence into the tag and latest-test filters, from page 1, with the panel's own fields", async () => {
      ai.parse.mockResolvedValue([answer("tag", "billing"), answer("latest_test", "failed")]);
      renderLibrary("?page=2&keep=yes");
      fireEvent.click(filterButton());
      askAi("skills tagged billing whose latest test failed");
      await waitFor(() => expect(url().get("tag")).toBe("billing"));
      expect(url().get("latest_test_failed")).toBe("true");
      expect(url().get("keep")).toBe("yes");
      expect(url().get("page")).toBeNull();
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ tag: ["billing"], latestTestFailed: true, page: 1 }));
      // One request with the sentence alone: no trace project and no trace-value lookup.
      expect(ai.parse).toHaveBeenCalledTimes(1);
      expect(ai.parse.mock.lastCall[0]).toBe("skills tagged billing whose latest test failed");
      expect(ai.parse.mock.lastCall[1]?.smart).toBeFalsy();
      // The Tag row's suggestions are only this page's tags, so Ask AI may name any tag.
      expect(aiField("tag")).not.toHaveProperty("choices");
      // The answer applies like any panel change, and the panel closes on it.
      await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
      expect(chip("tag")).toHaveTextContent(/Tag\s*=\s*billing/);
      expect(chip("latest_test")).toHaveTextContent(/Latest test\s*=\s*Failed/);
    });

    it("finds an agent named in the sentence through the listed agents' ids", async () => {
      ai.parse.mockResolvedValue([answer("used_by_agent_id", AGENT_ID)]);
      renderLibrary();
      fireEvent.click(filterButton());
      // The listed agents go to Ask AI as their ids, each with its name, so a
      // name comes back as the id the list API takes.
      expect(aiField("used_by_agent_id").choices).toContain(AGENT_ID);
      expect(aiField("used_by_agent_id").choice_labels).toMatchObject({ [AGENT_ID]: "Reader" });
      askAi("skills the Reader agent uses");
      await waitFor(() => expect(url().get("used_by_agent_id")).toBe(AGENT_ID));
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ usedByAgentId: AGENT_ID, page: 1 }));
      await waitFor(() => expect(chip("used_by_agent_id")).toHaveTextContent(/Used by\s*=\s*Reader/));
    });

    it("keeps every label of an answer that names several, on the one Label row", async () => {
      ai.parse.mockResolvedValue([{ field: "label", operator: "is", value: ["production", "staging"] }]);
      renderLibrary();
      fireEvent.click(filterButton());
      // Label offers its fixed values and the list operator.
      expect(aiField("label")).toMatchObject({ operators: ["in"], choices: ["production", "staging"] });
      askAi("skills in production or staging");
      await waitFor(() => expect(url().getAll("label")).toEqual(["production", "staging"]));
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ label: ["production", "staging"], page: 1 }));
      await waitFor(() => expect(chip("label")).toHaveTextContent(/Label\s*is one of\s*production, staging/));
    });

    it("keeps every tag of an answer that names several while the page has no tags to suggest", async () => {
      api.list.mockReturnValue(listResult({ results: [{ ...skill, tags: [] }] }));
      ai.parse.mockResolvedValue([{ field: "tag", operator: "is", value: ["billing", "support"] }]);
      renderLibrary();
      fireEvent.click(filterButton());
      askAi("skills tagged billing or support");
      await waitFor(() => expect(url().getAll("tag")).toEqual(["billing", "support"]));
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ tag: ["billing", "support"], page: 1 }));
      // Nothing was left out, so the panel closes on the answer.
      expect(screen.queryByText(/only billing was added/)).toBeNull();
      await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
      expect(chip("tag")).toHaveTextContent(/Tag\s*is one of\s*billing, support/);
    });

    it("never describes the File text row to Ask AI", () => {
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      renderLibrary();
      // Its phrase can quote private file text.
      expect(aiField("tag")).toBeDefined();
      expect(aiField("content_search")).toBeUndefined();
    });
  });

  describe("Save on the chips row", () => {
    afterEach(() => {
      setSkillTracesOverride(null);
      vi.unstubAllEnvs();
    });
    // Saved per screen and per organization, workspace and user (the scope key).
    const KEY = savedFiltersKey("scope-a");
    const saved = () => JSON.parse(window.localStorage.getItem(KEY));
    const saveButton = () => screen.getByRole("button", { name: "Save", hidden: true });
    // Lets a restore that was going to happen write the URL before a test says it did not.
    const settle = () => act(async () => {});

    it("saves the filters, hides the chips until they change, and starts a link with no filters from them", async () => {
      const first = renderLibrary(`?search=policy&tag=support&used_by_agent_id=${AGENT_ID}&sort=name&page=2`);
      fireEvent.click(saveButton());
      expect(enqueueSnackbar).toHaveBeenCalledWith("Filters saved", { variant: "success" });
      // Only the filter params: never the search box, the sort or the page.
      expect(saved()).toEqual({ tag: ["support"], used_by_agent_id: AGENT_ID });
      // As on Tracing the chips row hides, and the pill still marks the filters.
      await waitFor(() => expect(chip("tag")).toBeNull());
      expect(filterButton()).toHaveAccessibleName("Filter, 2 active");
      // The hidden row took the focused Save with it, so the Filter pill has the focus.
      expect(filterButton()).toHaveFocus();
      expect(url().get("tag")).toBe("support");
      first.unmount();
      // A link that names no filter starts from the saved ones and keeps its own params.
      renderLibrary("?search=refund&keep=yes&page=3");
      await waitFor(() => expect(url().get("tag")).toBe("support"));
      expect(url().get("used_by_agent_id")).toBe(AGENT_ID);
      expect(url().has("search")).toBe(false);
      expect(searchBox()).toHaveValue("refund");
      expect(url().get("keep")).toBe("yes");
      // Like any filter change, from page 1.
      expect(url().get("page")).toBeNull();
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ tag: ["support"], usedByAgentId: AGENT_ID, search: "refund", page: 1 }));
      expect(chip("tag")).toBeNull();
      expect(filterButton()).toHaveAccessibleName("Filter, 2 active");
      // Their first change brings the chips row back.
      fireEvent.click(filterButton());
      fireEvent.click(await screen.findByRole("button", { name: "Add filter" }));
      pickProperty("label");
      pickValue("label", "staging");
      await waitFor(() => expect(url().get("label")).toBe("staging"));
      await waitFor(() => expect(chip("label")).toHaveTextContent(/Label\s*=\s*staging/));
      expect(chip("tag")).not.toBeNull();
    });

    it("never replaces a link's own filters, and the chips row's Clear forgets the saved ones", () => {
      window.localStorage.setItem(KEY, JSON.stringify({ tag: "support" }));
      const view = renderLibrary("?label=staging");
      expect(url().get("tag")).toBeNull();
      expect(api.list.mock.lastCall[0]).toMatchObject({ tag: [], label: ["staging"] });
      expect(chip("label")).not.toBeNull();
      fireEvent.click(document.querySelector('[data-filter-chips-action="clear"]'));
      expect(window.localStorage.getItem(KEY)).toBeNull();
      view.unmount();
      renderLibrary("?keep=yes");
      expect(url().get("tag")).toBeNull();
      expect(api.list.mock.lastCall[0]).toMatchObject({ tag: [], label: [] });
    });

    it("saves two tags and two labels as lists, and starts a link with no filters from all of them", async () => {
      const first = renderLibrary("?tag=support&tag=finance&label=production&label=staging");
      fireEvent.click(saveButton());
      expect(saved()).toEqual({ tag: ["support", "finance"], label: ["production", "staging"] });
      await waitFor(() => expect(chip("tag")).toBeNull());
      first.unmount();
      renderLibrary("?keep=yes");
      // Each value goes back to the URL as a key of its own, as in the link that was saved.
      await waitFor(() => expect(url().getAll("tag")).toEqual(["support", "finance"]));
      expect(url().getAll("label")).toEqual(["production", "staging"]);
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ tag: ["support", "finance"], label: ["production", "staging"], page: 1 }));
      // They are the saved filters, so the chips row stays hidden.
      expect(chip("tag")).toBeNull();
      expect(filterButton()).toHaveAccessibleName("Filter, 2 active");
    });

    it("starts from a tag saved before tags took lists", async () => {
      window.localStorage.setItem(KEY, JSON.stringify({ tag: "support", label: "staging" }));
      renderLibrary("?keep=yes");
      await waitFor(() => expect(url().getAll("tag")).toEqual(["support"]));
      expect(url().getAll("label")).toEqual(["staging"]);
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ tag: ["support"], label: ["staging"] }));
      expect(chip("tag")).toBeNull();
    });

    it("forgets the saved filters with the empty list's Clear filters, since the chips row is hidden", async () => {
      window.localStorage.setItem(KEY, JSON.stringify({ tag: "missing" }));
      api.list.mockReturnValue(emptyPage());
      renderLibrary();
      await waitFor(() => expect(url().get("tag")).toBe("missing"));
      expect(chip("tag")).toBeNull();
      fireEvent.click(screen.getByRole("button", { name: /Clear filters/i }));
      expect(window.localStorage.getItem(KEY)).toBeNull();
      expect(url().get("tag")).toBeNull();
    });

    it("keeps the saved filters to the organization, workspace and user that saved them", () => {
      const view = renderLibrary("?tag=support");
      fireEvent.click(saveButton());
      expect(saved()).toEqual({ tag: ["support"] });
      view.unmount();
      api.scopeKey = "scope-b";
      renderLibrary("?keep=yes");
      expect(url().get("tag")).toBeNull();
      expect(api.list.mock.lastCall[0]).toMatchObject({ tag: [] });
    });

    it("keeps nothing for a scope with no signed-in user", async () => {
      // The key such a scope would have, were it given one.
      const nobody = '["org-a","workspace-a",null]';
      window.localStorage.setItem(`skills.library.filters:${nobody}`, JSON.stringify({ tag: "support" }));
      api.scopeKey = nobody;
      const view = renderLibrary("?keep=yes");
      await settle();
      expect(url().get("tag")).toBeNull();
      view.unmount();
      // A link's filters still show their chips, with no Save to store them for no one.
      renderLibrary("?tag=billing");
      expect(chip("tag")).not.toBeNull();
      expect(screen.queryByRole("button", { name: "Save", hidden: true })).toBeNull();
    });

    it("neither restores nor saves until the Skills scope names its user", async () => {
      window.localStorage.setItem(KEY, JSON.stringify({ tag: "support" }));
      api.scopeReady = false;
      const view = renderLibrary("?keep=yes");
      await settle();
      expect(url().get("tag")).toBeNull();
      view.unmount();
      renderLibrary("?tag=billing");
      expect(chip("tag")).not.toBeNull();
      expect(screen.queryByRole("button", { name: "Save", hidden: true })).toBeNull();
      expect(saved()).toEqual({ tag: "support" });
    });

    it("forgets the saved filters when the panel's Clear all empties it, so the next visit starts with none", async () => {
      const view = renderLibrary("?tag=support");
      fireEvent.click(saveButton());
      expect(saved()).toEqual({ tag: ["support"] });
      await waitFor(() => expect(chip("tag")).toBeNull());
      // The chips row is hidden, so the panel's own Clear all is the way to clear them.
      fireEvent.click(filterButton());
      fireEvent.click(document.querySelector('[data-filter-panel-action="clear"]'));
      expect(window.localStorage.getItem(KEY)).toBeNull();
      await waitFor(() => expect(url().get("tag")).toBeNull());
      view.unmount();
      renderLibrary("?keep=yes");
      await settle();
      expect(url().get("tag")).toBeNull();
      expect(api.list.mock.lastCall[0]).toMatchObject({ tag: [] });
      expect(window.localStorage.getItem(KEY)).toBeNull();
    });

    it("restores every saved filter while skill traces are off, and applies the one that needs them once they are on", async () => {
      setSkillTracesOverride(false);
      window.localStorage.setItem(KEY, JSON.stringify({ tag: "billing", no_runtime_load_days: "7" }));
      renderLibrary("?keep=yes");
      // Both go to the URL, as a link's would; with the flag off only the tag applies.
      await waitFor(() => expect(url().get("tag")).toBe("billing"));
      expect(url().get("no_runtime_load_days")).toBe("7");
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ tag: ["billing"], page: 1 }));
      expect(api.list.mock.lastCall[0]).not.toHaveProperty("noRuntimeLoadDays");
      expect(filterButton()).toHaveAccessibleName("Filter, 1 active");
      // The flag turns on later, as PostHog's answer can: the day count applies, and nothing was lost.
      act(() => setSkillTracesOverride(true));
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ tag: ["billing"], noRuntimeLoadDays: 7 }));
      expect(filterButton()).toHaveAccessibleName("Filter, 2 active");
      // They are still the saved filters, so the chips row stays hidden, and the entry is as it was saved.
      expect(document.querySelector("[data-filter-chip-column]")).toBeNull();
      expect(saved()).toEqual({ tag: "billing", no_runtime_load_days: "7" });
    });

    it("restores a saved set of skill-traces filters alone, which apply once the flag is on", async () => {
      setSkillTracesOverride(false);
      window.localStorage.setItem(KEY, JSON.stringify({ regressed_after_last_label_move: "true" }));
      renderLibrary();
      await waitFor(() => expect(url().get("regressed_after_last_label_move")).toBe("true"));
      expect(api.list.mock.lastCall[0]).not.toHaveProperty("regressedAfterLastLabelMove");
      act(() => setSkillTracesOverride(true));
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ label: ["production"], regressedAfterLastLabelMove: true }));
      expect(document.querySelector("[data-filter-chip-column]")).toBeNull();
    });

    it("stores no file phrase, and offers no Save for a phrase alone", async () => {
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      const view = renderLibrary("?tag=support");
      fireEvent.click(filterButton());
      fireEvent.click(await screen.findByRole("button", { name: "Add filter" }));
      pickProperty("content_search");
      const box = screen.getByPlaceholderText("Enter text...");
      fireEvent.change(box, { target: { value: "handoff" } });
      await waitFor(() => expect(api.list.mock.lastCall[0]).toMatchObject({ contentSearch: "handoff", tag: ["support"] }));
      closePanel(box);
      await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
      fireEvent.click(saveButton());
      expect(saved()).toEqual({ tag: ["support"] });
      expect(window.localStorage.getItem(KEY)).not.toContain("handoff");
      view.unmount();
      // A phrase is no filter param, so it alone leaves Save nothing to keep.
      window.localStorage.removeItem(KEY);
      renderLibrary("?keep=yes");
      fireEvent.click(filterButton());
      pickProperty("content_search");
      fireEvent.change(screen.getByPlaceholderText("Enter text..."), { target: { value: "handoff" } });
      await waitFor(() => expect(chip("content_search")).not.toBeNull());
      expect(screen.queryByRole("button", { name: "Save", hidden: true })).toBeNull();
    });

    it("says so, and keeps the chips row, when the browser won't store the filters", () => {
      renderLibrary("?tag=support");
      const setItem = vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
        throw new Error("QuotaExceededError");
      });
      try {
        fireEvent.click(saveButton());
        expect(enqueueSnackbar).toHaveBeenCalledWith("Couldn't save filters in this browser.", { variant: "error" });
        expect(enqueueSnackbar).not.toHaveBeenCalledWith("Filters saved", expect.anything());
        expect(chip("tag")).not.toBeNull();
      } finally {
        setItem.mockRestore();
      }
    });
  });
});

describe("New skill", () => {
  it.each([
    "Uppercase",
    "-leading",
    "trailing-",
    "double--dash",
    "has space",
    "under_score",
    "a".repeat(65),
  ])("rejects invalid name %s", (name) => {
    renderCreate();
    fillCreate(name);
    expect(screen.getByRole("button", { name: "Create skill" })).toBeDisabled();
    expect(screen.getByRole("textbox", { name: "Name" })).toHaveAttribute(
      "aria-invalid",
      "true",
    );
    expect(api.create).not.toHaveBeenCalled();
  });

  it("requires a description and submits a valid skill into the editor", async () => {
    const onClose = vi.fn();
    renderCreate(onClose);
    expect(screen.getByRole("button", { name: "Create skill" })).toBeDisabled();
    fillCreate("a".repeat(64));
    fireEvent.click(screen.getByRole("button", { name: "Create skill" }));
    await waitFor(() =>
      expect(window.location.pathname).toBe("/dashboard/skills/created-1/edit"),
    );
    expect(onClose).toHaveBeenCalledOnce();
    expect(screen.queryByText("Skill draft created")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Open editor" }),
    ).not.toBeInTheDocument();
    expect(api.create).toHaveBeenCalledWith({
      name: "a".repeat(64),
      description: "Use when reviewing a support request for a refund.",
      templateId: "blank",
    });
  });

  it("shows server name_taken and enables retry after editing the name", async () => {
    api.create.mockRejectedValueOnce({ code: "name_taken" });
    renderCreate();
    fillCreate();
    fireEvent.click(screen.getByRole("button", { name: "Create skill" }));
    expect(
      await screen.findByText(/This name is already taken/),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create skill" })).toBeDisabled();
    fireEvent.change(screen.getByRole("textbox", { name: "Name" }), {
      target: { value: "another-skill" },
    });
    expect(screen.getByRole("button", { name: "Create skill" })).toBeEnabled();
    expect(screen.getByRole("textbox", { name: "Description" })).toHaveValue(
      "Use when reviewing a support request for a refund.",
    );
  });

  it("preserves form input after a server failure", async () => {
    api.create.mockRejectedValueOnce({ code: "unavailable" });
    renderCreate();
    fillCreate();
    fireEvent.click(screen.getByRole("button", { name: "Create skill" }));
    expect(
      await screen.findByText(/Couldn't create this skill/),
    ).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Name" })).toHaveValue(
      "my-skill",
    );
  });
});

describe("Import skills", () => {
  it.each(["{Enter}", " "])(
    "opens the folder input exactly once with %s",
    async (key) => {
      const user = userEvent.setup();
      renderWithRouter(<ImportSkillsDialog open onClose={vi.fn()} />);
      const input = screen.getByLabelText("Choose skill folder");
      const click = vi.spyOn(input, "click").mockImplementation(() => {});
      screen
        .getByRole("button", { name: "Choose folder", exact: true })
        .focus();
      await user.keyboard(key);
      expect(click).toHaveBeenCalledOnce();
      click.mockRestore();
    },
  );

  it("preserves folder paths and uses files multipart parts for preview and import", async () => {
    await renderImport();
    const preview = api.preview.mock.calls[0][0];
    expect(preview.getAll("files")).toHaveLength(1);
    expect(preview.get("files").name).toBe("valid-skill/SKILL.md");
    expect(preview.has("files[]")).toBe(false);
    fireEvent.click(
      screen.getByRole("button", { name: "Import", exact: true }),
    );
    await screen.findByText(/1 created · 0 updated/);
    const submission = api.importSkills.mock.calls[0][0];
    expect(submission.get("files").name).toBe("valid-skill/SKILL.md");
    expect(JSON.parse(submission.get("selected"))).toEqual(["valid-skill"]);
    expect(JSON.parse(submission.get("labels"))).toEqual([]);
    expect(submission.get("acknowledge_warnings")).toBe("false");
    expect(screen.getByRole("button", { name: "Done" })).toBeInTheDocument();
  });

  it("does not select invalid or error-containing bundles", async () => {
    api.preview.mockResolvedValueOnce({
      bundles: [
        bundle("invalid-skill", "invalid"),
        bundle("error-skill", "new", 0, 1),
        bundle("valid-skill"),
      ],
      rejected: [],
      skipped: [],
    });
    await renderImport();
    expect(
      screen.getByRole("checkbox", { name: "Select invalid-skill" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("checkbox", { name: "Select invalid-skill" }),
    ).not.toBeChecked();
    expect(
      screen.getByRole("checkbox", { name: "Select error-skill" }),
    ).toBeDisabled();
    expect(
      screen.getByRole("checkbox", { name: "Select valid-skill" }),
    ).toBeChecked();
    fireEvent.click(
      screen.getByRole("button", { name: "Import", exact: true }),
    );
    await waitFor(() => expect(api.importSkills).toHaveBeenCalledOnce());
    expect(
      JSON.parse(api.importSkills.mock.calls[0][0].get("selected")),
    ).toEqual(["valid-skill"]);
  });

  it("blocks all-invalid imports", async () => {
    api.preview.mockResolvedValueOnce({
      bundles: [bundle("invalid-skill", "invalid", 0, 1)],
      rejected: [],
      skipped: [],
    });
    await renderImport();
    expect(
      screen.getByRole("button", { name: "Import", exact: true }),
    ).toBeDisabled();
  });

  it("requires warning acknowledgment only for selected bundles and resets it on selection changes", async () => {
    api.preview.mockResolvedValueOnce({
      bundles: [bundle("warning-skill", "changed", 1), bundle("valid-skill")],
      rejected: [],
      skipped: [],
    });
    await renderImport();
    expect(
      screen.getByRole("button", { name: "Import", exact: true }),
    ).toBeDisabled();
    fireEvent.click(
      screen.getByRole("checkbox", { name: /I reviewed the warnings/ }),
    );
    expect(
      screen.getByRole("button", { name: "Import", exact: true }),
    ).toBeEnabled();
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Select valid-skill" }),
    );
    expect(
      screen.getByRole("checkbox", { name: /I reviewed the warnings/ }),
    ).not.toBeChecked();
    expect(
      screen.getByRole("button", { name: "Import", exact: true }),
    ).toBeDisabled();
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Select warning-skill" }),
    );
    expect(
      screen.queryByRole("checkbox", { name: /I reviewed the warnings/ }),
    ).not.toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("checkbox", { name: "Select valid-skill" }),
    );
    expect(
      screen.getByRole("button", { name: "Import", exact: true }),
    ).toBeEnabled();
  });

  it("sends the chosen label and warnings acknowledgment with the reviewed selection", async () => {
    api.preview.mockResolvedValueOnce({
      bundles: [bundle("warning-skill", "changed", 1)],
      rejected: [],
      skipped: [],
    });
    await renderImport();
    fireEvent.mouseDown(
      screen.getByRole("combobox", { name: "Also label as" }),
    );
    fireEvent.click(screen.getByRole("option", { name: "Production" }));
    expect(
      screen.getByText(/This moves production to each imported version/),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("checkbox", { name: /I reviewed the warnings/ }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Import", exact: true }),
    );
    await waitFor(() => expect(api.importSkills).toHaveBeenCalledOnce());
    const form = api.importSkills.mock.calls[0][0];
    expect(form.get("labels")).toBe('["production"]');
    expect(form.get("acknowledge_warnings")).toBe("true");
  });

  it("invalidates the preview when a different folder is selected", async () => {
    await renderImport();
    chooseFolder();
    expect(
      screen.queryByRole("checkbox", { name: "Select valid-skill" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Preview import" }),
    ).toBeEnabled();
    expect(api.importSkills).not.toHaveBeenCalled();
  });

  it("reports preview errors and permits retry", async () => {
    api.preview.mockRejectedValueOnce({ code: "import_invalid" });
    renderWithRouter(<ImportSkillsDialog open onClose={vi.fn()} />);
    chooseFolder();
    fireEvent.click(screen.getByRole("button", { name: "Preview import" }));
    expect(
      await screen.findByText(/Couldn't preview these files/),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Preview import" }),
    ).toBeEnabled();
  });

  it("shows rejected and skipped entries, and reports partial import failures", async () => {
    api.preview.mockResolvedValueOnce({
      bundles: [bundle("valid-skill")],
      rejected: [
        { path: "nested.zip", reason: "Nested ZIPs are not supported." },
      ],
      skipped: [".DS_Store"],
    });
    api.importSkills.mockResolvedValueOnce({
      created: [],
      updated: [],
      unchanged: [],
      failed: [
        {
          key: "valid-skill",
          name: "valid-skill",
          code: "name_taken",
          message: "The skill changed. Preview it again.",
        },
      ],
    });
    await renderImport();
    expect(screen.getByText(/nested.zip: Nested ZIPs/)).toBeInTheDocument();
    expect(screen.getByText("Skipped: .DS_Store")).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Import", exact: true }),
    );
    expect(
      await screen.findByText(
        /0 created · 0 updated · 0 up to date · 1 failed/,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Successful imports are saved/),
    ).toBeInTheDocument();
  });
});

describe("Import limits", () => {
  const MIB = 1024 * 1024;
  const dropzoneInput = () =>
    document.querySelector('input[type="file"]:not([webkitdirectory])');
  const sized = (name, size) => {
    const file = new File(["x"], name, { type: "application/zip" });
    Object.defineProperty(file, "size", { value: size });
    return file;
  };

  it("enforces and states the bounds the server reports", async () => {
    api.limits.mockReturnValue({
      data: {
        MAX_ZIP_BYTES: 2 * MIB,
        MAX_FILE_BYTES: 64 * 1024,
        MAX_LOOSE_FILES: 20,
      },
    });
    renderWithRouter(<ImportSkillsDialog open onClose={vi.fn()} />);
    expect(
      screen.getByText(
        "ZIPs up to 2 MiB, or up to 20 loose text files. Include a SKILL.md in each skill folder.",
      ),
    ).toBeInTheDocument();
    // 3 MiB is within the 10 MiB default, so only the reported bound rejects it.
    fireEvent.change(dropzoneInput(), {
      target: { files: [sized("skills.zip", 3 * MIB)] },
    });
    expect(
      await screen.findByText(
        "Some files couldn't be selected. Each ZIP must be 2 MiB or smaller; each text file must be 64 KiB or smaller.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Folder paths are preserved.")).toBeInTheDocument();
  });

  it("keeps the default for a bound the server omits", async () => {
    api.limits.mockReturnValue({ data: { MAX_LOOSE_FILES: 20 } });
    renderWithRouter(<ImportSkillsDialog open onClose={vi.fn()} />);
    expect(
      screen.getByText(
        "ZIPs up to 10 MiB, or up to 20 loose text files. Include a SKILL.md in each skill folder.",
      ),
    ).toBeInTheDocument();
    fireEvent.change(dropzoneInput(), {
      target: { files: [sized("skills.zip", 3 * MIB)] },
    });
    expect(await screen.findByText("1 file selected")).toBeInTheDocument();
    fireEvent.change(dropzoneInput(), {
      target: { files: [sized("large.zip", 11 * MIB)] },
    });
    expect(
      await screen.findByText(
        "Some files couldn't be selected. Each ZIP must be 10 MiB or smaller; each text file must be 512 KiB or smaller.",
      ),
    ).toBeInTheDocument();
  });
});

vi.mock("src/sections/skills/sources/GitHubImportPanel", () => ({
  default: () => <div>GitHub draft import</div>,
}));

it("gives the GitHub panel its own draft action without the upload submit", () => {
  renderWithRouter(<ImportSkillsDialog open onClose={vi.fn()} />);
  fireEvent.click(screen.getByRole("tab", { name: "GitHub" }));
  expect(screen.getByText("GitHub draft import")).toBeInTheDocument();
  expect(
    screen.queryByRole("button", { name: "Preview import" }),
  ).not.toBeInTheDocument();
  expect(api.importSkills).not.toHaveBeenCalled();
});

vi.mock("src/api/skills/migration", () => ({
  useMigrationPreview: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useMigrationDecision: () => ({ mutateAsync: vi.fn() }),
  useMigrationPublish: () => ({ mutateAsync: vi.fn() }),
  useMigrationPlanReload: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("src/api/skills/testing", () => ({
  useSkillV11Scope: () => ({ identity: "org:ws:user" }),
  useSkillTestingOptions: () => ({
    data: { assistEnabled: api.assistEnabled },
  }),
}));

it("sends reviewed aggregate release revisions for existing upload destinations", async () => {
  api.preview.mockResolvedValueOnce({
    bundles: [{ ...bundle("existing", "changed"), skillId: "skill-1" }],
    rejected: [],
    skipped: [],
  });
  await renderImport();
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "Also label as" }));
  fireEvent.click(screen.getByRole("option", { name: "Production" }));
  await screen.findByText(/release r3/);
  fireEvent.click(screen.getByRole("button", { name: "Import", exact: true }));
  await waitFor(() => expect(api.importSkills).toHaveBeenCalled());
  expect(
    JSON.parse(
      api.importSkills.mock.calls[0][0].get("expected_release_revisions"),
    ),
  ).toEqual({ existing: 3 });
});

it("does not block ordinary uploads when the selected production move is forbidden", async () => {
  api.canMove = false;
  api.preview.mockResolvedValueOnce({
    bundles: [{ ...bundle("existing", "changed"), skillId: "skill-1" }],
    rejected: [],
    skipped: [],
  });
  await renderImport();
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "Also label as" }));
  fireEvent.click(screen.getByRole("option", { name: "Production" }));
  await screen.findByText(/An admin must move protected production/);
  expect(
    screen.getByRole("button", { name: "Import", exact: true }),
  ).toBeDisabled();
  fireEvent.mouseDown(screen.getByRole("combobox", { name: "Also label as" }));
  fireEvent.click(screen.getByRole("option", { name: "None" }));
  expect(
    screen.getByRole("button", { name: "Import", exact: true }),
  ).toBeEnabled();
});

it("supports the filtered-empty state preview without presenting a first-run library", () => {
  api.list.mockReturnValue(listResult());
  renderLibrary('?state=filtered-empty');
  expect(screen.getByText('No skills match your filters')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Clear filters' })).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'New skill', exact: true })).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Create your first skill' })).not.toBeInTheDocument();
});

describe("library access presentation", () => {
  it("omits create and import destinations for viewers", () => {
    api.isViewer = true;
    renderLibrary();
    expect(
      screen.queryByRole("button", { name: "New skill" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Import", exact: true }),
    ).not.toBeInTheDocument();
  });
  it("gives a viewer an actionable first-run explanation without creation controls", () => {
    api.isViewer = true;
    api.list.mockReturnValue(
      listResult({ results: [], count: 0, stats: { total: 0 } }),
    );
    renderLibrary();
    expect(screen.getByText("No skills yet.")).toBeInTheDocument();
    expect(
      screen.getByText("Ask a workspace member to create one."),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Create your first skill" }),
    ).not.toBeInTheDocument();
  });
  it("keeps member creation and disables archive using server permission", async () => {
    api.canArchive = false;
    renderLibrary();
    expect(screen.getByRole("button", { name: "New skill" })).toBeEnabled();
    fireEvent.click(
      screen.getByRole("button", { name: "Actions for support-policy" }),
    );
    expect(screen.getByRole("menuitem", { name: "Archive" })).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(
      screen.getByText("You can't archive this skill. Ask a workspace admin."),
    ).toBeInTheDocument();
  });
  it("distinguishes an invalid page response from a network error", () => {
    api.list.mockReturnValue({
      isError: true,
      error: { response: { status: 404 } },
      refetch: api.refetch,
    });
    renderLibrary("?page=99");
    expect(
      screen.getByText("This page is no longer available"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Go to first page" }));
    expect(new URLSearchParams(window.location.search).get("page")).toBe("1");
  });
});

it.each([
  { statusCode: 404, detail: "Invalid page." },
  { response: { status: 400, data: { page: ["Invalid page."] } } },
  { status: 422, detail: { page: ["Out of range."] } },
  { statusCode: 400, errors: { page: ["Invalid page."] } },
  { statusCode: 422, details: { page: ["Invalid page."] } },
])("recovers from page errors without losing filters: %j", (error) => {
  api.list.mockReturnValue({ isError: true, error });
  renderLibrary(
    "?page=9&search=policy&tag=support&label=production&sort=name&order=asc",
  );
  expect(screen.getByText("This page is no longer available")).toBeVisible();
  expect(
    screen.queryByRole("button", { name: "Retry" }),
  ).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: "Go to first page" }));
  expect(api.list).toHaveBeenLastCalledWith(
    expect.objectContaining({
      page: 1,
      search: "policy",
      tag: ["support"],
      label: ["production"],
      sort: "name",
      order: "asc",
    }),
  );
});
it.each([
  { statusCode: 500 },
  { status: 422, detail: { label: ["Invalid label"] } },
  new Error("Network error"),
])("keeps Retry for non-page failures: %j", (error) => {
  api.list.mockReturnValue({ isError: true, error, refetch: api.refetch });
  renderLibrary("?page=9");
  expect(
    screen.queryByText("This page is no longer available"),
  ).not.toBeInTheDocument();
  expect(screen.getByRole("button", { name: /Retry/i })).toBeVisible();
});

describe("library recipe (UX iteration 3, LIB3)", () => {
  it("keeps the header primary contained and offers an outlined Go to first page that says filters are kept", () => {
    api.list.mockReturnValue(
      listResult({ results: [], count: 25, totalPages: 1 }),
    );
    renderLibrary("?page=9&search=policy");
    expect(screen.getByText("Your filters are kept.")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Go to first page" }),
    ).toHaveClass("MuiButton-outlined");
    expect(screen.getByRole("button", { name: "New skill" })).toHaveClass(
      "MuiButton-contained",
    );
  });
  it("reads pagination as from-to of total, like Agent contexts", () => {
    api.list.mockReturnValue(listResult({ count: 82, totalPages: 4 }));
    renderLibrary();
    expect(screen.getByText("1–25 of 82")).toBeVisible();
    expect(screen.queryByText(/^Page \d+ of/)).not.toBeInTheDocument();
  });
  it("renders stacked cards below sm with the filters full width", () => {
    vi.stubGlobal("matchMedia", (query) => ({
      matches: /max-width/.test(query),
      media: query,
      addEventListener() {},
      removeEventListener() {},
      addListener() {},
      removeListener() {},
    }));
    try {
      renderLibrary();
      const list = screen.getByRole("list", { name: "Skills" });
      const card = within(list).getByRole("listitem");
      expect(
        within(card).getByRole("link", { name: "support-policy" }),
      ).toHaveAttribute("href", "/dashboard/skills/skill-1");
      expect(card).toHaveTextContent(/Production v2 · Latest v3 · /);
      expect(
        within(card).getByRole("button", {
          name: "Actions for support-policy",
        }),
      ).toBeVisible();
      expect(screen.queryByRole("grid")).not.toBeInTheDocument();
      fireEvent.click(
        within(card).getByText("Use when answering customer refund questions."),
      );
      expect(window.location.pathname).toBe("/dashboard/skills/skill-1");
    } finally {
      vi.unstubAllGlobals();
    }
  });
});

describe("one import footer (UX iteration 3, LIB2)", () => {
  const footerButtons = () =>
    screen
      .getAllByRole("button")
      .filter((button) =>
        ["Cancel", "Preview import", "Import", "Done"].includes(
          button.textContent,
        ),
      );
  it("keeps the reason on the left, then Cancel, then the frozen primary on the right, on the Upload tab", () => {
    renderWithRouter(<ImportSkillsDialog open onClose={vi.fn()} />);
    const reason = screen.getByText("Choose a file or folder first");
    const [cancel, primary] = footerButtons();
    expect(cancel).toHaveTextContent("Cancel");
    expect(primary).toHaveTextContent("Preview import");
    expect(primary).toBeDisabled();
    expect(primary).toHaveAccessibleDescription(
      "Choose a file or folder first",
    );
    expect(
      reason.compareDocumentPosition(cancel) & Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
    chooseFolder();
    expect(
      screen.queryByText("Choose a file or folder first"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Preview import" }),
    ).toBeEnabled();
  });
  it("shows why Import is unavailable after the preview, in the same footer", async () => {
    api.preview.mockResolvedValueOnce({
      bundles: [bundle("warning-skill", "changed", 1)],
      rejected: [],
      skipped: [],
    });
    await renderImport();
    expect(
      screen.getByRole("button", { name: "Import", exact: true }),
    ).toBeDisabled();
    expect(screen.getByText("Review the warnings to continue")).toBeVisible();
    fireEvent.click(
      screen.getByRole("checkbox", { name: /I reviewed the warnings/ }),
    );
    expect(
      screen.queryByText("Review the warnings to continue"),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Import", exact: true }),
    ).toBeEnabled();
  });
  it("offers one Preview import on From another tool, in the footer, never in the body", () => {
    renderWithRouter(
      <ImportSkillsDialog open onClose={vi.fn()} initialTab="migration" />,
    );
    const previews = screen.getAllByRole("button", {
      name: "Preview import",
      exact: true,
    });
    expect(previews).toHaveLength(1);
    expect(previews[0]).toBeDisabled();
    expect(screen.getByText("Choose a file or folder first")).toBeVisible();
    expect(screen.getAllByRole("button", { name: "Cancel" })).toHaveLength(1);
  });
  it("keeps GitHub to Cancel only, since that panel owns its draft action", () => {
    renderWithRouter(<ImportSkillsDialog open onClose={vi.fn()} />);
    fireEvent.click(screen.getByRole("tab", { name: "GitHub" }));
    expect(screen.getAllByRole("button", { name: "Cancel" })).toHaveLength(1);
    expect(
      screen.queryByRole("button", { name: "Preview import" }),
    ).not.toBeInTheDocument();
  });
});

describe("Archived skills (UX iteration 5, LIB1)", () => {
  const LABELS_CHANGED =
    "The labels changed since you opened this. Review again.";
  const archived = (overrides = {}) => ({
    id: "archived-1",
    name: "refund-policy",
    description: "Use when reviewing refund requests.",
    latestVersion: 2,
    releaseRevision: 5,
    archivedAt: "2026-11-10T09:30:00Z",
    labels: [{ name: "production", version: 1 }],
    ...overrides,
  });
  const review = (overrides = {}) => ({
    subjectId: "archived-1",
    releaseRevision: 5,
    reviewFingerprint: `sha256:${"a".repeat(64)}`,
    labels: [{ name: "production", version: 1, isProtected: true }],
    blocked: false,
    blockers: [],
    ...overrides,
  });
  const scopeKey = "org:workspace:admin";
  const page = (results = [archived()]) => ({
    scopeKey,
    data: { results, count: results.length, page: 1, pageSize: 25 },
    isLoading: false,
    refetch: vi.fn(),
  });
  const handlers = (overrides = {}) => ({
    onReview: vi.fn().mockResolvedValue(review()),
    onRestore: vi.fn().mockResolvedValue({ id: "archived-1" }),
    onOpenSkill: vi.fn(),
    onBack: vi.fn(),
    canRestore: true,
    ...overrides,
  });
  const show = (props = {}) =>
    renderWithRouter(
      <ArchivedSkillsView
        scopeKey={scopeKey}
        query={page()}
        {...handlers()}
        {...props}
      />,
      { route: "/dashboard/skills/archived" },
    );

  it("lists archived skills with the labels that come back, the latest version and when it was archived", () => {
    show();
    expect(
      screen.getByRole("heading", { name: "Archived skills" }),
    ).toBeVisible();
    expect(
      screen.getByText(
        "Restore a skill to bring back its versions, labels and history.",
      ),
    ).toBeVisible();
    const table = within(
      screen.getByRole("table", { name: "Archived skills" }),
    );
    for (const name of ["Skill", "Labels", "Latest", "Archived"])
      expect(table.getByRole("columnheader", { name })).toBeInTheDocument();
    expect(table.getByText("refund-policy")).toBeVisible();
    expect(
      table.getByText("Use when reviewing refund requests."),
    ).toBeVisible();
    expect(table.getByText("Production v1")).toBeVisible();
    expect(table.getByText("v2")).toBeVisible();
    expect(table.getByRole("time")).toHaveAttribute(
      "datetime",
      "2026-11-10T09:30:00.000Z",
    );
    expect(screen.queryByText("archived-1")).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /Inspect history/ }),
    ).not.toBeInTheDocument();
  });

  it("shows a dash when no time or labels are reported", () => {
    show({ query: page([archived({ archivedAt: null, labels: [] })]) });
    expect(screen.getAllByText("—")).toHaveLength(2);
  });

  it("restores after a fresh review, says so, and offers Open skill", async () => {
    const props = handlers();
    show(props);
    fireEvent.click(
      screen.getByRole("button", { name: "Restore refund-policy" }),
    );
    const dialog = within(
      await screen.findByRole("dialog", { name: "Restore refund-policy" }),
    );
    expect(props.onReview).toHaveBeenCalledWith(
      expect.objectContaining({ id: "archived-1" }),
    );
    expect(dialog.getByText("production v1")).toBeVisible();
    expect(dialog.getByTestId("can-act")).toHaveTextContent("true");
    fireEvent.click(dialog.getByRole("button", { name: "Confirm restore" }));
    await waitFor(() => expect(props.onRestore).toHaveBeenCalledTimes(1));
    const [skill, input, options] = props.onRestore.mock.calls[0];
    expect(skill.id).toBe("archived-1");
    expect(input).toEqual({
      expectedReleaseRevision: 5,
      note: "",
      expectedReviewFingerprint: `sha256:${"a".repeat(64)}`,
    });
    expect(options.idempotencyKey).toMatch(/^[0-9a-f-]{36}$/);
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "refund-policy restored",
        expect.objectContaining({ variant: "success" }),
      ),
    );
    const action = enqueueSnackbar.mock.calls.at(-1)[1].action;
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    renderWithRouter(action("key"));
    fireEvent.click(screen.getByRole("button", { name: "Open skill" }));
    expect(props.onOpenSkill).toHaveBeenCalledWith(
      expect.objectContaining({ id: "archived-1" }),
    );
  });

  it("blocks Restore while a live skill uses the name, and says what to do", async () => {
    show(
      handlers({
        onReview: vi
          .fn()
          .mockResolvedValue(
            review({
              blocked: true,
              blockers: [
                "A live skill already uses this name. Rename or archive that skill first.",
              ],
            }),
          ),
      }),
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Restore refund-policy" }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    expect(
      dialog.getByText(
        "A live skill already uses this name. Rename or archive that skill first.",
      ),
    ).toBeVisible();
    expect(
      dialog.getByRole("button", { name: "Confirm restore" }),
    ).toBeDisabled();
  });

  it("closes the review and asks for a new one when the labels changed (impact_changed)", async () => {
    const onReview = vi.fn().mockResolvedValue(review());
    const onRestore = vi
      .fn()
      .mockRejectedValue({ code: "impact_changed", statusCode: 409 });
    show(handlers({ onReview, onRestore }));
    fireEvent.click(
      screen.getByRole("button", { name: "Restore refund-policy" }),
    );
    fireEvent.click(
      within(await screen.findByRole("dialog")).getByRole("button", {
        name: "Confirm restore",
      }),
    );
    expect(await screen.findByText(LABELS_CHANGED)).toBeVisible();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    // Review again loads the labels from the server once more and starts from an empty acknowledgment.
    fireEvent.click(
      screen.getByRole("button", { name: "Restore refund-policy" }),
    );
    await screen.findByRole("dialog");
    expect(onReview).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(LABELS_CHANGED)).not.toBeInTheDocument();
  });

  it("repeats one restore with the same key after an unknown outcome", async () => {
    const onRestore = vi
      .fn()
      .mockRejectedValueOnce(new Error("Network Error"))
      .mockResolvedValueOnce({ id: "archived-1" });
    show(handlers({ onRestore }));
    fireEvent.click(
      screen.getByRole("button", { name: "Restore refund-policy" }),
    );
    const dialog = within(await screen.findByRole("dialog"));
    fireEvent.click(dialog.getByRole("button", { name: "Confirm restore" }));
    await waitFor(() => expect(onRestore).toHaveBeenCalledTimes(1));
    fireEvent.click(dialog.getByRole("button", { name: "Retry restore" }));
    await waitFor(() => expect(onRestore).toHaveBeenCalledTimes(2));
    expect(onRestore.mock.calls[1][2].idempotencyKey).toBe(
      onRestore.mock.calls[0][2].idempotencyKey,
    );
    expect(onRestore.mock.calls[1][1]).toEqual(onRestore.mock.calls[0][1]);
  });

  it("keeps Restore off for anyone who can't act", () => {
    show(handlers({ canRestore: false }));
    expect(
      screen.getByRole("button", { name: "Restore refund-policy" }),
    ).toBeDisabled();
  });

  it("has a skeleton, an error with Retry, an empty state and a workspace-admin message", () => {
    const view = show({ query: { scopeKey, isLoading: true } });
    expect(
      screen.getByLabelText("Loading archived skills"),
    ).toBeInTheDocument();
    view.unmount();
    const refetch = vi.fn();
    const failed = show({
      query: { scopeKey, error: { statusCode: 500 }, refetch },
    });
    expect(screen.getByText("Couldn't load archived skills.")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalledTimes(1);
    failed.unmount();
    const empty = show({ query: page([]) });
    expect(screen.getByText("No archived skills")).toBeVisible();
    expect(
      screen.getByText(
        "Skills you archive appear here. Restoring brings back their versions, labels and history.",
      ),
    ).toBeVisible();
    empty.unmount();
    show({ query: { scopeKey, error: { response: { status: 403 } } } });
    expect(
      screen.getByText(
        "Only workspace or organization admins can see archived skills.",
      ),
    ).toBeVisible();
    expect(
      screen.queryByRole("button", { name: /^Restore/ }),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Back to skills" }));
  });

  it("pages 25 at a time", () => {
    const onPageChange = vi.fn();
    show({
      query: {
        scopeKey,
        data: { results: [archived()], count: 60, page: 1, pageSize: 25 },
      },
      onPageChange,
    });
    expect(screen.getByText("1–25 of 60")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: /next/i }));
    expect(onPageChange).toHaveBeenCalledWith(2);
  });

  it("does not show another workspace's rows after a scope change", () => {
    show({ scopeKey: "org:other", query: page() });
    expect(screen.queryByText("refund-policy")).not.toBeInTheDocument();
  });
});

// SKILL-TRACES §7.3 "Library column", UX-01, UX-16, §15 D12 (UXF5 commit 2): with `skillTraces` on,
// "Loaded (7 days)" sits beside "Fetched (7 days)" and reads the list serializer's `runtime` field.
describe("Loaded (7 days) with skillTraces on", () => {
  const runtimeSkill = (runtime) => ({ ...skill, runtime });
  const loadedCells = () =>
    [
      ...document.querySelectorAll('.MuiDataGrid-cell[data-field="loaded7d"]'),
    ].map((cell) => cell.textContent);
  afterEach(() => setSkillTracesOverride(null));

  it("adds the column beside Fetched, with the count and the short move state", () => {
    setSkillTracesOverride(true);
    api.list.mockReturnValue(
      listResult({
        results: [
          runtimeSkill({
            loaded_7d: 1204,
            move: { verdict: "watching", to_version: 4 },
          }),
        ],
      }),
    );
    renderLibrary();
    expect(screen.getAllByText("Fetched (7 days)").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Loaded (7 days)").length).toBeGreaterThan(0);
    expect(loadedCells()).toEqual(["1,204v4 · watching"]);
    expect(screen.getByText("v4 · watching")).toBeInTheDocument();
  });

  it("says it can't record loads yet for null, and shows 0 when consumers can record but none arrived", () => {
    setSkillTracesOverride(true);
    api.list.mockReturnValue(
      listResult({
        results: [
          runtimeSkill({ loaded_7d: null }),
          { ...runtimeSkill({ loaded_7d: 0 }), id: "skill-2", name: "tone" },
        ],
      }),
    );
    renderLibrary();
    expect(screen.getByLabelText("Can't record loads yet")).toHaveTextContent(
      "—",
    );
    expect(loadedCells()).toEqual(["—", "0"]);
  });

  it("shows a dash, never a count, when the list carries no runtime field", () => {
    setSkillTracesOverride(true);
    renderLibrary();
    expect(screen.getAllByText("Loaded (7 days)").length).toBeGreaterThan(0);
    expect(loadedCells()).toEqual(["—"]);
    expect(screen.queryByText(/loaded by|in use/i)).not.toBeInTheDocument();
  });

  it("moves the value into the stacked card below sm", () => {
    setSkillTracesOverride(true);
    api.list.mockReturnValue(
      listResult({ results: [runtimeSkill({ loaded_7d: 31 })] }),
    );
    vi.stubGlobal("matchMedia", (query) => ({
      matches: /max-width/.test(query),
      media: query,
      addEventListener() {},
      removeEventListener() {},
      addListener() {},
      removeListener() {},
    }));
    try {
      renderLibrary();
      const card = within(
        screen.getByRole("list", { name: "Skills" }),
      ).getByRole("listitem");
      expect(card).toHaveTextContent("Loaded (7 days)31");
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it("renders nothing from the runtime column with the flag off", () => {
    setSkillTracesOverride(false);
    api.list.mockReturnValue(
      listResult({ results: [runtimeSkill({ loaded_7d: 1204 })] }),
    );
    renderLibrary();
    expect(screen.queryByText("Loaded (7 days)")).not.toBeInTheDocument();
    expect(loadedCells()).toEqual([]);
    expect(screen.queryByText("1,204")).not.toBeInTheDocument();
  });
});
