import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, renderWithRouter, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { endpoints } from "src/api/skills/endpoints";
import LabelHistoryDrawer, { howItWentHref, rollbackRows } from "./LabelHistoryDrawer";
import { setSkillTracesOverride } from "src/sections/skills/runtime/skillTracesFlag";

const rollback = vi.hoisted(() => ({ available: vi.fn(() => false), preview: vi.fn() }));
vi.mock("src/api/skills/endpoints", async (importOriginal) => ({
  ...(await importOriginal()),
  labelRollbackAvailable: rollback.available,
}));
vi.mock("src/api/skills/rollback", () => ({
  useLabelRollbackPreview: rollback.preview,
  useRollbackLabel: () => ({ mutateAsync: vi.fn(), reset: vi.fn(), isPending: false, error: null }),
  useCheckRollbackOutcome: () => ({ mutateAsync: vi.fn(), reset: vi.fn(), isPending: false, error: null }),
  useRollbackSubmission: () => ({ read: () => null, keep: vi.fn(), clear: vi.fn() }),
}));
vi.mock("src/api/skills/review-authoring", () => ({
  useReviewOptions: () => ({ data: { recipients: [{ id: "reviewer-2", name: "Sam Rivera" }] }, isLoading: false, error: null, refetch: vi.fn() }),
}));
vi.mock("src/utils/axios", () => ({ default: { get: vi.fn() } }));
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => ({ authenticated: true, user: { id: "reviewer" } }) }));
vi.mock("src/contexts/OrganizationContext", () => ({ useOrganization: () => ({ currentOrganizationId: "org-a", isReady: true }) }));
vi.mock("src/contexts/WorkspaceContext", () => ({ useWorkspace: () => ({ currentWorkspaceId: "ws-a", isReady: true }) }));
const headers = { "X-Organization-Id": "org-a", "X-Workspace-Id": "ws-a" };
vi.mock("src/components/iconify", () => ({ default: () => null }));
const skill = { id: "skill-1", name: "release-review" };
const events = [
  { label: "production", from_version: 2, to_version: null, actor: null, note: "Retired", created_at: "2026-11-03T12:00:00Z" },
  { label: "production", from_version: 1, to_version: 2, actor: { name: "Release bot", kind: "api_key" }, note: "Reviewed", created_at: "2026-11-02T12:00:00Z" },
  { label: "production", from_version: null, to_version: 1, actor: { name: "Test author", kind: "user" }, note: "Initial promotion", created_at: "2026-11-01T12:00:00Z" },
];
const response = (results = events, page = 1, count = 3) => ({ data: { result: { results, count, page, page_size: 25, total_pages: Math.ceil(count / 25) } } });
function show(props = {}, route = "/") {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false, gcTime: 0 } } });
  const view = (overrides) => <QueryClientProvider client={client}><LabelHistoryDrawer open onClose={vi.fn()} skill={skill} {...overrides} /></QueryClientProvider>;
  const rendered = renderWithRouter(view(props), { route });
  return { ...rendered, client, update: (overrides) => rendered.rerender(view(overrides)) };
}
beforeEach(() => {
  vi.clearAllMocks();
  rollback.available.mockReturnValue(false);
  axios.get.mockResolvedValue(response());
});

