/* eslint-disable react/prop-types */
import React from "react";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MenuList } from "@mui/material";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import {
  TrackAsTopicMenuItems,
  forgetTrackedTopics,
  groupingName,
  useTrackAsTopicDone,
} from "../TrackAsTopicMenuItems";

const state = vi.hoisted(() => ({
  topicsTab: true,
  mode: "live",
  config: null,
  canRun: true,
}));
const track = vi.hoisted(() => ({ mutateAsync: vi.fn() }));
const createLens = vi.hoisted(() => ({ mutateAsync: vi.fn() }));
const invalidate = vi.hoisted(() => vi.fn());

vi.mock("src/sections/topics/explore/api/configApi", () => ({
  useTopicsConfig: () => ({ data: state.config }),
  useTopicsMode: () => state.mode,
  useCreateLens: () => createLens,
}));
vi.mock("src/sections/topics/explore/api/trackApi", () => ({
  useTrackTopic: () => track,
}));
vi.mock("src/sections/topics/explore/api/topicsKeys", () => ({
  invalidateTopics: invalidate,
}));
vi.mock("src/sections/topics/topicsTabFlag", () => ({
  useTopicsTabEnabled: () => state.topicsTab,
}));
vi.mock("src/sections/projects/runPermission", async (importOriginal) => ({
  ...(await importOriginal()),
  useCanStartRuns: () => state.canRun,
}));
vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const BUILTINS = [
  { id: "want", name: "What users want", builtin: true, enabled: true },
  { id: "short", name: "Where AI falls short", builtin: true, enabled: true },
  { id: "feel", name: "How users feel", builtin: true, enabled: true },
];
const CONFIG = {
  status: "live",
  unit: "sessions",
  unit_label: { one: "session", many: "sessions" },
  lenses: BUILTINS,
  coverage: { sessions_total: 184230 },
};
const RUN = {
  taskId: "task-1",
  total: 120,
  summary: { counts: { "cfg-1": { Yes: 80, No: 40 } } },
};
const YES_NO = {
  configId: "cfg-1",
  question: "Was the issue resolved?",
  answerType: "yes_no",
  labels: ["Yes", "No"],
};
const CATEGORY = {
  configId: "cfg-2",
  question: "What kind of task was it?",
  answerType: "category",
  labels: ["Refund", "Order status", "Account", "Other"],
};
const NAME = "No: Was the issue resolved";
const TRACK_LINE = `Track the “No” sessions as “${NAME}”`;
const CAPTION =
  "Only the problem answer (“No”) becomes a topic. Topics then counts it on every session, not only these 120.";
const ADDED_TOAST =
  "Added to Topics › Where AI falls short. It sorts the last 30 days first, so the topic has a trend from day one; the page still shows Past 7D.";
const EXISTING = {
  topic_id: "t9",
  name: "Issue not resolved",
  lens: "short",
  sessions_week: 3410,
};
const LENS_NAME = "From Ask: What kind of task was it";

function LocationProbe() {
  const location = useLocation();
  return (
    <div data-testid="location">{`${location.pathname}${location.search}`}</div>
  );
}

// What a host button reads, from the same hook the Ask run's header uses.
function DoneProbe({ run, task }) {
  const done = useTrackAsTopicDone({ projectId: "p1", run, task });
  return <div data-testid="done">{done || "Track as topic"}</div>;
}

function renderItem(props = {}, { hostKeyDown } = {}) {
  const onDone = vi.fn();
  const tree = (extra = {}) => (
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={["/dashboard/insights/p1/ask"]}>
        <MenuList onKeyDown={hostKeyDown}>
          <TrackAsTopicMenuItems
            projectId="p1"
            run={RUN}
            task={YES_NO}
            onDone={onDone}
            {...props}
            {...extra}
          />
        </MenuList>
        <DoneProbe run={props.run || RUN} task={props.task || YES_NO} />
        <LocationProbe />
      </MemoryRouter>
    </QueryClientProvider>
  );
  const view = render(tree());
  return { ...view, onDone, rerenderItem: () => view.rerender(tree()) };
}

