/* eslint-disable react/prop-types */
import React, { useCallback, useState } from "react";
import {
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AuthContext } from "src/auth/context/jwt/auth-context";
import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import {
  makeScope,
  presetWindow,
  windowItem,
  withFilters,
} from "src/sections/projects/observeScope";
import { palette } from "src/theme/palette";
import axios, { endpoints } from "src/utils/axios";

const fakes = vi.hoisted(() => ({
  estimate: vi.fn(),
  project: vi.fn(),
  snackbar: vi.fn(),
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => fakes.snackbar(...args),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/custom-datepicker/DatePicker", () => ({
  default: () => null,
}));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useFeatureDenied: () => false,
}));
vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  default: () => null,
}));
vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: (...args) => fakes.project(...args),
}));
vi.mock("../../useJevAvailability", () => ({
  useJevAvailability: () => ({ available: true, isLoading: false }),
}));
vi.mock("../../useInstantEval", async (importOriginal) => ({
  ...(await importOriginal()),
  estimateAsk: fakes.estimate,
  useInstantEvals: () => ({ all: [], items: [], isLoading: false }),
}));

import AskComposer from "../AskComposer";
import { COUNTING_POLL_MS, usePresetCounts } from "../askPopulation";

const theme = createTheme({ palette: palette("light") });

// A view of 4 rows: every one is read, with no confirm.
const SMALL = {
  population: 4,
  population_is_lower_bound: false,
  rows_to_read: 4,
  questions: 1,
  credits_estimate: null,
  seconds_estimate: 10,
  needs_confirm: false,
  max_rows: 100000,
  confirm_rows: 5000,
  default_sample_size: null,
  sessions_per_user: null,
  credits_per_answer: null,
  choices: [
    {
      sample_size: null,
      rows_to_read: 4,
      seconds_estimate: 10,
      needs_confirm: false,
      allowed: true,
    },
  ],
};

// A view of 20,000 billed rows: every one is past the confirm size, a
// sample of 1,000 is not.
const BIG = {
  ...SMALL,
  population: 20000,
  rows_to_read: 1000,
  default_sample_size: 1000,
  credits_per_answer: 0.05,
  credit_check: {},
  choices: [
    { sample_size: 1000, rows_to_read: 1000, seconds_estimate: 240 },
    { sample_size: 5000, rows_to_read: 5000, seconds_estimate: 1000 },
    { sample_size: null, rows_to_read: 20000, seconds_estimate: 4000 },
  ],
};

// A view of 4,000 billed rows: every one is within the confirm size.
const MID = {
  ...BIG,
  population: 4000,
  choices: [
    { sample_size: 1000, rows_to_read: 1000, seconds_estimate: 240 },
    { sample_size: null, rows_to_read: 4000, seconds_estimate: 800 },
  ],
};

// What each date preset holds, as the server would count it.
const PRESET_COUNTS = {
  Today: 2,
  Yesterday: 3,
  "7D": 4,
  "30D": 900,
  "3M": 2500,
  "6M": 4100,
  "12M": 12000,
};

// The server's side of a count: what the window a request carries holds,
// whatever preset it names. A window no preset resolves to now (the scope's
// own, resolved as this file loads) holds 4.
const countFor = (body) => {
  const item = (body.filters || []).find(
    (filter) => filter.column_id === "created_at",
  );
  const [from, to] = item?.filter_config.filter_value || [];
  const key = Object.keys(PRESET_COUNTS).find((name) => {
    const [start, end] = presetWindow(name, new Date());
    return from === start && to === end;
  });
  return key ? PRESET_COUNTS[key] : 4;
};

const scopeFor = (unit) => makeScope({ unit, dateOption: "7D" });
const SCOPES = {
  traces: scopeFor("traces"),
  sessions: scopeFor("sessions"),
};

const STATUS = {
  column_id: "status",
  filter_config: {
    filter_type: "text",
    filter_op: "equals",
    filter_value: "ERROR",
    col_type: "SYSTEM_METRIC",
  },
};