describe("LabelHistoryDrawer", () => {
  it("renders assignment, promotion, removal and actors", async () => {
    const onClose = vi.fn();
    show({ label: "production", onClose });
    expect(await screen.findByText("production: v2 → Removed")).toBeInTheDocument();
    expect(screen.getByText("production: v1 → v2")).toBeInTheDocument();
    expect(screen.getByText("production: Not set → v1")).toBeInTheDocument();
    expect(screen.getByText(/Release bot \(API key\)/)).toBeInTheDocument();
    expect(screen.getByText(/Unknown actor/)).toBeInTheDocument();
    expect(axios.get).toHaveBeenCalledWith(endpoints.labelHistory(skill.id), { params: { label: "production", page: 1, page_size: 25 }, signal: expect.any(AbortSignal), headers });
    fireEvent.click(screen.getByRole("button", { name: "Close label history" }));
    expect(onClose).toHaveBeenCalledOnce();
  });

  it("distinguishes a filtered empty result and restores all label changes", async () => {
    axios.get.mockImplementation((_url, { params }) => Promise.resolve(response(params.label === 'staging' ? [] : events)));
    show({ label: 'staging' });
    expect(await screen.findByText('No changes to staging.')).toBeInTheDocument();
    expect(screen.queryByText('No label changes yet')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Show all labels' }));
    expect(await screen.findByText('production: v1 → v2')).toBeInTheDocument();
    expect(axios.get.mock.lastCall[1].params.label).toBeUndefined();
  });

  it("does not fetch history while closed", () => {
    show({ open: false });
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("fetches the 26th event with the same label and distinct cached page, and returns to newer changes", async () => {
    const latest = Array.from({ length: 25 }, (_, index) => ({ ...events[0], note: `Recent change ${index}` }));
    axios.get.mockImplementation((_url, { params }) => Promise.resolve(response(params.page === 1 ? latest : [events[2]], params.page, 26)));
    const { client } = show({ label: "production" });
    await screen.findByText("Recent change 24");
    expect(screen.queryByText("Initial promotion")).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Older changes" }));
    expect(await screen.findByText("Initial promotion")).toBeInTheDocument();
    expect(screen.queryByText("Recent change 24")).not.toBeInTheDocument();
    expect(axios.get).toHaveBeenLastCalledWith(endpoints.labelHistory(skill.id), { params: { label: "production", page: 2, page_size: 25 }, signal: expect.any(AbortSignal), headers });
    expect(client.getQueryCache().getAll().map((query) => query.queryKey)).toContainEqual(["skills", "v11", "org-a", "ws-a", "reviewer", "legacy", skill.id, "labelHistory", "production", { page: 2, pageSize: 25 }]);
    expect(screen.getByRole("button", { name: "Older changes" })).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Newer changes" }));
    expect(await screen.findByText("Recent change 24")).toBeInTheDocument();
  });

  it("shows a loading state, retries the failed older page and resets on close or label change", async () => {
    let rejectOlder;
    axios.get.mockImplementation((_url, { params }) => params.page === 1 ? Promise.resolve(response(events, 1, 26)) : new Promise((_resolve, reject) => { rejectOlder = reject; }));
    const view = show({ label: "production" });
    await screen.findByText("Retired");
    fireEvent.click(screen.getByRole("button", { name: "Older changes" }));
    expect(screen.getByRole("progressbar", { name: "Loading label history" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Older changes" })).toBeDisabled();
    await waitFor(() => expect(rejectOlder).toBeTypeOf("function"));
    rejectOlder(new Error("Offline"));
    await screen.findByText("Couldn't load label history.");
    axios.get.mockImplementation((_url, { params }) => Promise.resolve(response(events, params.page, 26)));
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    await screen.findByText("Retired");
    expect(axios.get.mock.lastCall[1].params).toMatchObject({ label: "production", page: 2 });
    view.update({ label: "staging" });
    await waitFor(() => expect(axios.get.mock.lastCall[1].params).toMatchObject({ label: "staging", page: 1 }));
    await screen.findByText("Retired");
    fireEvent.click(screen.getByRole("button", { name: "Older changes" }));
    await screen.findByText("Page 2 of 2");
    view.update({ open: false, label: "staging" });
    view.update({ open: true, label: "staging" });
    await screen.findByText("Page 1 of 2");
  });

  it("shows the recorded outcome on any watched label's move, including a protected canary", async () => {
    const consequence = (outcome, windowComplete = true) => ({
      outcome, verdict: outcome === "regressed" ? "worse" : "no_change", window_hours: 24, window_complete: windowComplete,
      trigger: null, evidence: { before_traces: 40, after_traces: 35, agents: 2, truncated: false }, evaluated_at: "2026-11-04T12:00:00Z",
    });
    axios.get.mockResolvedValue(response([
      { event_id: "event-c", label: "canary", from_version: 1, to_version: 2, actor: null, note: "", created_at: "2026-11-03T12:00:00Z", consequence: consequence("regressed") },
      { event_id: "event-p", label: "production", from_version: 1, to_version: 2, actor: null, note: "", created_at: "2026-11-02T12:00:00Z", consequence: consequence("held") },
      { event_id: "event-s", label: "staging", from_version: 1, to_version: 2, actor: null, note: "", created_at: "2026-11-01T12:00:00Z", consequence: null },
    ]));
    show();
    expect(await screen.findByText("canary: v1 → v2")).toBeInTheDocument();
    expect(screen.getByText("Recorded: worse after the move")).toBeInTheDocument();
    expect(screen.getByText("Recorded: held after the move")).toBeInTheDocument();
    expect(document.querySelectorAll('[data-line="consequence"]')).toHaveLength(2);
  });

  describe("rolling back from a history row", () => {
    const regressed = { outcome: "regressed", verdict: "worse", window_hours: 24, window_complete: true, trigger: null, evidence: { before_traces: 40, after_traces: 35, agents: 2, truncated: false }, evaluated_at: "2026-11-04T12:00:00Z" };
    const CANARY_PREVIEW = {
      eventId: "event-c",
      label: "canary",
      isProtected: true,
      path: "release_request",
      from: { version: 2, versionId: "v2", digest: `sha256:${"2".repeat(64)}` },
      to: { version: 1, versionId: "v1", digest: `sha256:${"1".repeat(64)}` },
      expectedVersion: 2,
      releaseRevision: 9,
      consequence: { outcome: "regressed", windowComplete: true },
      canRollback: true,
      reason: null,
      release: { packet: { subject_id: "skill-1", transition: { label: "canary", version: 1, expected_version: 2 } }, fingerprint: `sha256:${"f".repeat(64)}` },
    };

    it("opens a previewed rollback of a regressed protected canary move, sent for review", async () => {
      rollback.available.mockReturnValue(true);
      rollback.preview.mockReturnValue({ data: CANARY_PREVIEW, isPending: false, isError: false, fetchStatus: "idle", error: null, refetch: vi.fn() });
      axios.get.mockResolvedValue(response([
        { event_id: "event-c", label: "canary", from_version: 1, to_version: 2, actor: null, note: "", created_at: "2026-11-03T12:00:00Z", consequence: regressed },
        { event_id: "event-p", label: "production", from_version: 1, to_version: 2, actor: null, note: "", created_at: "2026-11-02T12:00:00Z", consequence: { ...regressed, outcome: "held", verdict: "no_change" } },
      ]));
      show();
      // Only the regressed canary move offers it; the held production move does not.
      const actions = await screen.findAllByRole("button", { name: "Roll back to v1" });
      expect(actions).toHaveLength(1);
      fireEvent.click(actions[0]);
      expect(rollback.preview).toHaveBeenLastCalledWith("skill-1", { label: "canary", eventId: "event-c" });
      expect(await screen.findByText("Canary points to v2. Rolling back points it to v1 again.")).toBeInTheDocument();
      expect(screen.getByText(/Canary is protected\. This sends a rollback request/)).toBeInTheDocument();
      expect(screen.getByRole("button", { name: "Request rollback to v1" })).toBeInTheDocument();
    });

    it("offers nothing before the server serves the rollback route", async () => {
      axios.get.mockResolvedValue(response([
        { event_id: "event-c", label: "canary", from_version: 1, to_version: 2, actor: null, note: "", created_at: "2026-11-03T12:00:00Z", consequence: regressed },
      ]));
      show();
      await screen.findByText("canary: v1 → v2");
      expect(screen.queryByRole("button", { name: /Roll back/ })).toBeNull();
    });

    it("offers only each label's newest move, and only on the first page", () => {
      const move = (eventId, label, from, to, outcome) => ({ eventId, label, fromVersion: from, toVersion: to, consequence: outcome ? { outcome } : null });
      const rows = [
        move("c3", "canary", 2, 3, null),
        move("c2", "canary", 1, 2, "regressed"),
        move("p2", "production", 1, 2, "regressed"),
        move("s2", "staging", null, 1, "regressed"),
      ];
      expect(rollbackRows(rows, 1)).toEqual(new Set(["p2"]));
      expect(rollbackRows(rows, 2)).toEqual(new Set());
    });
  });

  it.each(["loading", "error", "empty"])("shows the %s preview", (state) => {
    show({}, `/?state=${state}`);
    const text = { loading: "Loading label history", error: "Couldn't load label history.", empty: "No label changes yet" };
    expect(state === "loading" ? screen.getByRole("progressbar", { name: text[state] }) : screen.getByText(text[state])).toBeInTheDocument();
  });

  describe("How it went (skillTraces)", () => {
    afterEach(() => setSkillTracesOverride(null));

    it("links a production move that names its event to the move card", () => {
      expect(howItWentHref("skill-1", { label: "production", toVersion: 2, eventId: "event-1" })).toBe("/dashboard/skills/skill-1?tab=runtime&move=event-1&window=24h");
      expect(howItWentHref("skill-1", { label: "production", toVersion: 2, id: "event-2" })).toBe("/dashboard/skills/skill-1?tab=runtime&move=event-2&window=24h");
      expect(howItWentHref("skill-1", { label: "staging", toVersion: 2, eventId: "event-1" })).toBeNull();
      expect(howItWentHref("skill-1", { label: "production", toVersion: null, eventId: "event-1" })).toBeNull();
      expect(howItWentHref("skill-1", { label: "production", toVersion: 2 })).toBeNull();
    });

    it("links repeated moves to the same version to their distinct history events", async () => {
      const keys = ['58797dc1-8857-4ff5-8ea2-65694fce6bbb', 'ef4b8336-57e4-4caf-8654-cf4da20bb40e'];
      axios.get.mockResolvedValue(response(keys.map(event_id => ({ ...events[1], event_id }))));
      setSkillTracesOverride(true);
      show({ label: 'production' });
      const links = await screen.findAllByRole('link', { name: 'How it went' });
      expect(links.map(link => link.getAttribute('href'))).toEqual(keys.map(id => `/dashboard/skills/skill-1?tab=runtime&move=${id}&window=24h`));
    });

    it("adds nothing with the flag off or with an older response missing event ids", async () => {
      setSkillTracesOverride(false);
      const view = show({ label: "production" });
      await screen.findByText("production: v1 → v2");
      expect(screen.queryByRole("link", { name: "How it went" })).not.toBeInTheDocument();
      view.unmount();
      setSkillTracesOverride(true);
      show({ label: "production" });
      await screen.findByText("production: v1 → v2");
      expect(screen.queryByRole("link", { name: "How it went" })).not.toBeInTheDocument();
    });
  });
});