// The host menu is aria-hidden while the follow-up menu is open.
const topItem = (name) => screen.getByRole("menuitem", { name, hidden: true });
const queryTopItem = (name) =>
  screen.queryByRole("menuitem", { name, hidden: true });
const choice = async (text) =>
  (await screen.findByText(text)).closest('[role="menuitem"]');
const where = () => screen.getByTestId("location").textContent;
const lastToast = () => vi.mocked(enqueueSnackbar).mock.calls.at(-1);

/** Renders a toast's action and clicks it. */
function clickToastAction(label) {
  const { action } = lastToast()[1];
  const { container } = render(<>{action("toast-1")}</>);
  fireEvent.click(
    within(container).getByRole("button", { name: label, hidden: true }),
  );
}

beforeEach(() => {
  state.topicsTab = true;
  state.mode = "live";
  state.config = CONFIG;
  state.canRun = true;
  track.mutateAsync.mockReset();
  createLens.mutateAsync.mockReset();
  invalidate.mockReset();
  vi.mocked(enqueueSnackbar).mockClear();
  forgetTrackedTopics();
});

describe("visibility", () => {
  it("shows nothing with the Topics tab off", () => {
    state.topicsTab = false;
    renderItem();
    expect(queryTopItem("Track as topic")).toBeNull();
  });

  it("shows nothing unless Topics is live", () => {
    for (const mode of ["setup", "bridge", "backfilling", "paused"]) {
      state.mode = mode;
      const { unmount } = renderItem();
      expect(queryTopItem("Track as topic")).toBeNull();
      unmount();
    }
  });

  it("shows nothing before the run or the question is saved", () => {
    const { unmount } = renderItem({ run: { ...RUN, taskId: null } });
    expect(queryTopItem("Track as topic")).toBeNull();
    unmount();
    renderItem({ task: { ...YES_NO, configId: null } });
    expect(queryTopItem("Track as topic")).toBeNull();
  });
});