// The page's part: it keeps the scope, and "Narrow" adds a filter to it.
function Stateful({ unit, onAsk, seed }) {
  const [scope, setScope] = useState(SCOPES[unit]);
  return (
    <>
      <button
        type="button"
        onClick={() => setScope((current) => withFilters(current, [STATUS]))}
      >
        Narrow
      </button>
      <AskComposer
        projectId="project-1"
        unit={unit}
        seed={seed}
        scope={scope}
        onScopeChange={setScope}
        onAsk={onAsk}
      />
    </>
  );
}

// The page's part when the server, counting again at the start, finds more
// rows than were confirmed: it holds the run until its numbers are confirmed.
function ServerHeld({ onAsk, recount = { rows: 6000, credits: 300 } }) {
  const [scope, setScope] = useState(SCOPES.sessions);
  const [held, setHeld] = useState(null);
  const drop = useCallback(() => setHeld(null), []);
  return (
    <AskComposer
      projectId="project-1"
      unit="sessions"
      scope={scope}
      onScopeChange={setScope}
      serverConfirm={held}
      onServerConfirm={() => {
        setHeld(null);
        onAsk({ ...held.args, confirm: true, rows: held.rows });
      }}
      onServerConfirmCancel={drop}
      onAsk={(args) => {
        onAsk(args);
        if (!args.confirm && args.sampleSize == null)
          setHeld({ args, ...recount });
      }}
    />
  );
}

function renderComposer({
  hub = false,
  unit = "sessions",
  onAsk = vi.fn(),
  serverHolds = false,
  recount,
  seed,
}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const composer = serverHolds ? (
    <ServerHeld onAsk={onAsk} recount={recount} />
  ) : (
    <Stateful unit={unit} onAsk={onAsk} seed={seed} />
  );
  render(
    <AuthContext.Provider
      value={{ authenticated: true, user: {}, role: "workspace_member" }}
    >
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter>
            {hub ? (
              <InsightsHubContext.Provider
                value={{
                  inHub: true,
                  projectId: "project-1",
                  setProject: () => {},
                }}
              >
                {composer}
              </InsightsHubContext.Provider>
            ) : (
              composer
            )}
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>
    </AuthContext.Provider>,
  );
  return onAsk;
}

// Found again each time: a menu just closed may still hide the page.
const typeQuestion = async (text = "Was it resolved?") =>
  fireEvent.change(await screen.findByRole("textbox", { name: "Question 1" }), {
    target: { value: text },
  });

const clickAsk = async (name) => {
  const ask = await screen.findByRole("button", { name });
  await waitFor(() => expect(ask).toBeEnabled());
  fireEvent.click(ask);
};

const settle = () => new Promise((resolve) => setTimeout(resolve, 400));

// The hub's Ask button reads "Ask" once counted, and its size choices name
// "Every one of the N"; Observe's button names what it reads and its card
// reads "All N".
const HUB_ASK = "Ask";
const askName = (hub, observeName) => (hub ? HUB_ASK : observeName);
const everyRow = (hub, count) =>
  hub ? new RegExp(`^Every one of the ${count}`) : new RegExp(`^All ${count}`);
// The hub panel labels what Jev reads "Reads"; Observe's select "Jev reads".
const readsSelect = (hub) =>
  screen.getByRole("combobox", { name: hub ? /^Reads/ : /Jev reads/ });

beforeEach(() => {
  fakes.estimate.mockReset();
  fakes.estimate.mockResolvedValue(SMALL);
  fakes.project.mockReset();
  fakes.project.mockReturnValue({ data: undefined });
  fakes.snackbar.mockReset();
});

