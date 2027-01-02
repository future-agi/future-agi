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

const state = vi.hoisted(() => ({
  hub: true,
  topics: true,
  mode: "live",
  config: null,
  tracked: [],
  reads: 0,
  canRun: true,
}));
const track = vi.hoisted(() => ({ mutateAsync: vi.fn() }));
const invalidate = vi.hoisted(() => vi.fn());

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
  closeSnackbar: vi.fn(),
}));
vi.mock("src/sections/insights-hub/hubContext", async (importOriginal) => ({
  ...(await importOriginal()),
  useInsightsHub: () => ({ inHub: state.hub }),
}));
vi.mock("src/sections/topics/topicsTabFlag", async (importOriginal) => ({
  ...(await importOriginal()),
  useTopicsTabEnabled: () => state.topics,
}));
vi.mock("src/sections/projects/runPermission", async (importOriginal) => ({
  ...(await importOriginal()),
  useCanStartRuns: () => state.canRun,
}));
vi.mock("src/sections/topics/explore/api/configApi", () => ({
  useTopicsMode: () => {
    state.reads += 1;
    return state.mode;
  },
  useTopicsConfig: () => ({ data: state.config }),
}));
vi.mock("src/sections/topics/explore/api/topicsKeys", () => ({
  invalidateTopics: invalidate,
}));
vi.mock("src/sections/topics/explore/api/trackApi", () => ({
  useTrackTopic: () => track,
  useTrackedCategories: (pid, configId, { enabled }) => {
    if (enabled) state.reads += 1;
    return { data: enabled ? state.tracked : undefined };
  },
  trackKeys: {
    tracked: (pid, cid) => ["topics", "track", "tracked", pid, cid],
    matched: (pid, cid) => ["topics", "track", "matched", pid, cid],
  },
}));

import {
  CategoryTracking,
  InTopicsChip,
  TrackCategoryMenuItem,
  targetLens,
} from "../TrackCategoryMenuItem";

const BUILTINS = [
  { id: "want", name: "What users want", enabled: true },
  { id: "short", name: "Where AI falls short", enabled: true },
  { id: "feel", name: "How users feel", enabled: true },
];
const CONFIG = {
  status: "live",
  unit: "sessions",
  unit_label: { one: "session", many: "sessions" },
  lenses: BUILTINS,
};
const RUN = { id: "run-1", config_id: "cfg-1" };
const CATEGORY = {
  id: "c1",
  name: "Refunds",
  description: "Users asking for their money back.",
};
const TIP_ADD =
  "Adds it to Topics · What users want, counted on every new session";

function Where() {
  const { pathname, search } = useLocation();
  return <div data-testid="where">{`${pathname}${search}`}</div>;
}

function renderItem(props = {}, client = new QueryClient()) {
  const onClose = vi.fn();
  const view = render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={["/dashboard/insights/p1/reports"]}>
        <MenuList>
          <TrackCategoryMenuItem
            projectId="p1"
            config={{ id: "cfg-1" }}
            run={RUN}
            category={CATEGORY}
            lensId="want"
            lensName="What users want"
            unitOne="session"
            onClose={onClose}
            {...props}
          />
        </MenuList>
        <Where />
      </MemoryRouter>
    </QueryClientProvider>,
  );
  return { onClose, unmount: view.unmount };
}

const item = () => screen.getByRole("menuitem", { name: "Track as a topic" });
const openItem = () => screen.getByRole("menuitem", { name: "Open in Topics" });
const lastToast = () => vi.mocked(enqueueSnackbar).mock.calls.at(-1);

/** Renders the last toast's action and clicks it. */
function clickToastAction(label) {
  const { action } = lastToast()[1];
  const { container } = render(
    <MemoryRouter>{action("toast-1")}</MemoryRouter>,
  );
  fireEvent.click(within(container).getByRole("button", { name: label }));
}

beforeEach(() => {
  state.hub = true;
  state.topics = true;
  state.mode = "live";
  state.config = CONFIG;
  state.tracked = [];
  state.reads = 0;
  state.canRun = true;
  track.mutateAsync.mockReset();
  invalidate.mockReset();
  vi.mocked(enqueueSnackbar).mockClear();
});