describe("Yes/No: the problem answer as a topic", () => {
  it("says what it adds, and where", () => {
    renderItem();
    expect(topItem("Track as topic")).toHaveAttribute(
      "title",
      `Adds the “No” sessions (the problem answer) as “${NAME}” in Where AI falls short.`,
    );
  });

  it("asks once more, then adds the topic", async () => {
    track.mutateAsync.mockResolvedValueOnce({
      topic_id: "t-new",
      status: "sorting",
      already_exists: false,
      existing: null,
      near_duplicate: null,
    });
    const { onDone, rerenderItem } = renderItem();
    expect(screen.getByTestId("done")).toHaveTextContent("Track as topic");
    fireEvent.click(topItem("Track as topic"));
    expect(await screen.findByText(CAPTION)).toBeInTheDocument();
    expect(
      screen.getByText("40 here answered “No” · Where AI falls short."),
    ).toBeInTheDocument();
    expect(track.mutateAsync).not.toHaveBeenCalled();

    fireEvent.click(await choice(TRACK_LINE));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        ADDED_TOAST,
        expect.objectContaining({ variant: "success" }),
      ),
    );
    expect(track.mutateAsync).toHaveBeenCalledWith({
      project_id: "p1",
      lens: "short",
      name: NAME,
      description: "Sessions answered “No” to: Was the issue resolved?",
      force: false,
      from: {
        kind: "ask",
        task_id: "task-1",
        config_id: "cfg-1",
        answer: "No",
      },
    });
    expect(invalidate).toHaveBeenCalledWith(expect.anything(), "p1");
    expect(onDone).toHaveBeenCalled();

    rerenderItem();
    const done = topItem("Open topic");
    expect(done).toHaveAttribute(
      "title",
      `Topics › Where AI falls short · “${NAME}” · sorting the last 30 days`,
    );
    // A host's button reads the same once it renders again.
    expect(screen.getByTestId("done")).toHaveTextContent("Open topic");

    // The live topic it added, not a report's sample.
    clickToastAction("Open topic");
    expect(where()).toBe(
      "/dashboard/insights/p1/topics/short/t-new?source=live",
    );
  });

  it("opens the topic it added", async () => {
    track.mutateAsync.mockResolvedValueOnce({
      topic_id: "t-new",
      already_exists: false,
    });
    const { onDone } = renderItem();
    fireEvent.click(topItem("Track as topic"));
    fireEvent.click(await choice(TRACK_LINE));
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1));
    fireEvent.click(topItem("Open topic"));
    expect(where()).toBe(
      "/dashboard/insights/p1/topics/short/t-new?source=live",
    );
    expect(onDone).toHaveBeenCalledTimes(2);
  });

  it("remembers it on the next visit to the menu", async () => {
    track.mutateAsync.mockResolvedValueOnce({
      topic_id: "t-new",
      already_exists: false,
    });
    const { unmount } = renderItem();
    fireEvent.click(topItem("Track as topic"));
    fireEvent.click(await choice(TRACK_LINE));
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    unmount();
    renderItem();
    expect(topItem("Open topic")).toBeInTheDocument();
    expect(screen.getByTestId("done")).toHaveTextContent("Open topic");
  });

  it("uses the answer in focus", async () => {
    renderItem({ task: { ...YES_NO, problem: { answer: "Yes", count: 80 } } });
    fireEvent.click(topItem("Track as topic"));
    expect(
      await screen.findByText(
        "Only the problem answer (“Yes”) becomes a topic. Topics then counts it on every session, not only these 120.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        "Track the “Yes” sessions as “Yes: Was the issue resolved”",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText("80 here answered “Yes” · Where AI falls short."),
    ).toBeInTheDocument();
  });

  it("falls back to What users want without Where AI falls short", () => {
    state.config = {
      ...CONFIG,
      lenses: [BUILTINS[0], { ...BUILTINS[1], enabled: false }, BUILTINS[2]],
    };
    renderItem();
    expect(topItem("Track as topic")).toHaveAttribute(
      "title",
      `Adds the “No” sessions (the problem answer) as “${NAME}” in What users want.`,
    );
  });

  it("names it after the topic the run came from", () => {
    const { unmount } = renderItem({
      task: {
        ...YES_NO,
        topic: { id: "t1", name: "Refund status", lens: "want" },
      },
    });
    expect(topItem("Track as topic")).toHaveAttribute(
      "title",
      "Adds the “No” sessions (the problem answer) as “Refund status: answered No” in Where AI falls short.",
    );
    unmount();
    renderItem({
      task: {
        ...YES_NO,
        topic: { id: "t2", name: "Frustrated", lens: "feel" },
      },
    });
    expect(topItem("Track as topic")).toHaveAttribute(
      "title",
      "Adds the “No” sessions (the problem answer) as “Frustrated: answered No” in How users feel.",
    );
  });

  // ask.js:657: a topic's question names its Yes and No conversations.
  it("names it with the topic's own name for that answer", () => {
    renderItem({
      task: {
        ...YES_NO,
        topic: { id: "t1", name: "Refund status", lens: "want" },
        trackNames: ["said done while pending", "status reported correctly"],
      },
    });
    expect(topItem("Track as topic")).toHaveAttribute(
      "title",
      "Adds the “No” sessions (the problem answer) as “Refund status: status reported correctly” in Where AI falls short.",
    );
  });

  it("uses the project's own unit words", async () => {
    state.config = { ...CONFIG, unit_label: { one: "call", many: "calls" } };
    renderItem();
    fireEvent.click(topItem("Track as topic"));
    expect(
      await screen.findByText(
        "Only the problem answer (“No”) becomes a topic. Topics then counts it on every call, not only these 120.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(`Track the “No” calls as “${NAME}”`),
    ).toBeInTheDocument();
  });

  it("can't be used by a viewer", () => {
    state.canRun = false;
    renderItem();
    const item = topItem("Track as topic");
    expect(item).toHaveAttribute("aria-disabled", "true");
    expect(item).toHaveAttribute("title", "Viewers can't add topics.");
    fireEvent.click(item);
    expect(screen.queryByText(CAPTION)).toBeNull();
  });

  it("can't add an answer no one gave", () => {
    renderItem({ task: { ...YES_NO, problem: { answer: "No", count: 0 } } });
    const item = topItem("Track as topic");
    expect(item).toHaveAttribute("aria-disabled", "true");
    expect(item).toHaveAttribute("title", "No sessions answered “No” yet.");
  });

  it("says why it couldn't add the topic", async () => {
    track.mutateAsync.mockRejectedValueOnce({
      response: {
        status: 409,
        data: { message: "Turn on Topics for this project first." },
      },
    });
    const { onDone } = renderItem();
    fireEvent.click(topItem("Track as topic"));
    fireEvent.click(await choice(TRACK_LINE));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Turn on Topics for this project first.",
        { variant: "error" },
      ),
    );
    expect(onDone).toHaveBeenCalled();
    expect(topItem("Track as topic")).toBeInTheDocument();
  });

  it("says to try later when the server fails", async () => {
    track.mutateAsync.mockRejectedValueOnce(new Error("Network Error"));
    renderItem();
    fireEvent.click(topItem("Track as topic"));
    fireEvent.click(await choice(TRACK_LINE));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Couldn't add it right now. Try again later.",
        { variant: "error" },
      ),
    );
  });

  it("keeps its keys away from the host menu", async () => {
    const hostKeyDown = vi.fn();
    renderItem({}, { hostKeyDown });
    fireEvent.click(topItem("Track as topic"));
    const item = await choice(TRACK_LINE);
    fireEvent.keyDown(item, { key: "ArrowDown" });
    fireEvent.keyDown(item, { key: "t" });
    expect(hostKeyDown).not.toHaveBeenCalled();
  });
});