describe("date preset counts", () => {
  let post;
  beforeEach(async () => {
    // Each count goes out as the request the server reads, and is what the
    // window in that request holds.
    const actual = await vi.importActual("../../useInstantEval");
    fakes.estimate.mockImplementation(actual.estimateAsk);
    post = vi.spyOn(axios, "post").mockImplementation(async (url, body) => {
      expect(url).toBe(endpoints.project.instantEvalEstimate());
      return { data: { result: { ...SMALL, population: countFor(body) } } };
    });
  });
  afterEach(() => {
    vi.useRealTimers();
    post.mockRestore();
  });

  it("are read in the hub only once the date menu opens", async () => {
    const now = new Date(2026, 10, 2, 15, 30);
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(now);
    renderComposer({ hub: true });
    await screen.findByRole("button", { name: HUB_ASK });
    await settle();
    // Only the scope's own count so far.
    expect(fakes.estimate).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Past 7D" }));
    // Each shows what its own window holds.
    await waitFor(() =>
      [
        "Today, 2",
        "Yesterday, 3",
        "Past 7D, 4",
        "Past 30D, 900",
        "Past 3M, 2,500",
        "Past 6M, 4,100",
        "Past 12M, 12,000",
      ].forEach((name) =>
        expect(screen.getByRole("menuitem", { name })).toBeInTheDocument(),
      ),
    );
    // One count per preset; a custom range has none.
    expect(fakes.estimate).toHaveBeenCalledTimes(8);
    expect(
      screen.getByRole("menuitem", { name: "Custom range" }),
    ).toHaveTextContent(/^Custom range$/);
    // Each request carries its own window, with the scope's filters (the
    // first is the scope's own count).
    const sent = post.mock.calls.slice(1).map(([, body]) => body);
    Object.keys(PRESET_COUNTS).forEach((key) => {
      const body = sent.find((item) => item.date_preset === key);
      expect(body).toMatchObject({ project_id: "project-1", unit: "sessions" });
      expect(body.filters).toEqual([windowItem(presetWindow(key, now))]);
    });
  });

  it("are read again for a window midnight moved, though still fresh", async () => {
    const before = new Date(2026, 10, 2, 23, 59, 40);
    const after = new Date(2026, 10, 3, 0, 0, 10);
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(before);
    renderComposer({ hub: true });
    await screen.findByRole("button", { name: HUB_ASK });
    fireEvent.click(screen.getByRole("button", { name: "Past 7D" }));
    await waitFor(() => expect(fakes.estimate).toHaveBeenCalledTimes(8));

    // Closed without a pick, and opened again 30 seconds later, a new day.
    fireEvent.keyDown(screen.getByRole("menuitem", { name: /^Today/ }), {
      key: "Escape",
      code: "Escape",
    });
    await waitFor(() =>
      expect(screen.queryAllByRole("menuitem")).toHaveLength(0),
    );
    vi.setSystemTime(after);
    fireEvent.click(await screen.findByRole("button", { name: "Past 7D" }));
    await waitFor(() => expect(fakes.estimate).toHaveBeenCalledTimes(15));
    const today = post.mock.calls
      .slice(8)
      .map(([, body]) => body)
      .find((body) => body.date_preset === "Today");
    expect(today.filters).toEqual([windowItem(presetWindow("Today", after))]);
  });

  it("stop being read once the menu closes, until it opens again", async () => {
    renderComposer({ hub: true });
    await screen.findByRole("button", { name: HUB_ASK });
    fireEvent.click(screen.getByRole("button", { name: "Past 7D" }));
    await waitFor(() => expect(fakes.estimate).toHaveBeenCalledTimes(8));

    // Picking a preset closes the menu: only the new scope is counted.
    fireEvent.click(screen.getByRole("menuitem", { name: /Past 30D/ }));
    await waitFor(() => expect(fakes.estimate).toHaveBeenCalledTimes(9));
    await settle();
    expect(fakes.estimate).toHaveBeenCalledTimes(9);
    expect(fakes.estimate.mock.calls[8][0].datePreset).toBe("30D");

    // A filter added with the menu closed reads no preset either.
    fireEvent.click(await screen.findByRole("button", { name: "Narrow" }));
    await waitFor(() => expect(fakes.estimate).toHaveBeenCalledTimes(10));
    await settle();
    expect(fakes.estimate).toHaveBeenCalledTimes(10);

    // Opened again, each preset is counted with the new filter.
    fireEvent.click(await screen.findByRole("button", { name: "Past 30D" }));
    await waitFor(() => expect(fakes.estimate).toHaveBeenCalledTimes(17));
    fakes.estimate.mock.calls
      .slice(10)
      .forEach(([args]) => expect(args.filters).toContainEqual(STATUS));
  });

  it("are never read on Observe, whose menu is unchanged", async () => {
    renderComposer({ hub: false });
    await screen.findByRole("button", { name: "Ask Jev about 4 sessions" });
    fireEvent.click(screen.getByRole("button", { name: "Past 7D" }));
    await settle();
    expect(fakes.estimate).toHaveBeenCalledTimes(1);
    expect(
      screen.getAllByRole("menuitem").map((item) => item.textContent),
    ).toEqual([
      "Today",
      "Yesterday",
      "Past 7D",
      "Past 30D",
      "Past 3M",
      "Past 6M",
      "Past 12M",
      "Custom range",
    ]);
  });
});

