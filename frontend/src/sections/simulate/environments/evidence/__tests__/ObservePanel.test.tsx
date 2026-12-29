import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import axios from "src/utils/axios";
import { EVIDENCE_REQUEST_TIMEOUT_MS } from "src/api/simulate-environments/evidenceImports";
import {
  ENV,
  ENVS,
  IMPORT,
  IMPORTS,
  PROJECT,
  peek,
  renderWithQuery,
  review,
  serve,
  sessionPage,
  type Routes,
} from "./evidenceTestKit";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects: async () => [
    { id: PROJECT, name: "Support prod" },
    { id: "other-project", name: "Staging" },
  ],
}));
const navigate = vi.hoisted(() => vi.fn());
vi.mock("react-router-dom", async (importOriginal) => ({
  ...((await importOriginal()) as object),
  useNavigate: () => navigate,
}));

const { default: ObservePanel } = await import("../ObservePanel");

// A2: "From production" inside the Add scenarios drawer. The environment's
// agent names the Observe project; the person picks sessions here, sets the
// draft, and nothing leaves the drawer.

const AGENT = "/simulate/agent-definitions/agent-1/";
const EDIT = `/simulate/api/harness-environments/${ENV.id}/observability/`;
const SESSIONS = "/tracer/trace-session/list_sessions/";
const PEEK = `${ENVS}evidence-sources/peek/`;
const ENV_PATH = `/dashboard/simulate/environments/${ENV.id}`;

const agent = (overrides = {}) => ({
  result: {
    id: "agent-1",
    agent_name: "Support agent",
    agent_kind: "source",
    observe_project: { id: PROJECT, name: "Support prod" },
    ...overrides,
  },
});
const ROWS = [
  { id: "s1aaaaaa-0000", message: "Where is my refund?" },
  { id: "s2bbbbbb-0000", message: "Change my address" },
  { id: "s3cccccc-0000", message: "Cancel my plan" },
];

// What each list read asked for, parsed.
const listFilters = (post: ReturnType<typeof serve>["post"]) =>
  post.mock.calls
    .filter(([url]) => url === SESSIONS)
    .map(([, body]) => JSON.parse((body as { filters: string }).filters));

const show = (routes: Routes = {}, preselected = null as unknown) => {
  const calls = serve(axios, {
    [`GET ${AGENT}`]: agent(),
    [`POST ${SESSIONS}`]: sessionPage(ROWS),
    ...routes,
  });
  const onCreated = vi.fn();
  const onSelectSource = vi.fn();
  renderWithQuery(
    <ObservePanel
      env={ENV}
      preselected={preselected as never}
      onCreated={onCreated}
      onSelectSource={onSelectSource}
      onClose={vi.fn()}
      footer={document.body}
    />,
  );
  return { ...calls, onCreated, onSelectSource };
};

const pickBox = (id: string) =>
  screen.getByRole("checkbox", { name: `Pick session ${id.slice(0, 8)}` });

beforeEach(() => {
  vi.restoreAllMocks();
  navigate.mockReset();
  window.history.pushState({}, "", `${ENV_PATH}?tab=scenarios`);
});