describe("Yes/No: a topic Topics already counts", () => {
  const duplicate = () =>
    track.mutateAsync.mockResolvedValueOnce({
      data: {
        result: {
          topic_id: null,
          status: "sorting",
          already_exists: true,
          existing: EXISTING,
          near_duplicate: null,
        },
      },
    });

  async function openDuplicate(props) {
    duplicate();
    const view = renderItem(props);
    fireEvent.click(topItem("Track as topic"));
    fireEvent.click(await choice(TRACK_LINE));
    await screen.findByText("Open the existing topic “Issue not resolved”");
    return view;
  }

  it("recommends the existing topic first", async () => {
    const { onDone } = await openDuplicate();
    expect(
      screen.getByText(
        "Topics already counts this: 3,410 sessions this week in Where AI falls short. Recommended.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(`Add anyway: ${TRACK_LINE}`)).toBeInTheDocument();
    expect(onDone).not.toHaveBeenCalled();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("opens the existing topic", async () => {
    const { onDone } = await openDuplicate();
    fireEvent.click(
      await choice("Open the existing topic “Issue not resolved”"),
    );
    expect(where()).toBe("/dashboard/insights/p1/topics/short/t9?source=live");
    expect(onDone).toHaveBeenCalled();
    expect(track.mutateAsync).toHaveBeenCalledTimes(1);
  });

  it("adds a second topic only after one more yes", async () => {
    await openDuplicate();
    fireEvent.click(await choice(`Add anyway: ${TRACK_LINE}`));
    expect(
      await screen.findByText(
        "This overlaps a topic Topics already counts (3,410 sessions). Add it anyway?",
      ),
    ).toBeInTheDocument();
    expect(track.mutateAsync).toHaveBeenCalledTimes(1);

    track.mutateAsync.mockResolvedValueOnce({
      topic_id: "t10",
      status: "sorting",
      already_exists: true,
      existing: EXISTING,
    });
    fireEvent.click(await choice(`Yes, add “${NAME}” as a second topic`));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        ADDED_TOAST,
        expect.objectContaining({ variant: "success" }),
      ),
    );
    expect(track.mutateAsync).toHaveBeenLastCalledWith(
      expect.objectContaining({ force: true, name: NAME, lens: "short" }),
    );
    clickToastAction("Open topic");
    expect(where()).toBe("/dashboard/insights/p1/topics/short/t10?source=live");
  });

  it("can still open the existing topic instead", async () => {
    await openDuplicate();
    fireEvent.click(await choice(`Add anyway: ${TRACK_LINE}`));
    fireEvent.click(await choice("No, open “Issue not resolved” instead"));
    expect(where()).toBe("/dashboard/insights/p1/topics/short/t9?source=live");
    expect(track.mutateAsync).toHaveBeenCalledTimes(1);
  });

  it("takes an answer tracked before as done", async () => {
    track.mutateAsync.mockResolvedValueOnce({
      topic_id: "t5",
      status: "sorting",
      already_exists: true,
    });
    const { onDone } = renderItem();
    fireEvent.click(topItem("Track as topic"));
    fireEvent.click(await choice(TRACK_LINE));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Already tracked as a topic.",
        expect.objectContaining({ variant: "info" }),
      ),
    );
    expect(onDone).toHaveBeenCalled();
    expect(invalidate).not.toHaveBeenCalled();
    expect(topItem("Open topic")).toBeInTheDocument();
    clickToastAction("Open topic");
    expect(where()).toBe("/dashboard/insights/p1/topics/short/t5?source=live");
  });
});