describe("Users date preset counts", () => {
  const usersScope = makeScope({ unit: "users", dateOption: "7D" });
  const reads = (key) =>
    fakes.estimate.mock.calls.filter(([args]) => args.datePreset === key);
  afterEach(() => vi.useRealTimers());

  it("are read again while still counting, but not once a read fails", async () => {
    // A fixed clock, so no preset's window moves to the next hour mid-test.
    vi.useFakeTimers({ toFake: ["Date"] });
    vi.setSystemTime(new Date(2026, 10, 2, 15, 30));
    // Every preset is still being counted; Past 30D's second read fails.
    let monthReads = 0;
    fakes.estimate.mockImplementation(async ({ datePreset }) => {
      if (datePreset === "30D" && ++monthReads > 1)
        throw new Error("The count failed.");
      return { ...SMALL, population: 40, population_is_lower_bound: true };
    });
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result } = renderHook(
      () =>
        usePresetCounts({
          projectId: "project-1",
          unit: "users",
          scope: usersScope,
          enabled: true,
        }),
      { wrapper },
    );
    await waitFor(() =>
      expect(result.current).toMatchObject({ "7D": "40+", "30D": "40+" }),
    );

    // The failed read hides its count, though an earlier one was read.
    await waitFor(() => expect(result.current["30D"]).toBeUndefined(), {
      timeout: COUNTING_POLL_MS * 2,
    });
    expect(reads("30D")).toHaveLength(2);
    const weekReads = reads("7D").length;

    // Two more intervals: the failed count isn't read again, the others are.
    await new Promise((resolve) =>
      setTimeout(resolve, COUNTING_POLL_MS * 2 + 500),
    );
    expect(reads("30D")).toHaveLength(2);
    expect(reads("7D").length).toBeGreaterThan(weekReads);
    expect(result.current["7D"]).toBe("40+");
    expect(result.current["30D"]).toBeUndefined();
  });
});

// A question about the whole project names the project, as the design's
// "184,230 sessions in support-agent" does.
describe("the scope's count in the hub", () => {
  it("names the project, not the view, for a question about the whole project", async () => {
    fakes.project.mockReturnValue({
      data: { name: "support-agent", source: "observe" },
    });
    renderComposer({ hub: true });
    expect(
      await screen.findByText("4 sessions in support-agent"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/in the Sessions view/)).toBeNull();
  });

  it("keeps the view's name on Observe", async () => {
    fakes.project.mockReturnValue({ data: { name: "support-agent" } });
    renderComposer({ hub: false });
    expect(
      await screen.findByText(/4 sessions in the Sessions view/),
    ).toBeInTheDocument();
  });
});

// As the design: the first box shows an example, the ones added after it
// ask more about the same rows, and only those can be removed.
describe("more questions in one pass, in the hub", () => {
  it("words each box's placeholder and lets only the added ones go", async () => {
    renderComposer({ hub: true });
    await screen.findByRole("button", { name: HUB_ASK });
    const first = screen.getByRole("textbox", { name: "Question 1" });
    expect(first.getAttribute("placeholder")).toMatch(/^For example: /);
    fireEvent.click(
      screen.getByRole("button", { name: "Add another question" }),
    );
    const second = screen.getByRole("textbox", { name: "Question 2" });
    expect(second.getAttribute("placeholder")).toBe(
      "Another question about the same sessions",
    );
    expect(
      screen.queryByRole("button", { name: "Remove question 1" }),
    ).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Remove question 2" }));
    expect(screen.queryByRole("textbox", { name: "Question 2" })).toBeNull();
  });
});