describe("ObservePanel", () => {
  it("lists the linked project's sessions for the last 7 days", async () => {
    const { post } = show();

    expect(await screen.findByText("Where is my refund?")).toBeInTheDocument();
    expect(
      screen.getByText(
        "Observe project Support prod · pick the exact sessions — personal data is replaced before anything is saved",
      ),
    ).toBeInTheDocument();
    expect(screen.getByTestId("observe-count")).toHaveTextContent(
      "3 sessions in this range",
    );
    const [first] = listFilters(post);
    expect(first).toEqual([
      expect.objectContaining({
        column_id: "created_at",
        filter_config: expect.objectContaining({ filter_op: "between" }),
      }),
    ]);
    expect(post.mock.calls[0][1]).toMatchObject({ project_id: PROJECT });
    expect(
      screen.getByRole("button", { name: "Pick sessions" }),
    ).toBeDisabled();
  });

  it("sends the search as a filter beside the date", async () => {
    const { post } = show();
    await screen.findByText("Where is my refund?");

    fireEvent.change(
      screen.getByRole("textbox", { name: "Search by id, name or message" }),
      { target: { value: "refund" } },
    );

    await waitFor(
      () =>
        expect(listFilters(post).at(-1)).toEqual(
          expect.arrayContaining([
            expect.objectContaining({ column_id: "created_at" }),
            {
              column_id: "first_message",
              filter_config: {
                filter_type: "text",
                filter_op: "contains",
                filter_value: "refund",
              },
            },
          ]),
        ),
      { timeout: 2000 },
    );
  });

  it("peeks at a session under its row and opens Observe only in a new tab", async () => {
    const { get } = show({ [`GET ${PEEK}`]: peek() });
    await screen.findByText("Where is my refund?");

    fireEvent.click(screen.getByRole("button", { name: "Peek s1aaaaaa" }));

    const opened = await screen.findByTestId("observe-peek-s1aaaaaa-0000");
    expect(opened).toHaveTextContent("Caller: Where is my refund?");
    expect(opened).toHaveTextContent("Agent: Let me check.");
    expect(opened).toHaveTextContent("… 4 more turns");
    expect(opened).toHaveTextContent("lookup_order · issue_refund failed");
    expect(opened).toHaveTextContent("Starting state: not recorded");
    expect(get).toHaveBeenCalledWith(PEEK, {
      params: { project_id: PROJECT, kind: "session", id: "s1aaaaaa-0000" },
      signal: expect.any(AbortSignal),
      timeout: EVIDENCE_REQUEST_TIMEOUT_MS,
    });
    const link = within(opened).getByRole("link", {
      name: "Open in Observe ↗",
    });
    expect(link).toHaveAttribute("target", "_blank");
  });

  it("selects every matching session, sends the filter with the ones left out, and never navigates", async () => {
    const { post, onCreated } = show({
      [`POST ${IMPORTS}`]: { id: IMPORT, cases: [] },
      [`POST ${IMPORTS}${IMPORT}/draft/`]: review(),
    });
    await screen.findByText("Where is my refund?");

    fireEvent.click(
      screen.getByRole("button", { name: "Select all 3 matching" }),
    );
    await waitFor(() => expect(pickBox("s2bbbbbb")).toBeChecked());
    fireEvent.click(pickBox("s2bbbbbb"));
    expect(screen.getByTestId("observe-count")).toHaveTextContent(
      "2 of 3 picked",
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Continue with 2 sessions" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: /^Create 2 drafts/ }),
    );

    await waitFor(() => expect(onCreated).toHaveBeenCalledWith(IMPORT));
    const created = post.mock.calls.find(([url]) => url === IMPORTS)?.[1] as {
      selection: { filter: unknown[]; exclude_ids: string[] };
      ids?: string[];
    };
    expect(created).toMatchObject({
      source_kind: "session",
      project_id: PROJECT,
      selection: {
        mode: "filter",
        source_type: "trace_session",
        project_id: PROJECT,
        exclude_ids: ["s2bbbbbb-0000"],
      },
    });
    expect(created.ids).toBeUndefined();
    expect(created.selection.filter).toEqual(listFilters(post)[0]);
    expect(post).toHaveBeenCalledWith(`${IMPORTS}${IMPORT}/draft/`, {
      all_pending: true,
    });
    expect(navigate).not.toHaveBeenCalled();
    expect(window.location.pathname).toBe(ENV_PATH);
  });

  it("keeps the picks when Draft settings changes the selection", async () => {
    show();
    await screen.findByText("Where is my refund?");
    fireEvent.click(pickBox("s1aaaaaa"));
    fireEvent.click(
      screen.getByRole("button", { name: "Continue with 1 session" }),
    );
    fireEvent.click(
      await screen.findByRole("button", { name: "Change selection" }),
    );

    expect(pickBox("s1aaaaaa")).toBeChecked();
    expect(window.location.pathname).toBe(ENV_PATH);
  });

  // The picker stays mounted, hidden, under Draft settings: its Continue must
  // leave the footer, or the footer holds two primary actions.
  it("gives the footer one primary action per step", async () => {
    show();
    await screen.findByText("Where is my refund?");
    fireEvent.click(pickBox("s1aaaaaa"));
    fireEvent.click(
      screen.getByRole("button", { name: "Continue with 1 session" }),
    );

    expect(
      await screen.findByRole("button", { name: /^Create 1 draft/ }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Continue with/ })).toBeNull();

    fireEvent.click(screen.getByRole("button", { name: "Change selection" }));

    expect(
      await screen.findByRole("button", { name: "Continue with 1 session" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /^Create 1 draft/ }),
    ).toBeNull();
  });

  it("ticks the sessions picked in Observe", async () => {
    show(
      {},
      {
        kind: "session",
        projectId: PROJECT,
        ids: ["s1aaaaaa-0000", "s3cccccc-0000"],
      },
    );
    await screen.findByText("Where is my refund?");

    expect(pickBox("s1aaaaaa")).toBeChecked();
    expect(pickBox("s2bbbbbb")).not.toBeChecked();
    expect(pickBox("s3cccccc")).toBeChecked();
    expect(screen.getByTestId("observe-count")).toHaveTextContent(
      "2 of 3 picked · 2 picked in Observe",
    );
  });

  // Among all of the project's sessions nobody would find the ones a topic
  // handed over, so they are listed alone, over the days they are from.
  it("lists a topic's sessions alone first, ticked, and all of them when asked", async () => {
    const ids = ["s1aaaaaa-0000", "s2bbbbbb-0000"];
    const { post } = show(
      {},
      {
        kind: "session",
        projectId: PROJECT,
        ids,
        fromObserve: true,
        topic: { topic_id: "t1", name: "Refund status" },
        window: {
          start: "2026-12-07T00:00:00.000Z",
          end: "2026-12-14T00:00:00.000Z",
        },
      },
    );
    await screen.findByText("Where is my refund?");
    const only = {
      column_id: "session_id",
      filter_config: {
        filter_type: "text",
        filter_op: "in",
        filter_value: ids,
      },
    };
    const [first] = listFilters(post);
    expect(first).toEqual(expect.arrayContaining([only]));
    expect(JSON.stringify(first)).toContain("2026-12-07");
    expect(pickBox(ids[0])).toBeChecked();
    expect(pickBox(ids[1])).toBeChecked();
    expect(screen.getByTestId("observe-count")).toHaveTextContent(
      "from the topic “Refund status”",
    );

    fireEvent.click(screen.getByRole("button", { name: "Show all sessions" }));
    await waitFor(() =>
      expect(listFilters(post).at(-1)).not.toEqual(
        expect.arrayContaining([only]),
      ),
    );
    expect(
      screen.getByRole("button", { name: "Show the 2 handed over" }),
    ).toBeInTheDocument();
  });

  it("goes no further where none of a topic's sessions is stored any more", async () => {
    show(
      { [`POST ${SESSIONS}`]: sessionPage([], { total: 0 }) },
      {
        kind: "session",
        projectId: PROJECT,
        ids: ["s1aaaaaa-0000", "s2bbbbbb-0000"],
        fromObserve: true,
        topic: { topic_id: "t1", name: "Refund status" },
      },
    );
    expect(
      await screen.findByText(
        "None of these 2 sessions is stored any more, so none can become a test.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Pick sessions" }),
    ).toBeDisabled();
    // Others can still be picked from all of the project's.
    expect(
      screen.getByRole("button", { name: "Show all sessions" }),
    ).toBeEnabled();
  });

  it.each([
    [[] as string[], undefined],
    [["s3cccccc"], ["s1aaaaaa-0000", "s2bbbbbb-0000"]],
  ])(
    "names what the topic handed over where others were picked too (more: %s)",
    async (more, own) => {
      const { post } = show(
        { [`POST ${IMPORTS}`]: { id: IMPORT } },
        {
          kind: "session",
          projectId: PROJECT,
          ids: ["s1aaaaaa-0000", "s2bbbbbb-0000"],
          fromObserve: true,
          topic: { topic_id: "t1", name: "Refund status" },
        },
      );
      await screen.findByText("Where is my refund?");
      fireEvent.click(
        screen.getByRole("button", { name: "Show all sessions" }),
      );
      await screen.findByText("Cancel my plan");
      more.forEach((id) => fireEvent.click(pickBox(id)));
      const words = screen.getByTestId("observe-count");
      expect(words).toHaveTextContent(
        own
          ? "2 from the topic “Refund status”, whose page counts only those"
          : "· from the topic “Refund status”",
      );
      fireEvent.click(
        screen.getByRole("button", {
          name: `Continue with ${2 + more.length} sessions`,
        }),
      );
      fireEvent.click(await screen.findByRole("button", { name: /^Create / }));

      await waitFor(() =>
        expect(post).toHaveBeenCalledWith(IMPORTS, expect.anything()),
      );
      const [, body] = post.mock.calls.find(([url]) => url === IMPORTS) ?? [];
      expect((body as { topic?: unknown }).topic).toEqual({
        topic_id: "t1",
        filters: "",
        ...(own ? { source_ids: own } : {}),
      });
    },
  );

  it("lists a report topic's sessions alone, and keeps no topic it can't find again", async () => {
    const ids = ["s1aaaaaa-0000", "s2bbbbbb-0000"];
    const { post } = show(
      { [`POST ${IMPORTS}`]: { id: IMPORT } },
      {
        kind: "session",
        projectId: PROJECT,
        ids,
        fromObserve: true,
        topic: { name: "Track an order" },
        window: {
          start: "2026-12-07T00:00:00.000Z",
          end: "2026-12-14T00:00:00.000Z",
        },
      },
    );
    await screen.findByText("Where is my refund?");
    const [first] = listFilters(post);
    expect(JSON.stringify(first)).toContain(ids[1]);
    expect(JSON.stringify(first)).toContain("2026-12-07");
    expect(screen.getByTestId("observe-count")).toHaveTextContent(
      "from the topic “Track an order”",
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Continue with 2 sessions" }),
    );
    fireEvent.click(await screen.findByRole("button", { name: /^Create / }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(IMPORTS, expect.anything()),
    );
    const [, body] = post.mock.calls.find(([url]) => url === IMPORTS) ?? [];
    expect(body).not.toHaveProperty("topic");
  });

  it("leaves a topic out once none of its picks is left", async () => {
    const { post } = show(
      { [`POST ${IMPORTS}`]: { id: IMPORT } },
      {
        kind: "session",
        projectId: PROJECT,
        ids: ["s1aaaaaa-0000"],
        fromObserve: true,
        topic: { topic_id: "t1", name: "Refund status" },
      },
    );
    await screen.findByText("Where is my refund?");
    fireEvent.click(screen.getByRole("button", { name: "Show all sessions" }));
    await screen.findByText("Cancel my plan");
    fireEvent.click(pickBox("s1aaaaaa"));
    fireEvent.click(pickBox("s3cccccc"));
    expect(screen.getByTestId("observe-count")).toHaveTextContent(
      "none from the topic “Refund status”",
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Continue with 1 session" }),
    );
    fireEvent.click(await screen.findByRole("button", { name: /^Create / }));
    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(IMPORTS, expect.anything()),
    );
    const [, body] = post.mock.calls.find(([url]) => url === IMPORTS) ?? [];
    expect(body).not.toHaveProperty("topic");
  });

  it("does not count or send a handed over session that is there already", async () => {
    const { post } = show(
      {
        [`GET ${ENVS}evidence-sources/imported/`]: {
          statuses: { "s1aaaaaa-0000": "added" },
          truncated: false,
          limit: 500,
        },
        [`POST ${IMPORTS}`]: { id: IMPORT },
      },
      {
        kind: "session",
        projectId: PROJECT,
        ids: ["s1aaaaaa-0000", "s2bbbbbb-0000"],
        fromObserve: true,
        topic: { topic_id: "t1", name: "Refund status" },
      },
    );

    const next = await screen.findByRole("button", {
      name: "Continue with 1 session",
    });
    expect(pickBox("s1aaaaaa")).not.toBeChecked();
    expect(pickBox("s2bbbbbb")).toBeChecked();
    expect(screen.getByTestId("observe-count")).toHaveTextContent("1 of 3");
    fireEvent.click(next);
    fireEvent.click(await screen.findByRole("button", { name: /^Create 1/ }));

    await waitFor(() =>
      expect(post).toHaveBeenCalledWith(
        IMPORTS,
        expect.objectContaining({ ids: ["s2bbbbbb-0000"] }),
      ),
    );
  });

  it("refuses a select-all larger than one import", async () => {
    show({
      [`POST ${SESSIONS}`]: sessionPage(ROWS, { total: 2500 }),
    });
    await screen.findByText("Where is my refund?");

    fireEvent.click(
      screen.getByRole("button", { name: "Select all 2,500 matching" }),
    );

    expect(
      await screen.findByText(
        "An import takes up to 2,000 sessions. Narrow the filter or the date range.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Pick sessions" }),
    ).toBeDisabled();
  });

  it("counts a select-all handed over from Observe exactly before it is picked", async () => {
    const { post } = show(
      {
        [`POST ${SESSIONS}`]: (body: unknown) =>
          (body as { allow_sampled?: boolean }).allow_sampled === false
            ? sessionPage(ROWS, { total: 3 })
            : sessionPage(ROWS, { total: 500, lowerBound: true }),
      },
      {
        kind: "session",
        projectId: PROJECT,
        selection: { filter: [], exclude_ids: [] },
      },
    );
    await screen.findByText("Where is my refund?");

    await waitFor(() =>
      expect(screen.getByTestId("observe-count")).toHaveTextContent(
        "3 picked in Observe",
      ),
    );
    expect(
      post.mock.calls.some(
        ([url, body]) =>
          url === SESSIONS &&
          (body as { allow_sampled?: boolean }).allow_sampled === false,
      ),
    ).toBe(true);
    expect(
      screen.getByRole("button", { name: "Continue with 3 sessions" }),
    ).toBeEnabled();
  });

  it("refuses a handed-over select-all larger than one import before drafting", async () => {
    show(
      { [`POST ${SESSIONS}`]: sessionPage(ROWS, { total: 2500 }) },
      {
        kind: "session",
        projectId: PROJECT,
        selection: { filter: [], exclude_ids: [] },
      },
    );
    await screen.findByText("Where is my refund?");

    expect(
      await screen.findByText(
        "An import takes up to 2,000 sessions. Narrow the filter or the date range.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Pick sessions" }),
    ).toBeDisabled();
  });

  it("links a project in place when the agent has none, then lists its sessions", async () => {
    let linked = false;
    const { put } = show({
      [`GET ${AGENT}`]: () => agent(linked ? {} : { observe_project: null }),
      [`PUT ${EDIT}`]: () => {
        linked = true;
        return {};
      },
    });

    expect(
      await screen.findByText(
        "Support agent isn't linked to an Observe project yet",
      ),
    ).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByPlaceholderText("Choose a project"));
    fireEvent.click(
      await screen.findByRole("option", { name: "Support prod" }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Link project" }));

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith(EDIT, {
        production_project_id: PROJECT,
      }),
    );
    expect(await screen.findByText("Where is my refund?")).toBeInTheDocument();
    expect(navigate).not.toHaveBeenCalled();
    expect(window.location.pathname).toBe(ENV_PATH);
  });

  it("turns on observability in place for a hosted agent", async () => {
    const { put } = show({
      [`GET ${AGENT}`]: agent({ agent_kind: "hosted", observe_project: null }),
      [`PUT ${EDIT}`]: {},
    });

    expect(
      await screen.findByText(
        "Turn on observability to record Support agent's calls. They show up here once calls come in.",
      ),
    ).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Turn on observability" }),
    );

    await waitFor(() =>
      expect(put).toHaveBeenCalledWith(EDIT, { observability_enabled: true }),
    );
  });

  it("shows Traces header and never labels sessions Passed, rendering < 1 s for 0-second sessions", async () => {
    const page = sessionPage([
      { id: "sess-zero-0001", message: "Short session" },
    ]);
    page.result.table[0].duration = 0;
    page.result.table[0].total_traces_count = 1;
    show({ [`POST ${SESSIONS}`]: page });
    const table = await screen.findByTestId("observe-rows");
    expect(within(table).getByText("Traces")).toBeInTheDocument();
    expect(within(table).getByText("1 trace")).toBeInTheDocument();
    expect(within(table).getByText("< 1 s")).toBeInTheDocument();
    expect(within(table).queryByText("Passed")).toBeNull();
  });

  // Under load the server can answer a page with no rows, a count it is not
  // sure of and where to go on.
  it("counts what every page brought, and calls no list empty while more is read", async () => {
    let scrolled: ((entries: { isIntersecting: boolean }[]) => void) | null =
      null;
    vi.stubGlobal(
      "IntersectionObserver",
      class {
        constructor(callback: NonNullable<typeof scrolled>) {
          scrolled = callback;
        }
        observe() {}
        disconnect() {}
      },
    );
    const partly = sessionPage([], { total: 0, lowerBound: true });
    Object.assign(partly.result.metadata, {
      next_cursor: "c2",
      query_status: "degraded",
    });
    show(
      {
        [`POST ${SESSIONS}`]: (body: unknown) =>
          (body as { cursor?: string }).cursor ? sessionPage(ROWS) : partly,
      },
      {
        kind: "session",
        ids: ROWS.map((row) => row.id),
        topic: { topic_id: "t1", name: "Refund status" },
      },
    );

    const count = await screen.findByTestId("observe-count");
    await waitFor(() => expect(count).toHaveTextContent("3 of — picked"));
    expect(screen.queryByText("No sessions in this range.")).toBeNull();

    await waitFor(() => {
      scrolled?.([{ isIntersecting: true }]);
      expect(screen.getByText("Where is my refund?")).toBeInTheDocument();
    });
    expect(count).toHaveTextContent("3 of 3 picked");
    expect(
      screen.queryByText("Some results may be missing; narrow the date range."),
    ).toBeNull();
    vi.unstubAllGlobals();
  });

  it("offers a dataset in the drawer when the environment has no agent", async () => {
    const { onSelectSource } = show();
    // Same panel, an environment with no agent.
    renderWithQuery(
      <ObservePanel
        env={{ ...ENV, id: "env-2", testSubject: null }}
        onCreated={vi.fn()}
        onSelectSource={onSelectSource}
        onClose={vi.fn()}
        footer={document.body}
      />,
    );

    fireEvent.click(
      await screen.findByRole("button", { name: "From a dataset" }),
    );
    expect(onSelectSource).toHaveBeenCalledWith("dataset");
  });

  it("loads the Traces tab without sort_params so list_traces_of_session does not 400", async () => {
    const TRACES = "/tracer/trace/list_traces_of_session/";
    const { post } = show({
      [`POST ${TRACES}`]: {
        status: true,
        result: {
          table: [
            {
              project_id: PROJECT,
              trace_id: "t1aaaaaa-0000",
              trace_name: "refund_tool_call",
              start_time: "2026-12-08T10:00:00Z",
              latency: 420,
              status: "ok",
            },
          ],
          metadata: {
            total_rows: 1,
            total_rows_is_lower_bound: false,
            next_cursor: null,
            query_status: "complete",
          },
          config: [],
        },
      },
    });

    expect(await screen.findByText("Where is my refund?")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Traces" }));

    expect(await screen.findByText("refund_tool_call")).toBeInTheDocument();
    // Its status says nothing of whether the agent did its job.
    expect(screen.getByText("No error")).toBeInTheDocument();
    expect(screen.queryByText("Passed")).toBeNull();
    expect(screen.getByTestId("observe-count")).toHaveTextContent(
      "1 trace in this range",
    );

    const traceCall = post.mock.calls.find(([url]) => url === TRACES);
    expect(traceCall).toBeTruthy();
    const traceBody = traceCall?.[1] as Record<string, unknown>;
    expect(traceBody).toMatchObject({
      project_id: PROJECT,
      cursor_mode: true,
      page_size: 50,
    });
    expect(traceBody).not.toHaveProperty("sort_params");
    expect(JSON.parse(String(traceBody.filters))).toEqual([
      expect.objectContaining({
        column_id: "created_at",
        filter_config: expect.objectContaining({ filter_op: "between" }),
      }),
    ]);

    // Sessions tab still requests start_time desc explicitly.
    const sessionCall = post.mock.calls.find(([url]) => url === SESSIONS);
    expect(sessionCall?.[1]).toHaveProperty("sort_params");
  });
});