describe("Categories: a Topics grouping of the labels", () => {
  it("names the grouping after the question", () => {
    expect(groupingName("What kind of task was it?")).toBe(LENS_NAME);
    // A long question is cut at a word, never inside one.
    expect(
      groupingName("Which product area did the user ask about most?"),
    ).toBe("From Ask: Which product area did the…");
  });

  it("says what it adds", () => {
    renderItem({ task: CATEGORY });
    expect(topItem("Track as topic")).toHaveAttribute(
      "title",
      `Adds a Topics tab “${LENS_NAME}” with your 4 labels, counted on all 184.2K sessions.`,
    );
  });

  it("adds the grouping in one click", async () => {
    createLens.mutateAsync.mockResolvedValueOnce({
      lens_id: "ask-what-kind",
      status: "sorting",
      estimate: null,
    });
    const { onDone, rerenderItem } = renderItem({ task: CATEGORY });
    expect(screen.getByTestId("done")).toHaveTextContent("Track as topic");
    fireEvent.click(topItem("Track as topic"));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        `Added a Topics tab “${LENS_NAME}” with 4 labels. Sorting this week first, then the last 30 days.`,
        expect.objectContaining({ variant: "success" }),
      ),
    );
    expect(createLens.mutateAsync).toHaveBeenCalledWith({
      project_id: "p1",
      name: LENS_NAME,
      question: "What kind of task was it?",
      mode: "list",
      labels: ["Refund", "Order status", "Account", "Other"],
      from: { kind: "ask", task_id: "task-1", config_id: "cfg-2" },
    });
    expect(track.mutateAsync).not.toHaveBeenCalled();
    expect(invalidate).toHaveBeenCalledWith(expect.anything(), "p1");
    expect(onDone).toHaveBeenCalled();
    await waitFor(() =>
      expect(topItem("Open in Topics")).toHaveAttribute(
        "title",
        `Topics tab “${LENS_NAME}” · sorting this week first, then the last 30 days`,
      ),
    );
    rerenderItem();
    expect(screen.getByTestId("done")).toHaveTextContent("Open in Topics");
    clickToastAction("Open Topics");
    expect(where()).toBe("/dashboard/insights/p1/topics?lens=ask-what-kind");
  });

  it("shows it is working while the request runs", async () => {
    let finish;
    createLens.mutateAsync.mockReturnValueOnce(
      new Promise((resolve) => {
        finish = resolve;
      }),
    );
    renderItem({ task: CATEGORY });
    fireEvent.click(topItem("Track as topic"));
    await waitFor(() =>
      expect(topItem("Track as topic")).toHaveAttribute(
        "aria-disabled",
        "true",
      ),
    );
    expect(screen.getByRole("progressbar")).toBeInTheDocument();
    fireEvent.click(topItem("Track as topic"));
    expect(createLens.mutateAsync).toHaveBeenCalledTimes(1);
    finish({ lens_id: "ask-what-kind" });
    await waitFor(() => expect(topItem("Open in Topics")).toBeInTheDocument());
  });

  it("opens a grouping of the same question instead of adding another", () => {
    state.config = {
      ...CONFIG,
      lenses: [
        ...BUILTINS,
        {
          id: "ask-kind",
          name: LENS_NAME,
          mode: "list",
          question: "What kind of task was it?",
          labels: CATEGORY.labels,
        },
      ],
    };
    const { onDone } = renderItem({ task: CATEGORY });
    expect(screen.getByTestId("done")).toHaveTextContent("Open in Topics");
    fireEvent.click(topItem("Open in Topics"));
    expect(where()).toBe("/dashboard/insights/p1/topics?lens=ask-kind");
    expect(onDone).toHaveBeenCalled();
    expect(createLens.mutateAsync).not.toHaveBeenCalled();
  });

  it("says why it can't add the grouping", () => {
    const cases = [
      [{ canRun: false }, CATEGORY, "Viewers can't add topics."],
      [{}, { ...CATEGORY, labels: ["Only"] }, "Needs at least 2 labels."],
      [
        {},
        {
          ...CATEGORY,
          labels: Array.from({ length: 21 }, (_, i) => `Label ${i}`),
        },
        "A grouping holds up to 20 labels.",
      ],
      [
        {},
        { ...CATEGORY, labels: ["Refund", "x".repeat(61)] },
        "Labels must be 60 characters or fewer.",
      ],
      [
        {},
        { ...CATEGORY, labels: ["Refund", "Refund"] },
        "Each label can appear once.",
      ],
      [
        {
          config: {
            ...CONFIG,
            lenses: [
              ...BUILTINS,
              ...Array.from({ length: 5 }, (_, i) => ({
                id: `own-${i}`,
                name: `Own ${i}`,
                mode: "auto",
                question: `Question ${i}`,
              })),
            ],
          },
        },
        CATEGORY,
        "This project already has 8 groupings.",
      ],
    ];
    for (const [setup, task, reason] of cases) {
      state.canRun = setup.canRun ?? true;
      state.config = setup.config ?? CONFIG;
      const { unmount } = renderItem({ task });
      const item = topItem("Track as topic");
      expect(item).toHaveAttribute("aria-disabled", "true");
      expect(item).toHaveAttribute("title", reason);
      fireEvent.click(item);
      unmount();
    }
    expect(createLens.mutateAsync).not.toHaveBeenCalled();
  });

  it("says why it couldn't add the grouping", async () => {
    createLens.mutateAsync.mockRejectedValueOnce({
      response: {
        status: 400,
        data: { message: "A project can have up to 8 lenses." },
      },
    });
    renderItem({ task: CATEGORY });
    fireEvent.click(topItem("Track as topic"));
    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "A project can have up to 8 lenses.",
        { variant: "error" },
      ),
    );
    expect(topItem("Track as topic")).toBeInTheDocument();
  });
});