describe("Categories label presets", () => {
  it("fill a hub question turned to Categories, as chips that can be removed", async () => {
    renderComposer({ hub: true });
    await screen.findByRole("button", { name: HUB_ASK });
    fireEvent.click(screen.getByRole("button", { name: "Categories" }));

    const labels = ["Resolved", "Handed to a human", "Abandoned", "Unclear"];
    labels.forEach((label) => {
      expect(screen.getByText(label)).toBeInTheDocument();
      expect(
        screen.getByRole("button", { name: `Remove ${label}` }),
      ).toBeInTheDocument();
    });
    // As the design draws them: chips in a row, no definition beside each.
    expect(
      screen.queryByRole("textbox", { name: "Definition of Abandoned" }),
    ).toBeNull();
    expect(
      screen.getByRole("textbox", { name: "Add a label" }),
    ).toHaveAttribute("placeholder", "Add a label, then Enter");

    fireEvent.click(screen.getByRole("button", { name: "Remove Resolved" }));
    expect(screen.queryByText("Resolved")).toBeNull();
    expect(screen.getByText("Abandoned")).toBeInTheDocument();
  });

  it("are not offered on Observe", async () => {
    renderComposer({ hub: false });
    await screen.findByRole("button", { name: "Ask Jev about 4 sessions" });
    fireEvent.click(screen.getByRole("button", { name: "Categories" }));
    expect(screen.queryByText("Resolved")).toBeNull();
    expect(
      screen.getByPlaceholderText("Type a category and press Enter"),
    ).toBeInTheDocument();
  });
});

