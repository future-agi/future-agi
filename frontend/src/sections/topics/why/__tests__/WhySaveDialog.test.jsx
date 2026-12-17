import React from "react";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  MemoryRouter,
  Route,
  Routes,
  useLocation,
  useParams,
} from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

// Topics' reads answer from here: the project's settings, a lens's
// catalog, and each lens's topics, as Topics serves them.
const state = vi.hoisted(() => ({
  config: { data: undefined, isLoading: false },
  configAsked: [],
  catalogReads: [],
  topics: {},
  // The want lens's catalog in a run project's words.
  catalog: {
    default: "resolution_rate",
    caption: "Explain another number",
    groups: [
      {
        id: "builtin",
        label: "Measures",
        items: [
          { id: "resolution_rate", label: "Task completed" },
          { id: "escalation_rate", label: "Return rate" },
          { id: "thumbs_down_rate", label: "Thumbs-down rate" },
        ],
      },
      {
        id: "attributes",
        label: "Attributes",
        items: [{ id: "attr:plan_tier", label: "Plan tier" }],
      },
    ],
  },
}));

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock(
  "src/sections/topics/explore/api/configApi",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useTopicsConfig: (projectId) => {
      state.configAsked.push(projectId);
      return projectId ? state.config : {};
    },
  }),
);
vi.mock("src/sections/topics/explore/live/liveApi", () => ({
  readLiveTopics: vi.fn(),
  useLiveRead: (kind, params, enabled) => {
    state.catalogReads.push({ kind, params, enabled });
    return enabled
      ? { data: state.catalog, isPending: false, isSuccess: true }
      : { isPending: true };
  },
}));

import axios from "src/utils/axios";
import { readLiveTopics } from "src/sections/topics/explore/live/liveApi";
import WhySaveDialog from "../WhySaveDialog";
import { topicWhyBody } from "../TopicWhyButton";

const theme = createTheme({ palette: palette("light") });
const START_PATH = "/tracer/why/explanations/";
const REFUND = "11111111-0000-4000-8000-000000000001";
const SLOW = "22222222-0000-4000-8000-000000000002";
const LIVE = {
  data: {
    status: "live",
    lenses: [
      { id: "want", name: "What users want" },
      { id: "short", name: "Where it falls short" },
    ],
  },
  isLoading: false,
};

function Opened() {
  const { explanationId } = useParams();
  const location = useLocation();
  return (
    <div>
      <div>{`opened ${explanationId}`}</div>
      <pre data-testid="opened-state">{JSON.stringify(location.state)}</pre>
    </div>
  );
}