describe("TrackCategoryMenuItem", () => {
  it("is greyed out with its reason for a Viewer, whom the server refuses", () => {
    state.canRun = false;
    const { onClose } = renderItem();
    expect(item()).toHaveAttribute("title", "Viewers can't add topics.");
    expect(item()).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(item());
    expect(track.mutateAsync).not.toHaveBeenCalled();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("still leads a Viewer to a category that is a topic already", () => {
    state.canRun = false;
    renderItem({ tracked: { topic_id: "t1", lens: "want", sorting: false } });
    expect(openItem()).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.click(openItem());
    expect(track.mutateAsync).not.toHaveBeenCalled();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(screen.getAllByTestId("where").at(-1)).toHaveTextContent(
      "/dashboard/insights/p1/topics?lens=want",
    );
  });

  it("adds the category with the exact body and says it is sorting", async () => {
    track.mutateAsync.mockResolvedValueOnce({
      topic_id: "t-new",
      status: "sorting",
      already_exists: false,
      existing: null,
      near_duplicate: null,
    });
    const { onClose } = renderItem();
    expect(item()).toHaveAttribute("title", TIP_ADD);

    fireEvent.click(item());

    expect(onClose).toHaveBeenCalled();
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    expect(track.mutateAsync).toHaveBeenCalledWith({
      project_id: "p1",
      lens: "want",
      name: "Refunds",
      description: "Users asking for their money back.",
      force: false,
      from: {
        kind: "insights",
        config_id: "cfg-1",
        run_id: "run-1",
        category_id: "c1",
      },
    });
    const [text, options] = lastToast();
    expect(text).toBe(
      "Added to Topics · What users want · sorting the last 30 days",
    );
    expect(options.variant).toBe("success");
    expect(invalidate).toHaveBeenCalledWith(expect.anything(), "p1");
    clickToastAction("Open Topics");
    expect(screen.getAllByTestId("where").at(-1)).toHaveTextContent(
      "/dashboard/insights/p1/topics?lens=want",
    );
  });

  it("names a near duplicate in the created toast", async () => {
    track.mutateAsync.mockResolvedValueOnce({
      topic_id: "t-new",
      already_exists: false,
      existing: null,
      near_duplicate: { topic_id: "t2", name: "Refund status" },
    });
    renderItem();
    fireEvent.click(item());
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    expect(lastToast()[0]).toBe(
      "Added to Topics · What users want · sorting the last 30 days. It looks close to “Refund status”: merge them in Edit topics if they are the same.",
    );
  });

  it("opens the topic Topics already counts it as", async () => {
    track.mutateAsync.mockResolvedValueOnce({
      topic_id: "t9",
      status: "sorting",
      already_exists: true,
      existing: {
        topic_id: "t9",
        name: "Card declined",
        lens: "short",
        sessions_week: 980,
        reason: "matches",
      },
      near_duplicate: null,
    });
    renderItem();
    fireEvent.click(item());
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    const [text, options] = lastToast();
    expect(text).toBe("Already a topic in Where AI falls short: Card declined");
    expect(options.variant).toBe("info");
    // The live topic, not a report's sample.
    clickToastAction("Open topic");
    expect(screen.getAllByTestId("where").at(-1)).toHaveTextContent(
      "/dashboard/insights/p1/topics/short/t9?source=live",
    );
  });

  it("opens the matching topic from then on, without asking again", async () => {
    track.mutateAsync.mockResolvedValueOnce({
      topic_id: "t9",
      already_exists: true,
      existing: {
        topic_id: "t9",
        name: "Card declined",
        lens: "short",
        reason: "matches",
      },
    });
    const client = new QueryClient();
    const first = renderItem({}, client);
    fireEvent.click(item());
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    first.unmount();

    // The row's menu opened again: the item says where it leads.
    const again = renderItem({}, client);
    expect(openItem()).toHaveAttribute(
      "title",
      "Topics already counts this as “Card declined” in Where AI falls short. Opens that topic.",
    );
    fireEvent.click(openItem());
    expect(track.mutateAsync).toHaveBeenCalledTimes(1);
    expect(screen.getAllByTestId("where").at(-1)).toHaveTextContent(
      "/dashboard/insights/p1/topics/short/t9?source=live",
    );
    again.unmount();
    // Another category of the same report still offers to track it.
    renderItem({ category: { ...CATEGORY, id: "c2" } }, client);
    expect(item()).toHaveAttribute("title", TIP_ADD);
  });

  it("says a category added before is already in Topics", async () => {
    track.mutateAsync.mockResolvedValueOnce({
      topic_id: "t1",
      status: "sorting",
      already_exists: true,
    });
    renderItem();
    fireEvent.click(item());
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    expect(lastToast()[0]).toBe("Already added to Topics · What users want");
    clickToastAction("Open topic");
    expect(screen.getAllByTestId("where").at(-1)).toHaveTextContent(
      "/dashboard/insights/p1/topics/want/t1?source=live",
    );
  });

  it("shows the server's refusal, or a plain retry line", async () => {
    track.mutateAsync.mockRejectedValueOnce({
      statusCode: 400,
      response: {
        status: 400,
        data: { message: "This grouping is turned off." },
      },
    });
    renderItem();
    fireEvent.click(item());
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    expect(lastToast()).toEqual([
      "This grouping is turned off.",
      { variant: "error" },
    ]);

    track.mutateAsync.mockRejectedValueOnce(new Error("Network Error"));
    fireEvent.click(item());
    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalledTimes(2));
    expect(lastToast()[0]).toBe("Couldn't add it to Topics. Try again.");
  });

  it("opens Topics for a category already tracked instead of posting it", () => {
    const { onClose } = renderItem({
      tracked: { topic_id: "t1", lens: "want", sorting: true },
    });
    expect(openItem()).toHaveAttribute(
      "title",
      "In Topics · What users want. Sorting the last 30 days. Opens Topics.",
    );
    fireEvent.click(openItem());
    expect(onClose).toHaveBeenCalled();
    expect(track.mutateAsync).not.toHaveBeenCalled();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(screen.getAllByTestId("where").at(-1)).toHaveTextContent(
      "/dashboard/insights/p1/topics?lens=want",
    );
  });

  it("says a tracked category is in Topics once it is sorted", () => {
    renderItem({ tracked: { topic_id: "t1", lens: "want", sorting: false } });
    expect(openItem()).toHaveAttribute(
      "title",
      "In Topics · What users want. Opens Topics.",
    );
  });

  it("a Viewer cannot add a category", () => {
    state.canRun = false;
    const { onClose } = renderItem();
    expect(item()).toHaveAttribute("aria-disabled", "true");
    expect(item()).toHaveAttribute("title", "Viewers can't add topics.");
    expect(item()).toHaveStyle("pointer-events: auto");

    fireEvent.click(item());
    expect(onClose).not.toHaveBeenCalled();
    expect(track.mutateAsync).not.toHaveBeenCalled();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("a Viewer can still open a tracked category", () => {
    state.canRun = false;
    const { onClose } = renderItem({
      tracked: { topic_id: "t1", lens: "want", sorting: false },
    });
    expect(openItem()).not.toHaveAttribute("aria-disabled", "true");

    fireEvent.click(openItem());
    expect(onClose).toHaveBeenCalled();
    expect(track.mutateAsync).not.toHaveBeenCalled();
    expect(screen.getAllByTestId("where").at(-1)).toHaveTextContent(
      "/dashboard/insights/p1/topics?lens=want",
    );
  });
});

describe("InTopicsChip", () => {
  it("says what Topics does with it", () => {
    const { rerender } = render(
      <InTopicsChip item={{ sorting: true }} lensName="What users want" />,
    );
    expect(screen.getByText("In Topics").closest("[title]")).toHaveAttribute(
      "title",
      "Sorting the last 30 days into What users want",
    );
    rerender(
      <InTopicsChip
        item={{ sorting: false }}
        lensName="What users want"
        unitOne="call"
      />,
    );
    expect(screen.getByText("In Topics").closest("[title]")).toHaveAttribute(
      "title",
      "Topics counts this on every new call",
    );
  });

  it("is nothing for a category not tracked", () => {
    render(<InTopicsChip item={undefined} lensName="What users want" />);
    expect(screen.queryByText("In Topics")).toBeNull();
  });
});

describe("CategoryTracking", () => {
  const probe = vi.fn(() => null);
  const renderGate = () =>
    render(
      <CategoryTracking projectId="p1" configId="cfg-1" reportLens="failures">
        {probe}
      </CategoryTracking>,
    );

  beforeEach(() => probe.mockClear());

  it("gives null and reads nothing outside the hub or with Topics off", () => {
    state.hub = false;
    renderGate();
    state.hub = true;
    state.topics = false;
    renderGate();
    expect(probe).toHaveBeenCalledWith(null);
    expect(probe.mock.calls.every(([value]) => value === null)).toBe(true);
    expect(state.reads).toBe(0);
  });

  it("gives null and reads no tracked list unless Topics is live", () => {
    state.mode = "bridge";
    renderGate();
    expect(probe.mock.calls.at(-1)[0]).toBeNull();
    // The mode was read; the tracked list was not.
    expect(state.reads).toBe(1);
  });

  it("maps the tracked categories while live", () => {
    state.tracked = [
      { category_id: "c1", topic_id: "t1", lens: "short", sorting: true },
    ];
    renderGate();
    const value = probe.mock.calls.at(-1)[0];
    expect(value).toMatchObject({
      lensId: "short",
      lensName: "Where AI falls short",
      unitOne: "session",
    });
    expect(value.byCategory.get("c1")).toEqual(state.tracked[0]);
  });
});

describe("targetLens", () => {
  it("is the lens the report's lens runs as, when it is on", () => {
    expect(targetLens("usage", CONFIG)).toBe("want");
    expect(targetLens("failures", CONFIG)).toBe("short");
    expect(targetLens("experience", CONFIG)).toBe("feel");
  });

  it("falls back to What users want when that lens is off or missing", () => {
    const off = {
      ...CONFIG,
      lenses: [BUILTINS[0], { ...BUILTINS[1], enabled: false }],
    };
    expect(targetLens("failures", off)).toBe("want");
    expect(targetLens("experience", off)).toBe("want");
    expect(targetLens("personas", CONFIG)).toBe("want");
    expect(targetLens(undefined, CONFIG)).toBe("want");
  });
});