describe("a run past the confirm size", () => {
  beforeEach(() => fakes.estimate.mockResolvedValue(BIG));

  const askForEveryRow = async (hub = true) => {
    fireEvent.click(
      await screen.findByRole("radio", { name: everyRow(hub, "20,000") }),
    );
    await typeQuestion();
    await clickAsk(askName(hub, "Ask Jev about 20,000 sessions"));
  };

  it("is confirmed in a drawer in the hub, with its cost and a sample's", async () => {
    const onAsk = renderComposer({ hub: true });
    await askForEveryRow();
    const drawer = await screen.findByTestId("ask-confirm-drawer");
    expect(
      within(drawer).getByRole("heading", {
        name: "Read all 20,000 sessions?",
      }),
    ).toBeInTheDocument();
    expect(within(drawer).getByText(/about 1,000 credits/)).toBeInTheDocument();
    // The design's words for the sample offered instead.
    expect(
      within(drawer).getByText(
        /A random sample of 1,000 gives the same shares within a few points for about 50 credits\.$/,
      ),
    ).toBeInTheDocument();
    // No inline confirm beside the drawer.
    expect(screen.queryByText(/Read 20,000 sessions\?/)).toBeNull();
    expect(onAsk).not.toHaveBeenCalled();

    fireEvent.click(
      within(drawer).getByRole("button", { name: "Read all 20,000" }),
    );
    expect(onAsk).toHaveBeenCalledTimes(1);
    expect(onAsk.mock.calls[0][0]).toMatchObject({
      sampleSize: null,
      confirm: true,
      rows: 20000,
    });
  });

  it("switches to a sample from the drawer, which Ask then starts", async () => {
    const onAsk = renderComposer({ hub: true });
    await askForEveryRow();
    const drawer = await screen.findByTestId("ask-confirm-drawer");
    fireEvent.click(
      within(drawer).getByRole("button", { name: "Read a sample of 1,000" }),
    );
    // As the design does: the drawer closes on the sample, nothing starts.
    await waitFor(() =>
      expect(screen.queryByTestId("ask-confirm-drawer")).toBeNull(),
    );
    expect(onAsk).not.toHaveBeenCalled();
    expect(fakes.snackbar).toHaveBeenCalledWith(
      "Switched to a random sample of 1,000.",
      expect.anything(),
    );
    await clickAsk(HUB_ASK);
    expect(onAsk).toHaveBeenCalledTimes(1);
    expect(onAsk.mock.calls[0][0]).toMatchObject({
      sampleSize: 1000,
      confirm: false,
      rows: 1000,
    });
  });

  it("offers a sample within the confirm size when no offered size is", async () => {
    // Both offered sizes are past a confirm size of 500 rows.
    fakes.estimate.mockResolvedValue({ ...BIG, confirm_rows: 500 });
    const onAsk = renderComposer({ hub: true });
    await askForEveryRow();
    const drawer = await screen.findByTestId("ask-confirm-drawer");
    expect(
      within(drawer).getByText(
        /A random sample of 500 gives the same shares within a few points for about 25 credits\.$/,
      ),
    ).toBeInTheDocument();
    fireEvent.click(
      within(drawer).getByRole("button", { name: "Read a sample of 500" }),
    );
    await waitFor(() =>
      expect(screen.queryByTestId("ask-confirm-drawer")).toBeNull(),
    );
    expect(onAsk).not.toHaveBeenCalled();
    expect(fakes.snackbar).toHaveBeenCalledWith(
      "Switched to a random sample of 500.",
      expect.anything(),
    );
  });

  it("goes back without starting", async () => {
    const onAsk = renderComposer({ hub: true });
    await askForEveryRow();
    const drawer = await screen.findByTestId("ask-confirm-drawer");
    // The design's drawer closes from its header.
    fireEvent.click(within(drawer).getByRole("button", { name: "Close" }));
    await waitFor(() =>
      expect(screen.queryByTestId("ask-confirm-drawer")).toBeNull(),
    );
    expect(onAsk).not.toHaveBeenCalled();
  });

  it("stays an inline confirm on Observe", async () => {
    const onAsk = renderComposer({ hub: false });
    await askForEveryRow(false);
    const start = await screen.findByRole("button", { name: "Start" });
    expect(screen.queryByTestId("ask-confirm-drawer")).toBeNull();
    expect(screen.getByText(/Read 20,000 sessions\?/)).toBeInTheDocument();
    fireEvent.click(start);
    expect(onAsk.mock.calls[0][0]).toMatchObject({
      sampleSize: null,
      confirm: true,
    });
  });
});

