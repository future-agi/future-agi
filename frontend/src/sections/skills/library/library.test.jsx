import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderWithRouter } from "src/utils/test-utils";
import SkillsLibraryView from "./SkillsLibraryView";
import NewSkillDialog from "./NewSkillDialog";
import ImportSkillsDialog from "./ImportSkillsDialog";
import ArchivedSkillsView from "./ArchivedSkillsView";
import { enqueueSnackbar } from "notistack";
import { setSkillTracesOverride } from "../runtime/skillTracesFlag";

const api = vi.hoisted(() => ({
  isViewer: false, canAdmin: true, restoreReady: false, canArchive: true, list: vi.fn(), templates: vi.fn(), create: vi.fn(), archive: vi.fn(),
  assistEnabled: true, canMove: true, preview: vi.fn(), importSkills: vi.fn(), download: vi.fn(), refetch: vi.fn(), limits: vi.fn(),
  // The organization, workspace and user the library belongs to, and the Used by picker's suggestions.
  scopeKey: "scope-a", agents: vi.fn(),
}));
const AGENT_ID = "00000000-1111-2222-3333-444444444444";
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
vi.mock("../utils/access", () => ({ useSkillsAccess: () => ({ ready: true, isViewer: api.isViewer, canWrite: !api.isViewer, canAdmin: api.canAdmin, scopeKey: api.scopeKey }) }));
// Only the toast is replaced. The Filter panel's imports reach the app snackbar, whose styles wrap notistack's own components.
vi.mock("notistack", async (importOriginal) => ({ ...(await importOriginal()), enqueueSnackbar: vi.fn() }));
// CTX5 rewrites the restore dialog's own copy in parallel, so this lane tests the view against a stand-in.
// The stand-in runs the real operation hook, so the retained key and retry behave as they do in the dialog.
vi.mock("../contexts/ContextSafetyDialog", async () => {
  const { useAuthoringOperation } = await vi.importActual("../editor/HotfixHeadReview");
  return { default: function Dialog({ scopeKey, resource, review, canAct, onApply, onApplied, onClose }) {
    const operation = useAuthoringOperation(scopeKey);
    const input = { expectedReleaseRevision: review.releaseRevision, note: "", expectedReviewFingerprint: review.reviewFingerprint };
    const done = (result) => { if (result) onApplied(result); };
    return <div role="dialog" aria-label={`Restore ${resource.name}`}>
      {review.labels.map((label) => <p key={label.name}>{label.name} v{label.version}</p>)}
      {review.blockers.map((blocker) => <p key={blocker}>{blocker}</p>)}
      <p data-testid="can-act">{String(canAct)}</p>
      <button disabled={review.blocked} onClick={async () => done(await operation.run(onApply, input))}>Confirm restore</button>
      <button onClick={async () => done(await operation.retry())}>Retry restore</button>
      <button onClick={onClose}>Close</button>
    </div>;
  } };
});

const skill = {
  id: "skill-1", name: "support-policy", description: "Use when answering customer refund questions.",
  tags: ["support"], latestVersion: 3, labels: [{ name: "production", version: 2 }],
  hasDraft: true, fetches7d: 12, updatedAt: "2026-11-06T12:00:00Z", updatedBy: { id: "user-1", name: "Sam" },
};
const stats = { total: 82, inProduction: 42, fetches7d: 719, myDrafts: 17 };
const templates = [{ id: "blank", title: "Blank", description: "Write your own." }, {
  id: "support-policy", title: "Support policy", description: "Use when answering refund questions.",
}];
const listResult = (overrides = {}) => ({
  data: { results: [skill], count: 1, page: 1, pageSize: 25, totalPages: 1, stats, ...overrides },
  isPending: false, isError: false, isFetching: false, refetch: api.refetch,
});
const bundle = (key, status = "new", warnings = 0, errors = 0) => ({
  key, root: key, name: key, status, fileCount: 1, totalBytes: 128,
  checks: { summary: { errors, warnings, infos: 0 }, items: warnings ? [{
    code: "description_short", severity: "warning", message: "Describe when to use this skill.", path: "SKILL.md",
  }] : [] },
});