function renderDialog({ open = true } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={client}>
        <MemoryRouter initialEntries={["/list"]}>
          <Routes>
            <Route
              path="/list"
              element={
                <WhySaveDialog open={open} projectId="p1" onClose={vi.fn()} />
              }
            />
            <Route
              path="/dashboard/insights/:observeId/reports/why/:explanationId"
              element={<Opened />}
            />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

const dialog = () => screen.getByRole("dialog");
const combobox = (name) =>
  within(dialog()).getByRole("combobox", { name: new RegExp(`^${name}`) });
// The options a pick can choose: the select may give its lens names and
// placeholders the option role too, but only a choice carries a value.
const optionNames = () =>
  screen
    .getAllByRole("option")
    .filter((option) => option.hasAttribute("data-value"))
    .map((option) => option.textContent);
const openedState = () =>
  JSON.parse(screen.getByTestId("opened-state").textContent);
// Picks a topic from the Scope list, once its lens's topics are read.
async function pickTopic(name) {
  fireEvent.mouseDown(combobox("Scope"));
  fireEvent.click(await screen.findByRole("option", { name }));
  await waitFor(() => expect(combobox("Scope")).toHaveTextContent(name));
}

beforeEach(() => {
  state.config = LIVE;
  state.configAsked = [];
  state.catalogReads = [];
  state.topics = {
    want: { topics: [{ id: REFUND, name: "Refund status", sessions: 40 }] },
    short: { topics: [{ id: SLOW, name: "Slow answers", sessions: 9 }] },
  };
  vi.mocked(readLiveTopics).mockReset();
  vi.mocked(readLiveTopics).mockImplementation(async (kind, params) => {
    return state.topics[params.lens] ?? { topics: [] };
  });
  vi.mocked(axios.post).mockReset();
  vi.mocked(axios.post).mockResolvedValue({
    data: { status: true, result: { id: "e9", status: "pending" } },
  });
});

describe("Explain a number, with Topics on", () => {
  it("starts on the whole project, and reads the topics only once Scope opens", async () => {
    renderDialog();
    expect(combobox("Scope")).toHaveTextContent("Whole project");
    expect(combobox("Measure")).toHaveTextContent("Error rate");
    expect(readLiveTopics).not.toHaveBeenCalled();
    fireEvent.mouseDown(combobox("Scope"));
    await waitFor(() =>
      expect(optionNames()).toEqual([
        "Whole project",
        "Refund status",
        "Slow answers",
      ]),
    );
    // Each lens's topics under its name, over the dialog's window.
    const listbox = screen.getByRole("listbox");
    expect(within(listbox).getByText("What users want")).toBeInTheDocument();
    expect(
      within(listbox).getByText("Where it falls short"),
    ).toBeInTheDocument();
    expect(readLiveTopics).toHaveBeenCalledWith(
      "overview",
      expect.objectContaining({ project_id: "p1", lens: "want" }),
      expect.anything(),
    );
    const [, params] = vi.mocked(readLiveTopics).mock.calls[0];
    expect(Date.parse(params.end) - Date.parse(params.start)).toBe(
      14 * 24 * 3600 * 1000,
    );
  });

  it("reads no topics for the map-only lens or a lens that is switched off", async () => {
    state.config = {
      data: {
        ...LIVE.data,
        lenses: [
          ...LIVE.data.lenses,
          { id: "did", name: "What the AI did", map_only: true },
          { id: "feel", name: "How users feel", enabled: false },
        ],
      },
      isLoading: false,
    };
    renderDialog();
    fireEvent.mouseDown(combobox("Scope"));
    await waitFor(() =>
      expect(optionNames()).toEqual([
        "Whole project",
        "Refund status",
        "Slow answers",
      ]),
    );
    const lenses = vi.mocked(readLiveTopics).mock.calls.map(([, p]) => p.lens);
    expect(lenses).not.toContain("did");
    expect(lenses).not.toContain("feel");
    const listbox = screen.getByRole("listbox");
    expect(within(listbox).queryByText("What the AI did")).toBeNull();
  });

  it("explains a topic on its lens's own measures, in the project's words", async () => {
    renderDialog();
    await pickTopic("Refund status");
    // The lens's default, as its topic page names it on runs.
    await waitFor(() =>
      expect(combobox("Measure")).toHaveTextContent("Task completed"),
    );
    expect(state.catalogReads).toContainEqual({
      kind: "measures",
      params: { project_id: "p1", lens: "want" },
      enabled: true,
    });
    fireEvent.mouseDown(combobox("Measure"));
    expect(
      await screen.findByRole("option", { name: "Return rate" }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("option", { name: "Thumbs-down rate" }),
    ).toBeNull();
    expect(screen.queryByRole("option", { name: "Plan tier" })).toBeNull();
  });

  it("starts a topic's explanation as Topics starts one, and names it while it loads", async () => {
    renderDialog();
    await pickTopic("Refund status");
    await waitFor(() =>
      expect(combobox("Measure")).toHaveTextContent("Task completed"),
    );
    fireEvent.click(within(dialog()).getByRole("button", { name: "Start" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const [path, body] = vi.mocked(axios.post).mock.calls[0];
    expect(path).toBe(START_PATH);
    expect(body).toEqual(
      topicWhyBody({
        projectId: "p1",
        topicId: REFUND,
        lens: "want",
        measure: "resolution_rate",
        start: body.start,
        end: body.end,
      }),
    );
    expect(body.bucket).toBe("day");
    expect(body.metric).toEqual({
      type: "topic_measure",
      id: "resolution_rate",
      topic_id: REFUND,
      lens: "want",
    });
    expect(Date.parse(body.end) - Date.parse(body.start)).toBe(
      14 * 24 * 3600 * 1000,
    );
    expect(await screen.findByText("opened e9")).toBeInTheDocument();
    expect(openedState()).toEqual({
      from: "weekly-changes",
      subject: { topic: true, name: "Refund status", lens: "want" },
    });
  });

  it("keeps the whole project's body as it was", async () => {
    renderDialog();
    fireEvent.click(within(dialog()).getByRole("button", { name: "Start" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const [, body] = vi.mocked(axios.post).mock.calls[0];
    expect(body).toEqual({
      project_id: "p1",
      metric: { type: "system_metric", id: "error_rate" },
      start: expect.any(String),
      end: expect.any(String),
      bucket: "hour",
    });
    expect(await screen.findByText("opened e9")).toBeInTheDocument();
    expect(openedState()).toEqual({
      from: "weekly-changes",
      subject: { topic: false, name: "Error rate", lens: null },
    });
  });

  it("names a latency as the page it opens names it once read", async () => {
    renderDialog();
    fireEvent.mouseDown(combobox("Measure"));
    fireEvent.click(
      await screen.findByRole("option", { name: "Latency (median)" }),
    );
    await waitFor(() =>
      expect(combobox("Measure")).toHaveTextContent("Latency (median)"),
    );
    fireEvent.click(within(dialog()).getByRole("button", { name: "Start" }));
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const [, body] = vi.mocked(axios.post).mock.calls[0];
    expect(body.metric).toEqual({ type: "system_metric", id: "latency_p50" });
    expect(await screen.findByText("opened e9")).toBeInTheDocument();
    // The crumb the page shows while it loads is the one it keeps.
    expect(openedState()).toEqual({
      from: "weekly-changes",
      subject: { topic: false, name: "Latency (typical)", lens: null },
    });
  });

  it("says a lens's topics are loading while they are read", async () => {
    vi.mocked(readLiveTopics).mockImplementation(() => new Promise(() => {}));
    renderDialog();
    fireEvent.mouseDown(combobox("Scope"));
    const loading = await screen.findAllByText("Loading topics");
    expect(loading).toHaveLength(2);
    expect(loading[0].closest("li")).toHaveAttribute("aria-disabled", "true");
  });
});

describe("Explain a number, with Topics off", () => {
  it.each([
    ["off", { data: { status: "off", lenses: [] }, isLoading: false }],
    ["unreadable", { data: undefined, isError: true, isLoading: false }],
  ])("has no Scope while Topics is %s", (_label, config) => {
    state.config = config;
    renderDialog();
    expect(
      within(dialog()).queryByRole("combobox", { name: /^Scope/ }),
    ).toBeNull();
    expect(combobox("Measure")).toHaveTextContent("Error rate");
    expect(readLiveTopics).not.toHaveBeenCalled();
  });

  it("reads nothing while it is closed", () => {
    renderDialog({ open: false });
    expect(state.configAsked.every((asked) => !asked)).toBe(true);
    expect(readLiveTopics).not.toHaveBeenCalled();
  });
});