describe("a run the server counts past the confirm size at its start", () => {
  beforeEach(() => fakes.estimate.mockResolvedValue(MID));

  const askForEveryRow = async (hub = true) => {
    fireEvent.click(
      await screen.findByRole("radio", { name: everyRow(hub, "4,000") }),
    );
    await typeQuestion();
    await clickAsk(askName(hub, "Ask Jev about 4,000 sessions"));
  };

  it("is confirmed in the hub's drawer with the server's numbers", async () => {
    const onAsk = renderComposer({ hub: true, serverHolds: true });
    await askForEveryRow();
    expect(onAsk).toHaveBeenCalledTimes(1);
    expect(onAsk.mock.calls[0][0]).toMatchObject({
      sampleSize: null,
      confirm: false,
    });
    const drawer = await screen.findByTestId("ask-confirm-drawer");
    expect(
      within(drawer).getByRole("heading", { name: "Read all 6,000 sessions?" }),
    ).toBeInTheDocument();
    expect(
      within(drawer).getByText(
        "Reads every one of the 6,000 sessions. That is about 300 credits.",
      ),
    ).toBeInTheDocument();
    expect(
      within(drawer).getByText(
        /A random sample of 1,000 gives the same shares within a few points for about 50 credits\.$/,
      ),
    ).toBeInTheDocument();
    // Not the inline confirm Observe shows.
    expect(screen.queryByText(/Start it\?/)).toBeNull();

    fireEvent.click(
      within(drawer).getByRole("button", { name: "Read all 6,000" }),
    );
    expect(onAsk).toHaveBeenCalledTimes(2);
    expect(onAsk.mock.calls[1][0]).toMatchObject({
      sampleSize: null,
      confirm: true,
      rows: 6000,
    });
  });

  it("starts a separate sample from the drawer, unconfirmed", async () => {
    const onAsk = renderComposer({ hub: true, serverHolds: true });
    await askForEveryRow();
    const drawer = await screen.findByTestId("ask-confirm-drawer");
    fireEvent.click(
      within(drawer).getByRole("button", { name: "Read a sample of 1,000" }),
    );
    expect(onAsk).toHaveBeenCalledTimes(2);
    expect(onAsk.mock.calls[1][0]).toMatchObject({
      sampleSize: 1000,
      confirm: false,
      rows: 1000,
    });
    await waitFor(() =>
      expect(screen.queryByTestId("ask-confirm-drawer")).toBeNull(),
    );
  });

  // A sample of 3 does not give the same shares within a few points, so
  // the drawer offers only to read every one.
  it("offers no sample too small to give the same shares", async () => {
    // One session within a confirm size of 3, started unconfirmed; the
    // server counts 4 at the start.
    fakes.estimate.mockResolvedValue({
      ...SMALL,
      population: 1,
      rows_to_read: 1,
      confirm_rows: 3,
      choices: [{ ...SMALL.choices[0], rows_to_read: 1 }],
    });
    const onAsk = renderComposer({
      hub: true,
      serverHolds: true,
      recount: { rows: 4, credits: null },
    });
    await typeQuestion();
    await clickAsk(HUB_ASK);
    expect(onAsk.mock.calls[0][0]).toMatchObject({
      sampleSize: null,
      confirm: false,
    });
    const drawer = await screen.findByTestId("ask-confirm-drawer");
    expect(
      within(drawer).getByRole("heading", { name: "Read all 4 sessions?" }),
    ).toBeInTheDocument();
    expect(within(drawer).queryByText(/within a few points/)).toBeNull();
    expect(
      within(drawer).queryByRole("button", { name: /^Read a sample of/ }),
    ).toBeNull();
    expect(
      within(drawer).getByRole("button", { name: "Read all 4" }),
    ).toBeInTheDocument();
  });

  it("goes back without starting", async () => {
    const onAsk = renderComposer({ hub: true, serverHolds: true });
    await askForEveryRow();
    const drawer = await screen.findByTestId("ask-confirm-drawer");
    fireEvent.click(within(drawer).getByRole("button", { name: "Close" }));
    await waitFor(() =>
      expect(screen.queryByTestId("ask-confirm-drawer")).toBeNull(),
    );
    expect(onAsk).toHaveBeenCalledTimes(1);
  });

  it("stays an inline confirm on Observe", async () => {
    const onAsk = renderComposer({ hub: false, serverHolds: true });
    await askForEveryRow(false);
    expect(
      await screen.findByText(/This reads 6,000 sessions: about 300 credits\./),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("ask-confirm-drawer")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Start" }));
    expect(onAsk.mock.calls[1][0]).toMatchObject({
      sampleSize: null,
      confirm: true,
      rows: 6000,
    });
  });
});

describe("what Jev reads", () => {
  const pickRead = async (name, hub = true) => {
    fireEvent.mouseDown(readsSelect(hub));
    fireEvent.click(await screen.findByRole("option", { name }));
  };

  // The design offers a call two reads, the whole call first. The whole
  // call is its trace tree (every turn's steps); the other is the call's own
  // input and output, worded as that, since it needn't be the transcript.
  it("offers a hub voice project's calls whole, or their input and output", async () => {
    fakes.project.mockReturnValue({ data: { source: "simulator" } });
    const onAsk = renderComposer({ hub: true, unit: "traces" });
    await screen.findByRole("button", { name: HUB_ASK });
    expect(fakes.project).toHaveBeenCalledWith("project-1", true);
    fireEvent.mouseDown(readsSelect(true));
    const options = await screen.findAllByRole("option");
    expect(options).toHaveLength(2);
    expect(options[0]).toHaveTextContent(/The whole call/);
    expect(options[1]).toHaveTextContent(/The call's input and output/);
    expect(
      screen.queryByRole("option", { name: /The call's steps/ }),
    ).toBeNull();
    fireEvent.click(options[0]);
    await typeQuestion();
    await clickAsk(HUB_ASK);
    expect(onAsk.mock.calls[0][0].reads).toBe("trace_tree");
  });

  it("keeps a trace's words for a hub project that isn't voice", async () => {
    fakes.project.mockReturnValue({ data: { source: "observe" } });
    const onAsk = renderComposer({ hub: true, unit: "traces" });
    await screen.findByRole("button", { name: HUB_ASK });
    expect(fakes.project).toHaveBeenCalledWith("project-1", true);
    fireEvent.mouseDown(readsSelect(true));
    const whole = await screen.findByRole("option", {
      name: /The whole trace/,
    });
    expect(
      screen.queryByRole("option", { name: /The call's steps/ }),
    ).toBeNull();
    fireEvent.click(whole);
    await typeQuestion();
    await clickAsk(HUB_ASK);
    expect(onAsk.mock.calls[0][0].reads).toBe("trace_tree");
  });

  // A run's "Ask on 1,000" asks for this toast; it names the whole count.
  it("says the sample it was handed is of all N once it has counted", async () => {
    fakes.estimate.mockResolvedValue({ ...SMALL, population: 55269 });
    renderComposer({
      hub: true,
      unit: "sessions",
      seed: { unit: "sessions", sampleNotice: 1000 },
    });
    await waitFor(() =>
      expect(fakes.snackbar).toHaveBeenCalledWith(
        "Same question, on a random 1,000 of all 55,269 sessions. Check it and press Ask.",
      ),
    );
    expect(fakes.snackbar).toHaveBeenCalledTimes(1);
  });

  it("gives no sample toast for a view no larger than the sample", async () => {
    fakes.estimate.mockResolvedValue({ ...SMALL, population: 400 });
    renderComposer({
      hub: true,
      unit: "sessions",
      seed: { unit: "sessions", sampleNotice: 1000 },
    });
    await waitFor(() => expect(fakes.estimate).toHaveBeenCalled());
    await settle();
    expect(fakes.snackbar).not.toHaveBeenCalledWith(
      expect.stringMatching(/^Same question, on a random/),
    );
  });

  // The design's tip on the "Reads" label says what Jev looks at.
  it("says on the Reads label what Jev looks at in each unit", async () => {
    renderComposer({ hub: true, unit: "sessions" });
    await screen.findByRole("button", { name: HUB_ASK });
    // The label first (an outlined field repeats it in its notch).
    fireEvent.mouseOver(screen.getAllByText("Reads")[0]);
    expect(
      await screen.findByText(
        "What the AI reviewer (Jev) looks at in each session",
      ),
    ).toBeInTheDocument();
  });

  it("offers a voice session's transcript only", async () => {
    fakes.project.mockReturnValue({ data: { source: "simulator" } });
    const onAsk = renderComposer({ hub: true, unit: "sessions" });
    await screen.findByRole("button", { name: HUB_ASK });
    await pickRead(/The transcript only/);
    await typeQuestion();
    await clickAsk(HUB_ASK);
    expect(onAsk.mock.calls[0][0].reads).toBe("transcript");
  });

  it("keeps its own words on Observe, and reads no project there", async () => {
    fakes.project.mockReturnValue({ data: { source: "simulator" } });
    const onAsk = renderComposer({ hub: false, unit: "traces" });
    await screen.findByRole("button", { name: "Ask Jev about 4 traces" });
    expect(fakes.project).toHaveBeenCalledWith("project-1", false);
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /Jev reads/ }));
    const whole = await screen.findByRole("option", {
      name: /The whole trace/,
    });
    expect(
      screen.queryByRole("option", { name: /The call's steps/ }),
    ).toBeNull();
    fireEvent.click(whole);
    await typeQuestion();
    await clickAsk("Ask Jev about 4 traces");
    expect(onAsk.mock.calls[0][0].reads).toBe("trace_tree");
  });
});