beforeEach(() => {
  vi.clearAllMocks();
  api.isViewer = false; api.canAdmin = true; api.restoreReady = false; api.canArchive = true;
  api.canMove = true; api.assistEnabled = true; api.scopeKey = "scope-a";
  // As with the real hook, suggestions arrive only once the picker asks for them.
  api.agents.mockImplementation((_search, open) => ({
    data: open ? [{ id: AGENT_ID, name: "Reader" }] : undefined,
    isFetching: false,
    isError: false,
  }));
  api.list.mockReturnValue(listResult());
  api.templates.mockReturnValue({ data: templates, isPending: false, isError: false, refetch: vi.fn() });
  api.create.mockResolvedValue({ id: "created-1", permissions: { canRunTests: true } });
  api.archive.mockResolvedValue(undefined);
  api.preview.mockResolvedValue({ bundles: [bundle("valid-skill")], rejected: [], skipped: [] });
  api.importSkills.mockResolvedValue({ created: [{ name: "valid-skill" }], updated: [], unchanged: [], failed: [] });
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
// The open panel is modal and hides the rest of the page from the accessibility tree.
const filterButton = () => screen.getByRole("button", { name: /^Filter/, hidden: true });
// Escape inside the panel closes it and applies anything still pending.
const closePanel = (inside) => fireEvent.keyDown(inside, { key: "Escape" });
const pickProperty = (id) => {
  fireEvent.click(screen.getByRole("button", { name: "Property" }));
  fireEvent.click(document.querySelector(`[data-filter-property-option="${id}"]`));
};
// Below sm: every max-width media query matches, as on a phone.
const phoneScreen = () =>
  vi.stubGlobal("matchMedia", (query) => ({ matches: /max-width/.test(query), media: query, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} }));

function renderCreate() {
  return renderWithRouter(<NewSkillDialog open onClose={vi.fn()} />, { route: "/dashboard/skills" });
}

function fillCreate(name = "my-skill") {
  fireEvent.change(screen.getByRole("textbox", { name: "Name" }), { target: { value: name } });
  fireEvent.change(screen.getByRole("textbox", { name: "Description" }), {
    target: { value: "Use when reviewing a support request for a refund." },
  });
}

function chooseFolder() {
  const file = new File(["---\nname: valid-skill\n---\nInstructions"], "SKILL.md", { type: "text/markdown" });
  Object.defineProperty(file, "webkitRelativePath", { value: "valid-skill/SKILL.md" });
  fireEvent.change(screen.getByLabelText("Choose skill folder"), { target: { files: [file] } });
}

async function renderImport() {
  renderWithRouter(<ImportSkillsDialog open onClose={vi.fn()} />);
  chooseFolder();
  fireEvent.click(screen.getByRole("button", { name: "Preview import" }));
  await screen.findByRole("button", { name: "Import", exact: true });
}

describe("Skills library", () => {
  it("renders rows, production and unpublished versions, and workspace-wide metrics", () => {
    api.list.mockReturnValue(listResult({ results: [skill, { ...skill, id: "skill-2", name: "new-skill", latestVersion: null, labels: [] }] }));
    renderLibrary();
    expect(screen.getByRole("link", { name: "support-policy" })).toHaveAttribute("href", "/dashboard/skills/skill-1");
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
    api.list.mockReturnValue(listResult({ results: [], count: 0, stats: { total: 0, inProduction: 0, fetches7d: 0, myDrafts: 0 } }));
    renderLibrary();
    expect(screen.getByRole("button", { name: "Create your first skill" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Import a folder or ZIP" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "New skill" })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Create your first skill" }));
    expect(screen.getByRole("combobox", { name: "Start from" })).toHaveTextContent("Blank");
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Start from" }));
    fireEvent.click(screen.getByRole("option", { name: "Support policy" }));
    expect(screen.getByRole("combobox", { name: "Start from" })).toHaveTextContent("Support policy");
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

  it("has one toolbar row: the search box, Show, Used by and Filter, with no rejected controls", () => {
    renderLibrary();
    expect(searchBox()).toHaveAttribute("placeholder", "Search skills");
    expect(screen.getByRole("combobox", { name: "Show" })).toHaveTextContent("All skills");
    expect(screen.getByRole("combobox", { name: "Used by agent" })).toHaveAttribute("placeholder", "Any agent");
    expect(filterButton()).toHaveTextContent(/^Filter$/);
    // None of the old per-field controls, the second filter row or its buttons.
    const field = (name) => screen.queryByRole("textbox", { name }) ?? screen.queryByRole("combobox", { name });
    for (const name of ["Tag", "Label", "Frontmatter key", "Match", "Value", "Sort", "Search file text"]) expect(field(name)).toBeNull();
    for (const name of ["More filters", "Search files", "Clear filters"]) expect(screen.queryByRole("button", { name })).toBeNull();
    // No badge while rows load, and no chips row while nothing is set.
    expect(screen.queryByText("Updating…")).toBeNull();
    expect(chip("tag")).toBeNull();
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
    expect(api.list).toHaveBeenLastCalledWith({ search: "", tag: "support", label: "staging", sort: "name", order: "asc", page: 4, pageSize: 50 });
    fireEvent.change(searchBox(), { target: { value: "refund " } });
    // Typing alone sends nothing, and writes nothing to the URL.
    expect(api.list).toHaveBeenLastCalledWith(expect.objectContaining({ search: "", page: 4 }));
    expect(window.location.search).not.toContain("refund");
    await waitFor(() =>
      expect(api.list).toHaveBeenLastCalledWith({ search: "refund", tag: "support", label: "staging", sort: "name", order: "asc", page: 1, pageSize: 50 }),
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
    expect(api.list.mock.lastCall[0]).toMatchObject({ search: "support-policy", tag: "support", page: 2 });
    expect(url().has("search")).toBe(false);
    expect(window.location.search).not.toContain("support-policy");
    // The rest of the link stays as it was.
    expect(url().get("tag")).toBe("support");
    expect(url().get("page")).toBe("2");
  });

  it("filters by any tag from the Filter panel's Tag row, from page 1, and shows it as a chip", async () => {
    const workspaceSkills = Array.from({ length: 26 }, (_, index) => ({
      ...skill, id: `skill-${index}`, name: `skill-${index}`, tags: [index === 25 ? "finance" : "support"],
    }));
    api.list.mockImplementation(({ tag, page, pageSize }) => {
      const matches = workspaceSkills.filter((item) => !tag || item.tags.includes(tag));
      return listResult({ results: matches.slice((page - 1) * pageSize, page * pageSize), count: matches.length, totalPages: Math.ceil(matches.length / pageSize) });
    });
    renderLibrary("?search=skill&keep=yes");
    // The one finance skill is the 26th, past the first page.
    expect(screen.queryByRole("link", { name: "skill-25" })).not.toBeInTheDocument();
    fireEvent.click(filterButton());
    pickProperty("tag");
    const tagValue = screen.getByPlaceholderText("Enter text...");
    fireEvent.change(tagValue, { target: { value: "finance" } });
    // The panel has no Apply button: a complete row applies by itself after a short pause.
    await waitFor(() => expect(api.list).toHaveBeenLastCalledWith(expect.objectContaining({ tag: "finance", search: "skill", page: 1 })));
    expect(url().get("tag")).toBe("finance");
    expect(url().get("keep")).toBe("yes");
    closePanel(tagValue);
    await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
    expect(screen.getByRole("link", { name: "skill-25" })).toBeInTheDocument();
    expect(chip("tag")).toHaveTextContent(/Tag\s*=\s*finance/);
    expect(filterButton()).toHaveTextContent("Filter1");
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
    expect(api.list).toHaveBeenLastCalledWith(expect.objectContaining({ tag: "", label: "staging", search: "policy", usedByAgentId: AGENT_ID, page: 1 }));
  });

  it("opens the Filter panel from a chip and from +", async () => {
    renderLibrary("?tag=support");
    fireEvent.click(chip("tag"));
    expect(filterButton()).toHaveAttribute("aria-expanded", "true");
    // The panel's Tag row holds the tag from the URL.
    const tagValue = await screen.findByDisplayValue("support");
    closePanel(tagValue);
    await waitFor(() => expect(filterButton()).toHaveAttribute("aria-expanded", "false"));
    expect(url().get("tag")).toBe("support");
    fireEvent.click(await screen.findByRole("button", { name: "Add filter" }));
    expect(filterButton()).toHaveAttribute("aria-expanded", "true");
  });

  it("sorts from the Name and Updated headers and shows no sort for the default order", () => {
    renderLibrary("?page=2");
    const columnHeader = (title) => screen.getByText(title, { selector: ".MuiDataGrid-columnHeaderTitle" }).closest('[role="columnheader"]');
    // Newest update first is the default; it marks no header, and no Sort select is left.
    expect(columnHeader("Updated")).not.toHaveAttribute("aria-sort", "descending");
    expect(screen.queryByRole("combobox", { name: "Sort" })).toBeNull();
    fireEvent.click(columnHeader("Name"));
    expect(url().get("sort")).toBe("name");
    expect(url().get("order")).toBe("asc");
    expect(api.list).toHaveBeenLastCalledWith(expect.objectContaining({ sort: "name", order: "asc", page: 1 }));
    expect(columnHeader("Name")).toHaveAttribute("aria-sort", "ascending");
  });

  it("normalizes malformed pagination and moves between server pages", () => {
    api.list.mockReturnValue(listResult({ count: 82, totalPages: 4 }));
    renderLibrary("?page=-3&page_size=1000");
    expect(api.list).toHaveBeenLastCalledWith(expect.objectContaining({ page: 1, pageSize: 25 }));
    fireEvent.click(screen.getByRole("button", { name: "Next page" }));
    expect(api.list).toHaveBeenLastCalledWith(expect.objectContaining({ page: 2 }));
    fireEvent.change(screen.getByRole("combobox", { name: "Rows per page" }), { target: { value: "100" } });
    expect(api.list).toHaveBeenLastCalledWith(expect.objectContaining({ page: 1, pageSize: 100 }));
  });

  it("recovers from an empty last page after archiving", () => {
    api.list.mockReturnValue(listResult({ results: [], count: 25, totalPages: 1 }));
    renderLibrary("?page=2");
    expect(screen.getByText("This page is no longer available")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Go to first page" }));
    expect(api.list).toHaveBeenLastCalledWith(expect.objectContaining({ page: 1 }));
  });

  it("requires archive confirmation and keeps portal clicks from opening the row", async () => {
    renderLibrary();
    fireEvent.click(screen.getByRole("button", { name: "Actions for support-policy" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Archive" }));
    expect(api.archive).not.toHaveBeenCalled();
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(screen.queryByRole("dialog")).not.toBeInTheDocument());
    expect(window.location.pathname).toBe("/dashboard/skills");
    fireEvent.click(screen.getByRole("button", { name: "Actions for support-policy" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Archive" }));
    fireEvent.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Archive" }));
    await waitFor(() => expect(api.archive).toHaveBeenCalledWith({ id: "skill-1", expectedReleaseRevision: 3 }));
    expect(window.location.pathname).toBe("/dashboard/skills");
  });

  it("says what archiving does here: no restore path, and which labels stop resolving", () => {
    renderLibrary();
    fireEvent.click(screen.getByRole("button", { name: "Actions for support-policy" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Archive" }));
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByText("Archive support-policy?")).toBeInTheDocument();
    expect(dialog.getByText("Agents can no longer fetch it, including through labels.")).toBeInTheDocument();
    expect(dialog.getByText("Production points at v2. Agents following production will stop receiving this skill.")).toBeInTheDocument();
    expect(dialog.getByText("Restoring an archived skill isn't available in this workspace; contact support to restore it.")).toBeInTheDocument();
    expect(dialog.queryByText(/More → Archived skills/)).not.toBeInTheDocument();
    expect(dialog.getByRole("button", { name: "Archive" })).toHaveClass("MuiButton-contained");
  });

  it("points an admin to Archived skills when the workspace can restore, and omits the label line without labels", () => {
    api.restoreReady = true;
    api.list.mockReturnValue(listResult({ results: [{ ...skill, labels: [] }] }));
    renderLibrary();
    fireEvent.click(screen.getByRole("button", { name: "Actions for support-policy" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Archive" }));
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByText("You can restore it from More → Archived skills.")).toBeInTheDocument();
    expect(dialog.queryByText(/isn't available in this workspace/)).not.toBeInTheDocument();
    expect(dialog.queryByText(/points at/)).not.toBeInTheDocument();
  });

  it("sends someone who can archive but is not an admin to a workspace admin", () => {
    api.restoreReady = true;
    api.canAdmin = false;
    renderLibrary();
    fireEvent.click(screen.getByRole("button", { name: "Actions for support-policy" }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Archive" }));
    const dialog = within(screen.getByRole("dialog"));
    expect(dialog.getByText("A workspace admin can restore it from More → Archived skills.")).toBeInTheDocument();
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
    api.list.mockReturnValue(listResult({ results: [{ ...skill, latestVersion: null, labels: [] }] }));
    renderLibrary();
    fireEvent.click(screen.getByRole("button", { name: "Actions for support-policy" }));
    expect(screen.getByRole("menuitem", { name: "Copy install command" })).toHaveAttribute("aria-disabled", "true");
    expect(screen.getByRole("menuitem", { name: "Download" })).toHaveAttribute("aria-disabled", "true");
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
    expect(filterButton()).toHaveTextContent(/^Filter$/);
  });

  it("names too many frontmatter search terms on the search field instead of offering a retry", () => {
    api.list.mockReturnValue({ isPending: false, isError: true, isFetching: false, error: { statusCode: 400, code: "invalid_selector" }, refetch: api.refetch });
    renderLibrary(`?search=${encodeURIComponent(Array.from({ length: 6 }, (_, index) => `frontmatter.metadata.owner:${index}`).join(" "))}`);
    expect(screen.getByText("Use up to 5 frontmatter terms.")).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Search skills" })).toHaveAttribute("aria-invalid", "true");
    expect(screen.queryByText("Couldn't load skills.")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).not.toBeInTheDocument();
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

  describe("file text search from the search box", () => {
    afterEach(() => vi.unstubAllEnvs());
    const fileChip = () => chip("content_search");

    it("hints below 3 characters, then searches inside files on request and keeps the phrase out of the URL", () => {
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      api.list.mockReturnValue(emptyPage());
      renderLibrary("?page=3&sort=name&page_size=50");
      fireEvent.change(searchBox(), { target: { value: "ab" } });
      expect(screen.getByText("Type 3 or more characters to search inside files too.")).toBeInTheDocument();
      expect(screen.queryByRole("button", { name: /Search inside files/ })).toBeNull();
      fireEvent.change(searchBox(), { target: { value: " handoff " } });
      const offer = screen.getByRole("button", { name: 'Search inside files for "handoff"' });
      // The offer repeats the typed text, so PostHog neither captures nor replays it.
      expect(offer).toHaveClass("ph-no-capture");
      fireEvent.click(offer);
      // The phrase takes the place of the name search it was typed as, from page 1.
      expect(api.list.mock.lastCall[0]).toMatchObject({ contentSearch: "handoff", search: "", page: 1 });
      expect(searchBox()).toHaveValue("");
      expect(window.location.search).toBe("?sort=name&page_size=50");
      expect(fileChip()).toHaveTextContent(/File text\s*contains\s*handoff/);
      // The chip repeats the phrase, so PostHog neither captures nor replays it.
      expect(fileChip().closest(".ph-no-capture")).not.toBeNull();
      expect(screen.getByText("File text search looks in each skill's latest published version.")).toBeInTheDocument();
      removeChip("content_search");
      expect(fileChip()).toBeNull();
      expect(api.list.mock.lastCall[0]).not.toHaveProperty("contentSearch");
    });

    it("searches inside files on Enter and refuses an invalid phrase", () => {
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      renderLibrary();
      // One character over the limit.
      fireEvent.change(searchBox(), { target: { value: "x".repeat(129) } });
      fireEvent.keyDown(searchBox(), { key: "Enter" });
      expect(searchBox()).toHaveAttribute("aria-invalid", "true");
      expect(screen.getByText("Enter 3–128 characters without control characters.")).toBeInTheDocument();
      expect(api.list.mock.lastCall[0]).not.toHaveProperty("contentSearch");
      // Editing clears the error, and Enter then submits the new text.
      fireEvent.change(searchBox(), { target: { value: "refund window" } });
      expect(searchBox()).not.toHaveAttribute("aria-invalid", "true");
      fireEvent.keyDown(searchBox(), { key: "Enter" });
      expect(api.list.mock.lastCall[0]).toMatchObject({ contentSearch: "refund window" });
      expect(window.location.search).not.toMatch(/refund|content_search/);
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
      expect(screen.queryByRole("button", { name: /Search inside files/ })).not.toBeInTheDocument();
    });

    it("sends the typed text as a name search after the pause, never in the URL, then searches inside files when submitted", async () => {
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      api.list.mockReturnValue(emptyPage());
      renderLibrary("?sort=name&page_size=50");
      fireEvent.change(searchBox(), { target: { value: "handoff" } });
      // Nothing is written to the URL while the text waits for the pause.
      expect(window.location.search).toBe("?sort=name&page_size=50");
      // Until it is submitted, the text is a name search like any other: sent as `search`, never in the URL.
      // The no-results title repeats the text, so it is kept out of PostHog too.
      const title = await screen.findByText('No skills match "handoff"', {}, { timeout: 2000 });
      expect(title.closest(".ph-no-capture")).not.toBeNull();
      expect(api.list.mock.lastCall[0]).toMatchObject({ search: "handoff" });
      expect(api.list.mock.lastCall[0]).not.toHaveProperty("contentSearch");
      expect(url().has("search")).toBe(false);
      expect(window.location.search).toBe("?sort=name&page_size=50");
      fireEvent.click(screen.getByRole("button", { name: 'Search inside files for "handoff"' }));
      expect(api.list.mock.lastCall[0]).toMatchObject({ contentSearch: "handoff", search: "", page: 1 });
      expect(url().has("search")).toBe(false);
      expect(window.location.search).toBe("?sort=name&page_size=50");
      expect(searchBox()).toHaveValue("");
      expect(fileChip()).toHaveTextContent(/File text\s*contains\s*handoff/);
      // The Used by picker reads agents with a GET, and only ever with its own text.
      expect(api.agents).toHaveBeenCalled();
      for (const [agentSearch] of api.agents.mock.calls) expect(agentSearch).toBe("");
    });

    it("clears every filter, the agent and the file phrase from the chips row, and keeps the search box", async () => {
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      renderLibrary(`?tag=support&frontmatter_key=license&frontmatter_value=mit&used_by_agent_id=${AGENT_ID}&sort=name`);
      // A phrase submitted from the box, then a name search typed after it.
      fireEvent.change(searchBox(), { target: { value: "handoff" } });
      fireEvent.keyDown(searchBox(), { key: "Enter" });
      fireEvent.change(searchBox(), { target: { value: "policy" } });
      await waitFor(() =>
        expect(api.list.mock.lastCall[0]).toMatchObject({ search: "policy", contentSearch: "handoff", usedByAgentId: AGENT_ID }),
      { timeout: 2000 });
      expect(fileChip()).toHaveTextContent(/File text\s*contains\s*handoff/);
      fireEvent.click(document.querySelector('[data-filter-chips-action="clear"]'));
      for (const key of ["tag", "frontmatter_key", "frontmatter_value", "used_by_agent_id"]) expect(url().get(key)).toBeNull();
      expect(url().has("search")).toBe(false);
      expect(url().get("sort")).toBe("name");
      const request = api.list.mock.lastCall[0];
      expect(request).toMatchObject({ search: "policy" });
      expect(request).not.toHaveProperty("usedByAgentId");
      expect(request).not.toHaveProperty("frontmatterKey");
      expect(request).not.toHaveProperty("contentSearch");
      expect(searchBox()).toHaveValue("policy");
      expect(fileChip()).toBeNull();
      expect(document.querySelector("[data-filter-chip-column]")).toBeNull();
    });

    it("drops the file phrase with the search and filters from the empty state's Clear filters", async () => {
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      api.list.mockReturnValue(emptyPage());
      renderLibrary("?tag=support&sort=name&keep=yes");
      // A phrase submitted from the box, then a name search typed after it.
      fireEvent.change(searchBox(), { target: { value: "handoff" } });
      fireEvent.keyDown(searchBox(), { key: "Enter" });
      fireEvent.change(searchBox(), { target: { value: "policy" } });
      await waitFor(() =>
        expect(api.list.mock.lastCall[0]).toMatchObject({ search: "policy", contentSearch: "handoff", tag: "support" }),
      { timeout: 2000 });
      expect(fileChip()).toHaveTextContent(/File text\s*contains\s*handoff/);
      fireEvent.click(screen.getByRole("button", { name: /Clear filters/i }));
      const request = api.list.mock.lastCall[0];
      expect(request).toMatchObject({ search: "", tag: "" });
      expect(request).not.toHaveProperty("contentSearch");
      expect(fileChip()).toBeNull();
      expect(searchBox()).toHaveValue("");
      expect(url().get("tag")).toBeNull();
      expect(url().get("sort")).toBe("name");
      expect(url().get("keep")).toBe("yes");
    });

    it("focuses the search box from the file chip", () => {
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      renderLibrary();
      fireEvent.change(searchBox(), { target: { value: "handoff" } });
      fireEvent.keyDown(searchBox(), { key: "Enter" });
      fireEvent.click(fileChip());
      expect(searchBox()).toHaveFocus();
    });

    it("drops the file phrase when the workspace or user changes", () => {
      vi.stubEnv("VITE_SKILL_CONTENT_SEARCH", "on");
      const view = renderLibrary();
      fireEvent.change(searchBox(), { target: { value: "handoff" } });
      fireEvent.keyDown(searchBox(), { key: "Enter" });
      expect(api.list.mock.lastCall[0]).toMatchObject({ contentSearch: "handoff" });
      // Another scope remounts the library, and the phrase lived only in memory.
      api.scopeKey = "scope-b";
      view.rerender(libraryUi());
      expect(fileChip()).toBeNull();
      expect(api.list.mock.lastCall[0]).not.toHaveProperty("contentSearch");
    });

    it("offers file search only when the build turns it on", () => {
      renderLibrary();
      fireEvent.change(searchBox(), { target: { value: "handoff" } });
      // Neither the offer nor the hint shows, and Enter sends no phrase.
      expect(screen.queryByRole("button", { name: /Search inside files/ })).toBeNull();
      expect(screen.queryByText(/search inside files too/)).toBeNull();
      fireEvent.keyDown(searchBox(), { key: "Enter" });
      expect(api.list.mock.lastCall[0]).not.toHaveProperty("contentSearch");
      // Nor does Enter write the name search to the URL.
      expect(window.location.search).not.toContain("handoff");
    });
  });

  describe("Show", () => {
    afterEach(() => setSkillTracesOverride(null));
    const show = () => screen.getByRole("combobox", { name: "Show" });
    const choose = (option) => {
      fireEvent.mouseDown(show());
      fireEvent.click(screen.getByRole("option", { name: option }));
    };

    it("sets a preset's params, clears the other presets and keeps tag, agent and search", () => {
      setSkillTracesOverride(true);
      renderLibrary(`?search=policy&tag=finance&used_by_agent_id=${AGENT_ID}&latest_test_failed=true&page=2`);
      expect(show()).toHaveTextContent("Latest test failed");
      choose("Worse since the last production change");
      const worse = api.list.mock.lastCall[0];
      expect(worse).toMatchObject({ label: "production", regressedAfterLastLabelMove: true, tag: "finance", search: "policy", usedByAgentId: AGENT_ID, page: 1 });
      expect(worse).not.toHaveProperty("latestTestFailed");
      expect(url().get("label")).toBe("production");
      expect(url().get("regressed_after_last_label_move")).toBe("true");
      expect(url().get("latest_test_failed")).toBeNull();
      // A preset's own params are its link; there is no show param.
      expect(url().has("show")).toBe(false);
      // The regression chip stands in for the production label it brings with it.
      expect(chip("last_production_change")).toHaveTextContent(/Last production change\s*=\s*Made it worse/);
      expect(chip("label")).toBeNull();
      choose(/^Fetched, not loaded \(7 days\)/);
      const notLoaded = api.list.mock.lastCall[0];
      expect(notLoaded).toMatchObject({ noRuntimeLoadDays: 7, label: "" });
      expect(notLoaded).not.toHaveProperty("regressedAfterLastLabelMove");
      expect(chip("not_loaded_days")).toHaveTextContent(/Fetched, not loaded \(days\)\s*=\s*7/);
      choose("All skills");
      for (const name of ["label", "latest_test_failed", "regressed_after_last_label_move", "no_runtime_load_days"]) expect(url().get(name)).toBeNull();
      expect(url().get("tag")).toBe("finance");
    });

    it("reads In production from label=production and shows Custom for what no option matches", () => {
      const production = renderLibrary("?label=production");
      expect(show()).toHaveTextContent("In production");
      expect(chip("label")).toHaveTextContent(/Label\s*=\s*production/);
      production.unmount();
      // Staging matches no option, so Show reads Custom, which can't be picked.
      renderLibrary("?label=staging");
      expect(show()).toHaveTextContent("Custom");
      fireEvent.mouseDown(show());
      expect(screen.getByRole("option", { name: "Custom" })).toHaveAttribute("aria-disabled", "true");
    });

    it("offers the load-based options only while skill traces are on", () => {
      const offered = () => screen.getAllByRole("option").map((option) => option.textContent);
      setSkillTracesOverride(false);
      const off = renderLibrary();
      fireEvent.mouseDown(show());
      expect(offered()).toEqual(["All skills", "In production", "Latest test failed"]);
      off.unmount();
      setSkillTracesOverride(true);
      renderLibrary();
      fireEvent.mouseDown(show());
      // The days option carries a second line saying which apps it counts.
      expect(offered()).toEqual(["All skills", "In production", "Latest test failed", "Worse since the last production change", "Fetched, not loaded (7 days)Only apps that can report loads"]);
    });

    it("neither sends nor shows a link's load and regression params while skill traces are off", () => {
      setSkillTracesOverride(false);
      renderLibrary("?regressed_after_last_label_move=true&no_runtime_load_days=7");
      const request = api.list.mock.lastCall[0];
      expect(request).not.toHaveProperty("noRuntimeLoadDays");
      expect(request).not.toHaveProperty("regressedAfterLastLabelMove");
      // No chip, no count on Filter, and Show stays on All skills.
      expect(document.querySelector("[data-filter-chip-column]")).toBeNull();
      expect(filterButton()).toHaveTextContent(/^Filter$/);
      expect(show()).toHaveTextContent("All skills");
    });

    it.each([
      ["latest_test_failed=true", "No skill's latest test failed."],
      ["regressed_after_last_label_move=true&label=production", "No skill got worse after its last production change."],
      ["no_runtime_load_days=7", "Every skill fetched by an app that reports loads was loaded in the last 7 days."],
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

  describe("Used by agent", () => {
    const picker = () => screen.getByRole("combobox", { name: "Used by agent" });
    const openList = () => fireEvent.keyDown(picker(), { key: "ArrowDown" });

    it("asks for agent suggestions only once the list opens", () => {
      renderLibrary();
      expect(api.agents).toHaveBeenLastCalledWith("", false);
      openList();
      expect(api.agents).toHaveBeenLastCalledWith("", true);
    });

    it("sends a picked agent from page 1 and names it in a chip that focuses the picker", () => {
      renderLibrary("?page=2");
      openList();
      fireEvent.click(screen.getByRole("option", { name: "Reader" }));
      expect(api.list.mock.lastCall[0]).toMatchObject({ usedByAgentId: AGENT_ID, page: 1 });
      expect(url().get("used_by_agent_id")).toBe(AGENT_ID);
      expect(chip("used_by_agent_id")).toHaveTextContent(/Used by\s*=\s*Reader/);
      fireEvent.click(chip("used_by_agent_id"));
      expect(picker()).toHaveFocus();
      removeChip("used_by_agent_id");
      expect(api.list.mock.lastCall[0]).not.toHaveProperty("usedByAgentId");
      expect(picker()).toHaveValue("");
    });

    it("names a linked agent from the first suggestions", () => {
      renderLibrary(`?used_by_agent_id=${AGENT_ID}`);
      expect(api.list.mock.lastCall[0]).toMatchObject({ usedByAgentId: AGENT_ID });
      expect(picker()).toHaveValue("Reader");
      expect(chip("used_by_agent_id")).toHaveTextContent(/Used by\s*=\s*Reader/);
    });

    it("keeps a linked agent's name, and the text being typed, when a new search has no results yet", async () => {
      // As with the real hook, a search the server hasn't answered yet has no data.
      api.agents.mockImplementation((search, open) => ({
        data: open && search === "" ? [{ id: AGENT_ID, name: "Reader" }] : undefined,
        isFetching: open && search !== "",
        isError: false,
      }));
      renderLibrary(`?used_by_agent_id=${AGENT_ID}`);
      expect(picker()).toHaveValue("Reader");
      // People type into the focused field. An Autocomplete that is not
      // focused writes the chosen name back over any text it is given.
      fireEvent.focus(picker());
      fireEvent.change(picker(), { target: { value: "Wri" } });
      await waitFor(() => expect(api.agents).toHaveBeenLastCalledWith("Wri", true));
      expect(picker()).toHaveValue("Wri");
      // Typing alone changes no filter: the request and the chip still name Reader.
      expect(api.list.mock.lastCall[0]).toMatchObject({ usedByAgentId: AGENT_ID });
      expect(chip("used_by_agent_id")).toHaveTextContent(/Used by\s*=\s*Reader/);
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
      expect(picker()).toHaveValue("");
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
    // Chips are read back from the URL, so this one names what was sent.
    expect(chip("fm:metadata.owner")).toHaveTextContent(/Owner\s*is not null/);
  });
});

describe("New skill", () => {
  it.each(["Uppercase", "-leading", "trailing-", "double--dash", "has space", "under_score", "a".repeat(65)])("rejects invalid name %s", (name) => {
    renderCreate();
    fillCreate(name);
    expect(screen.getByRole("button", { name: "Create skill" })).toBeDisabled();
    expect(screen.getByRole("textbox", { name: "Name" })).toHaveAttribute("aria-invalid", "true");
    expect(api.create).not.toHaveBeenCalled();
  });

  it("requires a description and submits a valid skill into the editor", async () => {
    renderCreate();
    expect(screen.getByRole("button", { name: "Create skill" })).toBeDisabled();
    fillCreate("a".repeat(64));
    fireEvent.click(screen.getByRole("button", { name: "Create skill" }));
    fireEvent.click(await screen.findByRole("button", { name: "Open editor" }));
    await waitFor(() => expect(window.location.pathname).toBe("/dashboard/skills/created-1/edit"));
    expect(api.create).toHaveBeenCalledWith({ name: "a".repeat(64), description: "Use when reviewing a support request for a refund.", templateId: "blank" });
  });

  it("shows server name_taken and enables retry after editing the name", async () => {
    api.create.mockRejectedValueOnce({ code: "name_taken" });
    renderCreate();
    fillCreate();
    fireEvent.click(screen.getByRole("button", { name: "Create skill" }));
    expect(await screen.findByText(/This name is already taken/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create skill" })).toBeDisabled();
    fireEvent.change(screen.getByRole("textbox", { name: "Name" }), { target: { value: "another-skill" } });
    expect(screen.getByRole("button", { name: "Create skill" })).toBeEnabled();
    expect(screen.getByRole("textbox", { name: "Description" })).toHaveValue("Use when reviewing a support request for a refund.");
  });

  it("preserves form input after a server failure", async () => {
    api.create.mockRejectedValueOnce({ code: "unavailable" });
    renderCreate();
    fillCreate();
    fireEvent.click(screen.getByRole("button", { name: "Create skill" }));
    expect(await screen.findByText(/Couldn't create this skill/)).toBeInTheDocument();
    expect(screen.getByRole("textbox", { name: "Name" })).toHaveValue("my-skill");
  });
});

describe("Import skills", () => {
  it.each(["{Enter}", " "])("opens the folder input exactly once with %s", async (key) => {
    const user = userEvent.setup();
    renderWithRouter(<ImportSkillsDialog open onClose={vi.fn()} />);
    const input = screen.getByLabelText("Choose skill folder");
    const click = vi.spyOn(input, "click").mockImplementation(() => {});
    screen.getByRole("button", { name: "Choose folder", exact: true }).focus();
    await user.keyboard(key);
    expect(click).toHaveBeenCalledOnce();
    click.mockRestore();
  });

  it("preserves folder paths and uses files multipart parts for preview and import", async () => {
    await renderImport();
    const preview = api.preview.mock.calls[0][0];
    expect(preview.getAll("files")).toHaveLength(1);
    expect(preview.get("files").name).toBe("valid-skill/SKILL.md");
    expect(preview.has("files[]")).toBe(false);
    fireEvent.click(screen.getByRole("button", { name: "Import", exact: true }));
    await screen.findByText(/1 created · 0 updated/);
    const submission = api.importSkills.mock.calls[0][0];
    expect(submission.get("files").name).toBe("valid-skill/SKILL.md");
    expect(JSON.parse(submission.get("selected"))).toEqual(["valid-skill"]);
    expect(JSON.parse(submission.get("labels"))).toEqual([]);
    expect(submission.get("acknowledge_warnings")).toBe("false");
    expect(screen.getByRole("button", { name: "Done" })).toBeInTheDocument();
  });

  it("does not select invalid or error-containing bundles", async () => {
    api.preview.mockResolvedValueOnce({ bundles: [bundle("invalid-skill", "invalid"), bundle("error-skill", "new", 0, 1), bundle("valid-skill")], rejected: [], skipped: [] });
    await renderImport();
    expect(screen.getByRole("checkbox", { name: "Select invalid-skill" })).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: "Select invalid-skill" })).not.toBeChecked();
    expect(screen.getByRole("checkbox", { name: "Select error-skill" })).toBeDisabled();
    expect(screen.getByRole("checkbox", { name: "Select valid-skill" })).toBeChecked();
    fireEvent.click(screen.getByRole("button", { name: "Import", exact: true }));
    await waitFor(() => expect(api.importSkills).toHaveBeenCalledOnce());
    expect(JSON.parse(api.importSkills.mock.calls[0][0].get("selected"))).toEqual(["valid-skill"]);
  });

  it("blocks all-invalid imports", async () => {
    api.preview.mockResolvedValueOnce({ bundles: [bundle("invalid-skill", "invalid", 0, 1)], rejected: [], skipped: [] });
    await renderImport();
    expect(screen.getByRole("button", { name: "Import", exact: true })).toBeDisabled();
  });

  it("requires warning acknowledgment only for selected bundles and resets it on selection changes", async () => {
    api.preview.mockResolvedValueOnce({ bundles: [bundle("warning-skill", "changed", 1), bundle("valid-skill")], rejected: [], skipped: [] });
    await renderImport();
    expect(screen.getByRole("button", { name: "Import", exact: true })).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: /I reviewed the warnings/ }));
    expect(screen.getByRole("button", { name: "Import", exact: true })).toBeEnabled();
    fireEvent.click(screen.getByRole("checkbox", { name: "Select valid-skill" }));
    expect(screen.getByRole("checkbox", { name: /I reviewed the warnings/ })).not.toBeChecked();
    expect(screen.getByRole("button", { name: "Import", exact: true })).toBeDisabled();
    fireEvent.click(screen.getByRole("checkbox", { name: "Select warning-skill" }));
    expect(screen.queryByRole("checkbox", { name: /I reviewed the warnings/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: "Select valid-skill" }));
    expect(screen.getByRole("button", { name: "Import", exact: true })).toBeEnabled();
  });

  it("sends the chosen label and warnings acknowledgment with the reviewed selection", async () => {
    api.preview.mockResolvedValueOnce({ bundles: [bundle("warning-skill", "changed", 1)], rejected: [], skipped: [] });
    await renderImport();
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Also label as" }));
    fireEvent.click(screen.getByRole("option", { name: "Production" }));
    expect(screen.getByText(/This moves production to each imported version/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("checkbox", { name: /I reviewed the warnings/ }));
    fireEvent.click(screen.getByRole("button", { name: "Import", exact: true }));
    await waitFor(() => expect(api.importSkills).toHaveBeenCalledOnce());
    const form = api.importSkills.mock.calls[0][0];
    expect(form.get("labels")).toBe('["production"]');
    expect(form.get("acknowledge_warnings")).toBe("true");
  });

  it("invalidates the preview when a different folder is selected", async () => {
    await renderImport();
    chooseFolder();
    expect(screen.queryByRole("checkbox", { name: "Select valid-skill" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Preview import" })).toBeEnabled();
    expect(api.importSkills).not.toHaveBeenCalled();
  });

  it("reports preview errors and permits retry", async () => {
    api.preview.mockRejectedValueOnce({ code: "import_invalid" });
    renderWithRouter(<ImportSkillsDialog open onClose={vi.fn()} />);
    chooseFolder();
    fireEvent.click(screen.getByRole("button", { name: "Preview import" }));
    expect(await screen.findByText(/Couldn't preview these files/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Preview import" })).toBeEnabled();
  });

  it("shows rejected and skipped entries, and reports partial import failures", async () => {
    api.preview.mockResolvedValueOnce({ bundles: [bundle("valid-skill")], rejected: [{ path: "nested.zip", reason: "Nested ZIPs are not supported." }], skipped: [".DS_Store"] });
    api.importSkills.mockResolvedValueOnce({ created: [], updated: [], unchanged: [], failed: [{ key: "valid-skill", name: "valid-skill", code: "name_taken", message: "The skill changed. Preview it again." }] });
    await renderImport();
    expect(screen.getByText(/nested.zip: Nested ZIPs/)).toBeInTheDocument();
    expect(screen.getByText("Skipped: .DS_Store")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Import", exact: true }));
    expect(await screen.findByText(/0 created · 0 updated · 0 up to date · 1 failed/)).toBeInTheDocument();
    expect(screen.getByText(/Successful imports are saved/)).toBeInTheDocument();
  });
});

describe("Import limits", () => {
  const MIB = 1024 * 1024;
  const dropzoneInput = () => document.querySelector('input[type="file"]:not([webkitdirectory])');
  const sized = (name, size) => {
    const file = new File(["x"], name, { type: "application/zip" });
    Object.defineProperty(file, "size", { value: size });
    return file;
  };

  it("enforces and states the bounds the server reports", async () => {
    api.limits.mockReturnValue({ data: { MAX_ZIP_BYTES: 2 * MIB, MAX_FILE_BYTES: 64 * 1024, MAX_LOOSE_FILES: 20 } });
    renderWithRouter(<ImportSkillsDialog open onClose={vi.fn()} />);
    expect(screen.getByText("ZIPs up to 2 MiB, or up to 20 loose text files. Include a SKILL.md in each skill folder.")).toBeInTheDocument();
    // 3 MiB is within the 10 MiB default, so only the reported bound rejects it.
    fireEvent.change(dropzoneInput(), { target: { files: [sized("skills.zip", 3 * MIB)] } });
    expect(await screen.findByText("Some files couldn't be selected. Each ZIP must be 2 MiB or smaller; each text file must be 64 KiB or smaller.")).toBeInTheDocument();
    expect(screen.getByText("Folder paths are preserved.")).toBeInTheDocument();
  });

  it("keeps the default for a bound the server omits", async () => {
    api.limits.mockReturnValue({ data: { MAX_LOOSE_FILES: 20 } });
    renderWithRouter(<ImportSkillsDialog open onClose={vi.fn()} />);
    expect(screen.getByText("ZIPs up to 10 MiB, or up to 20 loose text files. Include a SKILL.md in each skill folder.")).toBeInTheDocument();
    fireEvent.change(dropzoneInput(), { target: { files: [sized("skills.zip", 3 * MIB)] } });
    expect(await screen.findByText("1 file selected")).toBeInTheDocument();
    fireEvent.change(dropzoneInput(), { target: { files: [sized("large.zip", 11 * MIB)] } });
    expect(await screen.findByText("Some files couldn't be selected. Each ZIP must be 10 MiB or smaller; each text file must be 512 KiB or smaller.")).toBeInTheDocument();
  });
});

vi.mock("src/sections/skills/sources/GitHubImportPanel", () => ({ default: () => <div>GitHub draft import</div> }));

it('exposes Draft with AI only after creation succeeds', async () => {
  renderCreate();
  expect(screen.queryByRole('button', { name: 'Draft with AI' })).not.toBeInTheDocument();
  fillCreate();
  fireEvent.click(screen.getByRole('button', { name: 'Create skill' }));
  fireEvent.click(await screen.findByRole('button', { name: 'Draft with AI' }));
  expect(window.location.pathname + window.location.search).toBe('/dashboard/skills/created-1/edit?assist=draft');
});

it('gives the GitHub panel its own draft action without the upload submit', () => {
  renderWithRouter(<ImportSkillsDialog open onClose={vi.fn()} />);
  fireEvent.click(screen.getByRole('tab', { name: 'GitHub' }));
  expect(screen.getByText('GitHub draft import')).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Preview import' })).not.toBeInTheDocument();
  expect(api.importSkills).not.toHaveBeenCalled();
});

vi.mock("src/api/skills/migration", () => ({
  useMigrationPreview: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useMigrationDecision: () => ({ mutateAsync: vi.fn() }),
  useMigrationPublish: () => ({ mutateAsync: vi.fn() }),
  useMigrationPlanReload: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock("src/api/skills/testing", () => ({ useSkillV11Scope: () => ({ identity: "org:ws:user" }), useSkillTestingOptions: () => ({ data: { assistEnabled: api.assistEnabled } }) }));

it('sends reviewed aggregate release revisions for existing upload destinations', async () => {
  api.preview.mockResolvedValueOnce({ bundles: [{ ...bundle('existing', 'changed'), skillId: 'skill-1' }], rejected: [], skipped: [] });
  await renderImport();
  fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Also label as' }));
  fireEvent.click(screen.getByRole('option', { name: 'Production' }));
  await screen.findByText(/release r3/);
  fireEvent.click(screen.getByRole('button', { name: 'Import', exact: true }));
  await waitFor(() => expect(api.importSkills).toHaveBeenCalled());
  expect(JSON.parse(api.importSkills.mock.calls[0][0].get('expected_release_revisions'))).toEqual({ existing: 3 });
});

it('does not block ordinary uploads when the selected production move is forbidden', async () => {
  api.canMove = false;
  api.preview.mockResolvedValueOnce({ bundles: [{ ...bundle('existing', 'changed'), skillId: 'skill-1' }], rejected: [], skipped: [] });
  await renderImport();
  fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Also label as' }));
  fireEvent.click(screen.getByRole('option', { name: 'Production' }));
  await screen.findByText(/An admin must move protected production/);
  expect(screen.getByRole('button', { name: 'Import', exact: true })).toBeDisabled();
  fireEvent.mouseDown(screen.getByRole('combobox', { name: 'Also label as' }));
  fireEvent.click(screen.getByRole('option', { name: 'None' }));
  expect(screen.getByRole('button', { name: 'Import', exact: true })).toBeEnabled();
});

it('hides the new-skill AI entry, and its explanation, when AI drafting is off for the workspace', async () => {
  api.assistEnabled = false;
  renderCreate();
  fillCreate();
  fireEvent.click(screen.getByRole('button', { name: 'Create skill' }));
  expect(await screen.findByRole('button', { name: 'Open editor' })).toBeEnabled();
  expect(screen.queryByRole('button', { name: 'Draft with AI' })).not.toBeInTheDocument();
  expect(screen.queryByText('AI drafting is off for this workspace')).not.toBeInTheDocument();
});

it('keeps the new-skill AI entry disabled, with its reason, when only permission is missing', async () => {
  api.create.mockResolvedValue({ id: 'created-1', permissions: { canRunTests: false } });
  renderCreate();
  fillCreate();
  fireEvent.click(screen.getByRole('button', { name: 'Create skill' }));
  expect(await screen.findByRole('button', { name: 'Draft with AI' })).toBeDisabled();
  expect(screen.getByText('You need test permissions to use AI assistance.')).toBeInTheDocument();
});

it('supports the filtered-empty state preview without presenting a first-run library', () => {
  api.list.mockReturnValue(listResult());
  renderLibrary('?state=filtered-empty');
  expect(screen.getByText('No skills match your filters')).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Clear filters' })).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'New skill', exact: true })).toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Create your first skill' })).not.toBeInTheDocument();
});


describe('library access presentation', () => {
  it('omits create and import destinations for viewers', () => {
    api.isViewer = true;
    renderLibrary();
    expect(screen.queryByRole('button', { name: 'New skill' })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Import', exact: true })).not.toBeInTheDocument();
  });
  it('gives a viewer an actionable first-run explanation without creation controls', () => {
    api.isViewer = true;
    api.list.mockReturnValue(listResult({ results: [], count: 0, stats: { total: 0 } }));
    renderLibrary();
    expect(screen.getByText('No skills yet.')).toBeInTheDocument();
    expect(screen.getByText('Ask a workspace member to create one.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Create your first skill' })).not.toBeInTheDocument();
  });
  it('keeps member creation and disables archive using server permission', async () => {
    api.canArchive = false;
    renderLibrary();
    expect(screen.getByRole('button', { name: 'New skill' })).toBeEnabled();
    fireEvent.click(screen.getByRole('button', { name: 'Actions for support-policy' }));
    expect(screen.getByRole('menuitem', { name: 'Archive' })).toHaveAttribute('aria-disabled', 'true');
    expect(screen.getByText("You can't archive this skill. Ask a workspace admin.")).toBeInTheDocument();
  });
  it('distinguishes an invalid page response from a network error', () => {
    api.list.mockReturnValue({ isError: true, error: { response: { status: 404 } }, refetch: api.refetch });
    renderLibrary('?page=99');
    expect(screen.getByText("This page is no longer available")).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Go to first page' }));
    expect(new URLSearchParams(window.location.search).get('page')).toBe('1');
  });
});

it.each([
  { statusCode: 404, detail: 'Invalid page.' },
  { response: { status: 400, data: { page: ['Invalid page.'] } } },
  { status: 422, detail: { page: ['Out of range.'] } },
  { statusCode: 400, errors: { page: ['Invalid page.'] } },
  { statusCode: 422, details: { page: ['Invalid page.'] } },
])('recovers from page errors without losing filters: %j', (error) => {
  api.list.mockReturnValue({ isError: true, error });
  renderLibrary('?page=9&search=policy&tag=support&label=production&sort=name&order=asc');
  expect(screen.getByText('This page is no longer available')).toBeVisible();
  expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole('button', { name: 'Go to first page' }));
  expect(api.list).toHaveBeenLastCalledWith(expect.objectContaining({ page: 1, search: 'policy', tag: 'support', label: 'production', sort: 'name', order: 'asc' }));
});
it.each([{ statusCode: 500 }, { status: 422, detail: { label: ['Invalid label'] } }, new Error('Network error')])('keeps Retry for non-page failures: %j', (error) => {
  api.list.mockReturnValue({ isError: true, error, refetch: api.refetch });
  renderLibrary('?page=9');
  expect(screen.queryByText('This page is no longer available')).not.toBeInTheDocument();
  expect(screen.getByRole('button', { name: /Retry/i })).toBeVisible();
});


describe("library recipe (UX iteration 3, LIB3)", () => {
  it("keeps the header primary contained and offers an outlined Go to first page that says filters are kept", () => {
    api.list.mockReturnValue(listResult({ results: [], count: 25, totalPages: 1 }));
    renderLibrary("?page=9&search=policy");
    expect(screen.getByText("Your filters are kept.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Go to first page" })).toHaveClass("MuiButton-outlined");
    expect(screen.getByRole("button", { name: "New skill" })).toHaveClass("MuiButton-contained");
  });
  it("reads pagination as from-to of total, like Agent contexts", () => {
    api.list.mockReturnValue(listResult({ count: 82, totalPages: 4 }));
    renderLibrary();
    expect(screen.getByText("1–25 of 82")).toBeVisible();
    expect(screen.queryByText(/^Page \d+ of/)).not.toBeInTheDocument();
  });
  it("renders stacked cards below sm with the filters full width", () => {
    vi.stubGlobal("matchMedia", (query) => ({ matches: /max-width/.test(query), media: query, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} }));
    try {
      renderLibrary();
      const list = screen.getByRole("list", { name: "Skills" });
      const card = within(list).getByRole("listitem");
      expect(within(card).getByRole("link", { name: "support-policy" })).toHaveAttribute("href", "/dashboard/skills/skill-1");
      expect(card).toHaveTextContent(/Production v2 · Latest v3 · /);
      expect(within(card).getByRole("button", { name: "Actions for support-policy" })).toBeVisible();
      expect(screen.queryByRole("grid")).not.toBeInTheDocument();
      fireEvent.click(within(card).getByText("Use when answering customer refund questions."));
      expect(window.location.pathname).toBe("/dashboard/skills/skill-1");
    } finally { vi.unstubAllGlobals(); }
  });
});

describe("one import footer (UX iteration 3, LIB2)", () => {
  const footerButtons = () => screen.getAllByRole("button").filter((button) => ["Cancel", "Preview import", "Import", "Done"].includes(button.textContent));
  it("keeps the reason on the left, then Cancel, then the frozen primary on the right, on the Upload tab", () => {
    renderWithRouter(<ImportSkillsDialog open onClose={vi.fn()} />);
    const reason = screen.getByText("Choose a file or folder first");
    const [cancel, primary] = footerButtons();
    expect(cancel).toHaveTextContent("Cancel");
    expect(primary).toHaveTextContent("Preview import");
    expect(primary).toBeDisabled();
    expect(primary).toHaveAccessibleDescription("Choose a file or folder first");
    expect(reason.compareDocumentPosition(cancel) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
    chooseFolder();
    expect(screen.queryByText("Choose a file or folder first")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Preview import" })).toBeEnabled();
  });
  it("shows why Import is unavailable after the preview, in the same footer", async () => {
    api.preview.mockResolvedValueOnce({ bundles: [bundle("warning-skill", "changed", 1)], rejected: [], skipped: [] });
    await renderImport();
    expect(screen.getByRole("button", { name: "Import", exact: true })).toBeDisabled();
    expect(screen.getByText("Review the warnings to continue")).toBeVisible();
    fireEvent.click(screen.getByRole("checkbox", { name: /I reviewed the warnings/ }));
    expect(screen.queryByText("Review the warnings to continue")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Import", exact: true })).toBeEnabled();
  });
  it("offers one Preview import on From another tool, in the footer, never in the body", () => {
    renderWithRouter(<ImportSkillsDialog open onClose={vi.fn()} initialTab="migration" />);
    const previews = screen.getAllByRole("button", { name: "Preview import", exact: true });
    expect(previews).toHaveLength(1);
    expect(previews[0]).toBeDisabled();
    expect(screen.getByText("Choose a file or folder first")).toBeVisible();
    expect(screen.getAllByRole("button", { name: "Cancel" })).toHaveLength(1);
  });
  it("keeps GitHub to Cancel only, since that panel owns its draft action", () => {
    renderWithRouter(<ImportSkillsDialog open onClose={vi.fn()} />);
    fireEvent.click(screen.getByRole("tab", { name: "GitHub" }));
    expect(screen.getAllByRole("button", { name: "Cancel" })).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Preview import" })).not.toBeInTheDocument();
  });
});

describe("Archived skills (UX iteration 5, LIB1)", () => {
  const LABELS_CHANGED = "The labels changed since you opened this. Review again.";
  const archived = (overrides = {}) => ({
    id: "archived-1", name: "refund-policy", description: "Use when reviewing refund requests.", latestVersion: 2, releaseRevision: 5,
    archivedAt: "2026-11-10T09:30:00Z", labels: [{ name: "production", version: 1 }], ...overrides,
  });
  const review = (overrides = {}) => ({ subjectId: "archived-1", releaseRevision: 5, reviewFingerprint: `sha256:${"a".repeat(64)}`, labels: [{ name: "production", version: 1, isProtected: true }], blocked: false, blockers: [], ...overrides });
  const scopeKey = "org:workspace:admin";
  const page = (results = [archived()]) => ({ scopeKey, data: { results, count: results.length, page: 1, pageSize: 25 }, isLoading: false, refetch: vi.fn() });
  const handlers = (overrides = {}) => ({ onReview: vi.fn().mockResolvedValue(review()), onRestore: vi.fn().mockResolvedValue({ id: "archived-1" }), onOpenSkill: vi.fn(), onBack: vi.fn(), canRestore: true, ...overrides });
  const show = (props = {}) => renderWithRouter(<ArchivedSkillsView scopeKey={scopeKey} query={page()} {...handlers()} {...props} />, { route: "/dashboard/skills/archived" });

  it("lists archived skills with the labels that come back, the latest version and when it was archived", () => {
    show();
    expect(screen.getByRole("heading", { name: "Archived skills" })).toBeVisible();
    expect(screen.getByText("Restore a skill to bring back its versions, labels and history.")).toBeVisible();
    const table = within(screen.getByRole("table", { name: "Archived skills" }));
    for (const name of ["Skill", "Labels", "Latest", "Archived"]) expect(table.getByRole("columnheader", { name })).toBeInTheDocument();
    expect(table.getByText("refund-policy")).toBeVisible();
    expect(table.getByText("Use when reviewing refund requests.")).toBeVisible();
    expect(table.getByText("Production v1")).toBeVisible();
    expect(table.getByText("v2")).toBeVisible();
    expect(table.getByRole("time")).toHaveAttribute("datetime", "2026-11-10T09:30:00.000Z");
    expect(screen.queryByText("archived-1")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Inspect history/ })).not.toBeInTheDocument();
  });

  it("shows a dash when no time or labels are reported", () => {
    show({ query: page([archived({ archivedAt: null, labels: [] })]) });
    expect(screen.getAllByText("—")).toHaveLength(2);
  });

  it("restores after a fresh review, says so, and offers Open skill", async () => {
    const props = handlers();
    show(props);
    fireEvent.click(screen.getByRole("button", { name: "Restore refund-policy" }));
    const dialog = within(await screen.findByRole("dialog", { name: "Restore refund-policy" }));
    expect(props.onReview).toHaveBeenCalledWith(expect.objectContaining({ id: "archived-1" }));
    expect(dialog.getByText("production v1")).toBeVisible();
    expect(dialog.getByTestId("can-act")).toHaveTextContent("true");
    fireEvent.click(dialog.getByRole("button", { name: "Confirm restore" }));
    await waitFor(() => expect(props.onRestore).toHaveBeenCalledTimes(1));
    const [skill, input, options] = props.onRestore.mock.calls[0];
    expect(skill.id).toBe("archived-1");
    expect(input).toEqual({ expectedReleaseRevision: 5, note: "", expectedReviewFingerprint: `sha256:${"a".repeat(64)}` });
    expect(options.idempotencyKey).toMatch(/^[0-9a-f-]{36}$/);
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalledWith("refund-policy restored", expect.objectContaining({ variant: "success" })));
    const action = enqueueSnackbar.mock.calls.at(-1)[1].action;
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    renderWithRouter(action("key"));
    fireEvent.click(screen.getByRole("button", { name: "Open skill" }));
    expect(props.onOpenSkill).toHaveBeenCalledWith(expect.objectContaining({ id: "archived-1" }));
  });

  it("blocks Restore while a live skill uses the name, and says what to do", async () => {
    show(handlers({ onReview: vi.fn().mockResolvedValue(review({ blocked: true, blockers: ["A live skill already uses this name. Rename or archive that skill first."] })) }));
    fireEvent.click(screen.getByRole("button", { name: "Restore refund-policy" }));
    const dialog = within(await screen.findByRole("dialog"));
    expect(dialog.getByText("A live skill already uses this name. Rename or archive that skill first.")).toBeVisible();
    expect(dialog.getByRole("button", { name: "Confirm restore" })).toBeDisabled();
  });

  it("closes the review and asks for a new one when the labels changed (impact_changed)", async () => {
    const onReview = vi.fn().mockResolvedValue(review());
    const onRestore = vi.fn().mockRejectedValue({ code: "impact_changed", statusCode: 409 });
    show(handlers({ onReview, onRestore }));
    fireEvent.click(screen.getByRole("button", { name: "Restore refund-policy" }));
    fireEvent.click(within(await screen.findByRole("dialog")).getByRole("button", { name: "Confirm restore" }));
    expect(await screen.findByText(LABELS_CHANGED)).toBeVisible();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    // Review again loads the labels from the server once more and starts from an empty acknowledgment.
    fireEvent.click(screen.getByRole("button", { name: "Restore refund-policy" }));
    await screen.findByRole("dialog");
    expect(onReview).toHaveBeenCalledTimes(2);
    expect(screen.queryByText(LABELS_CHANGED)).not.toBeInTheDocument();
  });

  it("repeats one restore with the same key after an unknown outcome", async () => {
    const onRestore = vi.fn().mockRejectedValueOnce(new Error("Network Error")).mockResolvedValueOnce({ id: "archived-1" });
    show(handlers({ onRestore }));
    fireEvent.click(screen.getByRole("button", { name: "Restore refund-policy" }));
    const dialog = within(await screen.findByRole("dialog"));
    fireEvent.click(dialog.getByRole("button", { name: "Confirm restore" }));
    await waitFor(() => expect(onRestore).toHaveBeenCalledTimes(1));
    fireEvent.click(dialog.getByRole("button", { name: "Retry restore" }));
    await waitFor(() => expect(onRestore).toHaveBeenCalledTimes(2));
    expect(onRestore.mock.calls[1][2].idempotencyKey).toBe(onRestore.mock.calls[0][2].idempotencyKey);
    expect(onRestore.mock.calls[1][1]).toEqual(onRestore.mock.calls[0][1]);
  });

  it("keeps Restore off for anyone who can't act", () => {
    show(handlers({ canRestore: false }));
    expect(screen.getByRole("button", { name: "Restore refund-policy" })).toBeDisabled();
  });

  it("has a skeleton, an error with Retry, an empty state and a workspace-admin message", () => {
    const view = show({ query: { scopeKey, isLoading: true } });
    expect(screen.getByLabelText("Loading archived skills")).toBeInTheDocument();
    view.unmount();
    const refetch = vi.fn();
    const failed = show({ query: { scopeKey, error: { statusCode: 500 }, refetch } });
    expect(screen.getByText("Couldn't load archived skills.")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(refetch).toHaveBeenCalledTimes(1);
    failed.unmount();
    const empty = show({ query: page([]) });
    expect(screen.getByText("No archived skills")).toBeVisible();
    expect(screen.getByText("Skills you archive appear here. Restoring brings back their versions, labels and history.")).toBeVisible();
    empty.unmount();
    show({ query: { scopeKey, error: { response: { status: 403 } } } });
    expect(screen.getByText("Only workspace or organization admins can see archived skills.")).toBeVisible();
    expect(screen.queryByRole("button", { name: /^Restore/ })).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Back to skills" }));
  });

  it("pages 25 at a time", () => {
    const onPageChange = vi.fn();
    show({ query: { scopeKey, data: { results: [archived()], count: 60, page: 1, pageSize: 25 } }, onPageChange });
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
  const loadedCells = () => [...document.querySelectorAll('.MuiDataGrid-cell[data-field="loaded7d"]')].map((cell) => cell.textContent);
  afterEach(() => setSkillTracesOverride(null));

  it("adds the column beside Fetched, with the count and the short move state", () => {
    setSkillTracesOverride(true);
    api.list.mockReturnValue(listResult({ results: [runtimeSkill({ loaded_7d: 1204, move: { verdict: "watching", to_version: 4 } })] }));
    renderLibrary();
    expect(screen.getAllByText("Fetched (7 days)").length).toBeGreaterThan(0);
    expect(screen.getAllByText("Loaded (7 days)").length).toBeGreaterThan(0);
    expect(loadedCells()).toEqual(["1,204v4 · watching"]);
    expect(screen.getByText("v4 · watching")).toBeInTheDocument();
  });

  it("says it can't record loads yet for null, and shows 0 when consumers can record but none arrived", () => {
    setSkillTracesOverride(true);
    api.list.mockReturnValue(listResult({ results: [
      runtimeSkill({ loaded_7d: null }),
      { ...runtimeSkill({ loaded_7d: 0 }), id: "skill-2", name: "tone" },
    ] }));
    renderLibrary();
    expect(screen.getByLabelText("Can't record loads yet")).toHaveTextContent("—");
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
    api.list.mockReturnValue(listResult({ results: [runtimeSkill({ loaded_7d: 31 })] }));
    vi.stubGlobal("matchMedia", (query) => ({ matches: /max-width/.test(query), media: query, addEventListener() {}, removeEventListener() {}, addListener() {}, removeListener() {} }));
    try {
      renderLibrary();
      const card = within(screen.getByRole("list", { name: "Skills" })).getByRole("listitem");
      expect(card).toHaveTextContent("Loaded (7 days)31");
    } finally { vi.unstubAllGlobals(); }
  });

  it("renders nothing from the runtime column with the flag off", () => {
    setSkillTracesOverride(false);
    api.list.mockReturnValue(listResult({ results: [runtimeSkill({ loaded_7d: 1204 })] }));
    renderLibrary();
    expect(screen.queryByText("Loaded (7 days)")).not.toBeInTheDocument();
    expect(loadedCells()).toEqual([]);
    expect(screen.queryByText("1,204")).not.toBeInTheDocument();
  });
});
