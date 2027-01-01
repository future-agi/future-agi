import React from "react";
import {
  fireEvent,
  render,
  renderHook,
  screen,
  waitFor,
} from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

const h = vi.hoisted(() => ({
  start: vi.fn(),
  rows: vi.fn(),
  create: vi.fn(),
  preview: { data: undefined },
  pricing: { data: undefined },
  snack: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({
  enqueueSnackbar: (...args) => h.snack(...args),
  closeSnackbar: vi.fn(),
}));
vi.mock("../../../api/configApi", async (importOriginal) => ({
  ...(await importOriginal()),
  useLensGroupsPreview: () => ({ mutateAsync: h.start, isPending: false }),
  useLensPreview: () => ({ mutateAsync: h.rows, isPending: false }),
  useCreateLens: () => ({ mutateAsync: h.create, isPending: false }),
  useSetupPreview: () => h.preview,
}));
// Every read answers as pricing does, unless a test answers the
// suggestions read on its own (`h.suggest`).
vi.mock("../../liveApi", () => ({
  useLiveRead: (kind, params) =>
    kind === "suggestions" && h.suggest ? h.suggest(params) : h.pricing,
}));

import NewGroupingDrawer from "../NewGroupingDrawer";
import LensSorting from "../LensSorting";
import { lensOptions } from "../../liveModel";
import {
  ADD_GROUPING,
  GROUPING_PICKS,
  attributePicks,
  failedText,
  groupByOptions,
  groupingBody,
  groupingName,
  groupingPicks,
  picksRead,
  previewGroups,
  questionKey,
  readyText,
  seedLabels,
  sortingPct,
  splitAttribute,
  useLensReady,
} from "../lensModel";

const theme = createTheme({ palette: palette("light"), typography });
const CONFIG = { unit_label: { one: "session", many: "sessions" } };

function setup() {
  const onCreated = vi.fn();
  const onClose = vi.fn();
  render(
    <ThemeProvider theme={theme}>
      <NewGroupingDrawer
        projectId="p1"
        config={CONFIG}
        onCreated={onCreated}
        onClose={onClose}
      />
    </ThemeProvider>,
  );
  return { onCreated, onClose };
}

beforeEach(() => {
  vi.clearAllMocks();
  h.preview = { data: undefined };
  h.pricing = { data: undefined };
  h.suggest = null;
  h.start.mockResolvedValue({ preview_id: "pv1" });
  h.rows.mockResolvedValue({ rows: [] });
  h.create.mockResolvedValue({ lens_id: "area", status: "sorting" });
});

describe("New grouping", () => {
  // The design opens on its first pick; the preview reads a sample, so it
  // runs only once asked for.
  it("opens on the first pick and previews it only when asked", async () => {
    setup();
    expect(
      screen.getByRole("button", { name: /Product area/ }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(h.start).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(h.start).toHaveBeenCalledTimes(1));
    expect(h.start.mock.calls[0][0]).toMatchObject({
      name: "Product area",
      question: "Which product area is it about?",
    });
  });

  // "You see a preview before anything is created": Create waits for a
  // finished preview of what it would create, on any deployment.
  it("keeps Create off until a preview of the grouping has finished", async () => {
    h.pricing = { data: { billed: false } };
    setup();
    const create = screen.getByRole("button", { name: "Create grouping" });
    expect(screen.getByText("Not billed on this deployment")).toBeVisible();
    expect(create).toBeDisabled();
    // Why it waits is a tooltip on the button's wrapper (a disabled button
    // gets no hover), not a bare title on the button.
    expect(create).not.toHaveAttribute("title");
    fireEvent.mouseOver(create.parentElement);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Preview the grouping first: it is created once you have seen its groups",
    );
    // A preview still running keeps it off.
    h.preview = { data: { status: "running", topics: [] } };
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(h.start).toHaveBeenCalledTimes(1));
    expect(
      screen.getByRole("button", { name: "Create grouping" }),
    ).toBeDisabled();
  });

  it("previews a pick on a sample and creates it in Group by", async () => {
    h.preview = {
      data: {
        status: "done",
        sampled: 500,
        topics: [
          { lens: "preview", name: "Other", sessions: 40 },
          { lens: "preview", name: "Billing", sessions: 260 },
          { lens: "preview", name: "Shipping", sessions: 200 },
        ],
        estimate: { credits_30_days: 41.2 },
      },
    };
    h.pricing = { data: { billed: true, per_1k: { topics: { fast: 2 } } } };
    const { onCreated, onClose } = setup();
    fireEvent.click(screen.getByRole("button", { name: /Product area/ }));
    await waitFor(() => expect(h.start).toHaveBeenCalledTimes(1));
    expect(h.start).toHaveBeenCalledWith({
      project_id: "p1",
      name: "Product area",
      question: "Which product area is it about?",
      mode: "auto",
      labels: [],
    });
    expect(await screen.findByText("Product area · 3 groups")).toBeVisible();
    expect(screen.getByText("500 sessions")).toBeVisible();
    // 41.2 of the server's credits of $0.01.
    expect(screen.getByText("~$0.42 to start")).toBeVisible();
    expect(screen.queryByText("Not billed on this deployment")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Create grouping" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(h.create).toHaveBeenCalledWith({
      project_id: "p1",
      name: "Product area",
      question: "Which product area is it about?",
      mode: "auto",
      labels: [],
    });
    expect(onCreated).toHaveBeenCalledWith("area");
    expect(h.snack.mock.calls[0][0]).toBe(
      "Grouping “Product area” added to Group by. Sorting this week first, then the rest of the last 30 days.",
    );
  });

  it("shows real examples and the group each one got, on demand", async () => {
    h.preview = {
      data: {
        status: "done",
        sampled: 500,
        topics: [{ lens: "preview", name: "Billing", sessions: 300 }],
      },
    };
    h.rows.mockResolvedValue({
      rows: [
        { session_id: "s1", excerpt: "Where is my invoice?", label: "Billing" },
      ],
    });
    setup();
    fireEvent.click(screen.getByRole("button", { name: /Product area/ }));
    fireEvent.click(
      await screen.findByRole("button", { name: "Show examples" }),
    );
    expect(await screen.findByText("“Where is my invoice?”")).toBeVisible();
    // Examples come from the finished preview's groups, with no model.
    expect(h.rows).toHaveBeenCalledWith({
      project_id: "p1",
      question: "Which product area is it about?",
      mode: "auto",
      labels: [],
      sample_size: 5,
      preview_id: "pv1",
      page: 0,
    });
    fireEvent.click(screen.getByRole("button", { name: "More examples" }));
    await waitFor(() => expect(h.rows).toHaveBeenCalledTimes(2));
    expect(h.rows.mock.calls[1][0]).toMatchObject({ page: 1 });
  });

  // QA: the attribute picks came seconds after the drawer opened, with
  // nothing in their place. Places hold them while they are read, over the
  // window Group by's read used, and give way to them.
  it("holds places for the attribute picks while they are read", () => {
    h.suggest = vi.fn(() => ({ isLoading: true, data: undefined }));
    const { unmount } = render(
      <ThemeProvider theme={theme}>
        <NewGroupingDrawer projectId="p1" config={CONFIG} onClose={vi.fn()} />
      </ThemeProvider>,
    );
    expect(screen.getAllByTestId("pick-pending")).toHaveLength(2);
    expect(
      screen.getByRole("button", { name: /Product area/ }).parentElement,
    ).toHaveAttribute("aria-busy", "true");
    const asked = h.suggest.mock.calls[0][0];
    expect(asked).toEqual(picksRead("p1", Date.parse(asked.end)));
    unmount();
    h.suggest = vi.fn(() => ({
      isLoading: false,
      data: {
        suggested: [
          { key: "plan", label: "Plan", type: "attribute", distinct: 3 },
        ],
      },
    }));
    setup();
    expect(screen.queryByTestId("pick-pending")).toBeNull();
    expect(screen.getByRole("button", { name: /Plan/ })).toBeVisible();
  });

  it("reads the picks over one window for 10 minutes", () => {
    const at = Date.parse("2026-12-20T10:03:00Z");
    expect(picksRead("p1", at)).toEqual({
      project_id: "p1",
      start: "2026-12-13T10:00:00.000Z",
      end: "2026-12-20T10:00:00.000Z",
    });
    expect(picksRead("p1", at + 6 * 60 * 1000)).toEqual(picksRead("p1", at));
    expect(picksRead("p1", at + 7 * 60 * 1000).end).toBe(
      "2026-12-20T10:10:00.000Z",
    );
  });

  // Examples that can't be read say why under the preview, which stays;
  // a later change of the groups still says the preview is stale.
  it("says why examples failed under the preview, keeping it", async () => {
    h.preview = {
      data: {
        status: "done",
        sampled: 500,
        topics: [
          { lens: "preview", name: "Billing", sessions: 300 },
          { lens: "preview", name: "Shipping", sessions: 200 },
        ],
      },
    };
    h.rows.mockRejectedValue({
      response: {
        data: {
          message:
            "Examples need a model, and this deployment can't reach one. Preview the grouping to see its groups.",
        },
      },
    });
    setup();
    fireEvent.click(screen.getByRole("button", { name: /Product area/ }));
    fireEvent.click(
      await screen.findByRole("button", { name: "Show examples" }),
    );
    expect(
      await screen.findByText(/Examples need a model, and this deployment/),
    ).toBeVisible();
    expect(screen.getByText("Product area · 2 groups")).toBeVisible();
    expect(screen.queryByText(/Try again shortly/)).toBeNull();
    fireEvent.click(screen.getByRole("radio", { name: "Use my list" }));
    expect(
      screen.getByText(
        "Your groups changed. Preview again to see them on a sample of 500 sessions.",
      ),
    ).toBeVisible();
  });

  // The design's split plan: an attribute pick makes one group per value,
  // read from what units store, so its preview and Create carry the key.
  it("splits an attribute pick by its values in the preview and Create", async () => {
    h.pricing = {
      data: {
        suggested: [
          {
            key: "repo.language",
            label: "Repo language",
            type: "attribute",
            distinct: 4,
          },
        ],
      },
    };
    h.preview = {
      data: {
        status: "done",
        sampled: 500,
        topics: [
          { lens: "preview", name: "python", sessions: 220 },
          { lens: "preview", name: "go", sessions: 140 },
          { lens: "preview", name: "rust", sessions: 90 },
          { lens: "preview", name: "java", sessions: 50 },
          { lens: "preview", name: "Other", sessions: 30 },
        ],
      },
    };
    const { onClose } = setup();
    fireEvent.click(screen.getByRole("button", { name: /Repo language/ }));
    await waitFor(() => expect(h.start).toHaveBeenCalledTimes(1));
    expect(h.start).toHaveBeenCalledWith({
      project_id: "p1",
      name: "Repo language",
      question: "Which Repo language is it?",
      mode: "auto",
      labels: [],
      attribute: "repo.language",
    });
    // It counts the values, as its pick does ("· 4 values"); the units
    // holding none still show, as Other.
    expect(await screen.findByText("Repo language · 4 groups")).toBeVisible();
    expect(screen.getByText("Other")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Create grouping" }));
    await waitFor(() => expect(onClose).toHaveBeenCalled());
    expect(h.create).toHaveBeenCalledWith({
      project_id: "p1",
      name: "Repo language",
      question: "Which Repo language is it?",
      mode: "auto",
      labels: [],
      attribute: "repo.language",
    });
  });

  // "Use my list" groups by your list, as the design's plan does, so the
  // attribute is not sent.
  it("drops the attribute when you use your own list", async () => {
    h.pricing = {
      data: {
        suggested: [
          { key: "plan", label: "Plan", type: "attribute", distinct: 3 },
        ],
      },
    };
    setup();
    fireEvent.click(screen.getByRole("button", { name: /Plan/ }));
    await waitFor(() => expect(h.start).toHaveBeenCalledTimes(1));
    fireEvent.click(screen.getByRole("radio", { name: "Use my list" }));
    const box = screen.getByRole("textbox", { name: "Add a group" });
    fireEvent.change(box, { target: { value: "Free" } });
    fireEvent.keyDown(box, { key: "Enter" });
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(h.start).toHaveBeenCalledTimes(2));
    expect(h.start.mock.calls[1][0]).not.toHaveProperty("attribute");
    expect(h.start.mock.calls[1][0]).toMatchObject({
      mode: "list",
      labels: ["Free"],
    });
  });

  it("uses your own list of groups, typed as chips", async () => {
    setup();
    fireEvent.click(screen.getByRole("button", { name: "Write your own" }));
    fireEvent.change(
      screen.getByRole("textbox", { name: "Your own grouping" }),
      { target: { value: "Which plan is the user on?" } },
    );
    fireEvent.click(screen.getByRole("radio", { name: "Use my list" }));
    expect(screen.getByText("Add a group to preview")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Create grouping" }),
    ).toBeDisabled();
    const box = screen.getByRole("textbox", { name: "Add a group" });
    fireEvent.change(box, { target: { value: "Free" } });
    fireEvent.keyDown(box, { key: "Enter" });
    fireEvent.change(box, { target: { value: "Pro" } });
    fireEvent.keyDown(box, { key: "Enter" });
    expect(screen.getByText("Free")).toBeVisible();
    expect(screen.getByText("Pro")).toBeVisible();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(h.start).toHaveBeenCalled());
    expect(h.start.mock.calls[0][0]).toMatchObject({
      name: "Which plan is the user on",
      mode: "list",
      labels: ["Free", "Pro"],
    });
  });

  // The design seeds "Use my list" from the groups found (Other aside), and
  // a changed list no longer matches the preview, which says so.
  it("starts your list from the groups a preview found, and marks it stale", async () => {
    h.preview = {
      data: {
        status: "done",
        sampled: 500,
        topics: [
          { lens: "preview", name: "Other", sessions: 40 },
          { lens: "preview", name: "Billing", sessions: 260 },
          { lens: "preview", name: "Shipping", sessions: 200 },
        ],
      },
    };
    setup();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    expect(await screen.findByText("Product area · 3 groups")).toBeVisible();
    fireEvent.click(screen.getByRole("radio", { name: "Use my list" }));
    expect(screen.getByText("Billing")).toBeVisible();
    expect(screen.getByText("Shipping")).toBeVisible();
    expect(
      screen.getByText(
        "Your groups changed. Preview again to see them on a sample of 500 sessions.",
      ),
    ).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Create grouping" }),
    ).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(h.start).toHaveBeenCalledTimes(2));
    expect(h.start.mock.calls[1][0]).toMatchObject({
      mode: "list",
      labels: ["Billing", "Shipping"],
    });
  });

  // The live stack's mock model found one group: "1 groups" read wrong.
  it("counts one group in the singular", async () => {
    h.preview = {
      data: {
        status: "done",
        sampled: 500,
        topics: [{ lens: "preview", name: "orders", sessions: 500 }],
      },
    };
    setup();
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    expect(await screen.findByText("Product area · 1 group")).toBeVisible();
  });

  it("says where a pick comes from on hover, keeping its name", async () => {
    h.pricing = {
      data: {
        suggested: [
          { key: "ide", label: "IDE", type: "attribute", distinct: 4 },
        ],
      },
    };
    setup();
    const ide = screen.getByRole("button", { name: /IDE/ });
    fireEvent.mouseOver(ide);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "From your attribute “IDE” · 4 values",
    );
    expect(ide).toHaveAccessibleName(/IDE/);
  });

  // No model can read sessions on this install: trying again can't help,
  // and the grouping would sort with the same models.
  it("says a preview needs a model, with no retry, and keeps Create off", async () => {
    h.preview = {
      data: {
        status: "failed",
        error_code: "no_model",
        error:
          "The preview needs a model, and this deployment can't reach one.",
        topics: [],
      },
    };
    setup();
    fireEvent.click(screen.getByRole("button", { name: /Product area/ }));
    expect(
      await screen.findByText(
        "The preview needs a model, and this deployment can't reach one.",
      ),
    ).toBeVisible();
    expect(screen.queryByText(/Try again/)).toBeNull();
    const create = screen.getByRole("button", { name: "Create grouping" });
    expect(create).toBeDisabled();
    fireEvent.mouseOver(create.parentElement);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "This grouping sorts with a model, and none can be reached",
    );
  });

  // No unit read holds the attribute: the grouping would have no group
  // but Other, and Create would be refused, so the preview says why, with
  // no retry, and Create stays off.
  it("says an attribute has no values, with no retry, and keeps Create off", async () => {
    h.pricing = {
      data: {
        suggested: [
          { key: "plan", label: "Plan", type: "attribute", distinct: 3 },
        ],
      },
    };
    h.preview = {
      data: {
        status: "failed",
        error_code: "no_values",
        error: "No values of this attribute were read in the last 30 days.",
        topics: [],
      },
    };
    setup();
    fireEvent.click(screen.getByRole("button", { name: /Plan/ }));
    expect(
      await screen.findByText(
        "No values of this attribute were read in the last 30 days.",
      ),
    ).toBeVisible();
    expect(screen.queryByText(/Try again/)).toBeNull();
    const create = screen.getByRole("button", { name: "Create grouping" });
    expect(create).toBeDisabled();
    fireEvent.mouseOver(create.parentElement);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "No values of this attribute to make groups from",
    );
  });
});

describe("lensModel", () => {
  it("shows a sorting grouping's progress in Group by, then Add grouping", () => {
    const lenses = [
      { id: "want", label: "What users want", count: 12 },
      { id: "area", label: "Product area", sorting: { done: 41, total: 100 } },
    ];
    const options = groupByOptions(lenses, true);
    expect(options.map((o) => o.count ?? null)).toEqual([12, "41%", null]);
    expect(options.at(-1)).toMatchObject({
      id: ADD_GROUPING,
      label: "Add grouping",
    });
    expect(groupByOptions(lenses, false)).toHaveLength(2);
    // The server's pct is a share (config's lens sorting: 0.41 for 41%).
    expect(sortingPct({ sorting: { done: 3, total: null, pct: 0.074 } })).toBe(
      7,
    );
    expect(sortingPct({ sorting: { done: 41, total: 100, pct: 0.41 } })).toBe(
      41,
    );
    expect(sortingPct({ sorting: null })).toBeNull();
    // Rounded down, as every readout of it is, and never 100% while it
    // still sorts.
    expect(sortingPct({ sorting: { done: 26, total: 1000, pct: 0.026 } })).toBe(
      2,
    );
    expect(sortingPct({ sorting: { done: 1000, total: 1000, pct: 1 } })).toBe(
      99,
    );
    expect(sortingPct({ sorting: { done: 0, total: null, pct: 0.29 } })).toBe(
      29,
    );
  });

  it("says no credits are billed on a deployment that bills none", () => {
    h.pricing = { data: { billed: false } };
    setup();
    expect(screen.getByText("Not billed on this deployment")).toBeVisible();
    expect(screen.queryByText(/to start$/)).toBeNull();
  });

  it("says when a grouping could not sort, in Group by and on the page", () => {
    const options = lensOptions(
      [
        { id: "want", name: "What users want", count: 9 },
        { id: "language", name: "Language", count: 0 },
      ],
      { lenses: [{ id: "want" }, { id: "language", failed: true }] },
    );
    expect(options.map((o) => o.count)).toEqual(["9 topics", "Couldn't sort"]);
    render(
      <ThemeProvider theme={theme}>
        <LensSorting
          lens={{ name: "Language", sorting: null, failed: true }}
          onSettings={() => {}}
        />
      </ThemeProvider>,
    );
    expect(screen.getByText(failedText("Language"))).toBeVisible();
    expect(screen.getByRole("button", { name: "Settings" })).toBeVisible();
  });
  // The design's picks found in what users asked carry their group count
  // when the project's own data gives one: the languages its units were
  // read in, or what a preview of the same question found.
  it("counts a pick's groups when the project's own data finds them", () => {
    const picks = groupingPicks({
      groupings: [
        { key: "language", question: "", groups: 4, source: "readings" },
        {
          key: "",
          question: "which product area is it about",
          groups: 7,
          source: "preview",
        },
        {
          key: "",
          question: "how urgent is what the user needs",
          groups: 0,
          source: "preview",
        },
      ],
    });
    expect(picks.map((pick) => pick.meta ?? null)).toEqual([
      "7 groups",
      "4 groups",
      null,
    ]);
    expect(picks[0].tip).toBe("Found in what users asked · 7 groups");
    expect(groupingPicks(undefined)).toEqual(GROUPING_PICKS);
    expect(questionKey("  Which product  area is it about? ")).toBe(
      "which product area is it about",
    );
  });

  it("shows a pick's group count in the drawer", () => {
    h.pricing = {
      data: {
        groupings: [
          { key: "language", question: "", groups: 4, source: "readings" },
        ],
      },
    };
    setup();
    const language = screen.getByRole("button", { name: /Language/ });
    expect(language).toHaveTextContent("· 4 groups");
    expect(language).toHaveAttribute(
      "title",
      "Found in what users asked · 4 groups",
    );
  });

  // A preview of Product area found one group, so the data leaves that
  // pick out: the drawer opens on the first pick still on screen, never on
  // a hidden one with its question filled in.
  it("opens on the first pick on screen when the data leaves one out", async () => {
    h.pricing = {
      data: {
        groupings: [
          {
            key: "",
            question: "which product area is it about",
            groups: 1,
            source: "preview",
          },
        ],
      },
    };
    setup();
    expect(screen.queryByRole("button", { name: /Product area/ })).toBeNull();
    expect(screen.getByRole("button", { name: /Language/ })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    fireEvent.click(screen.getByRole("button", { name: "Preview" }));
    await waitFor(() => expect(h.start).toHaveBeenCalledTimes(1));
    expect(h.start.mock.calls[0][0]).toMatchObject({
      name: "Language",
      question: "Which language does the user write in?",
    });
  });

  // The pick you chose stays on screen and selected when its own preview
  // then finds a single group.
  it("keeps the pick you chose when the data then leaves it out", async () => {
    h.pricing = { data: { groupings: [] } };
    // A new element each time, so the rerender reads the new data.
    const drawer = () => (
      <ThemeProvider theme={theme}>
        <NewGroupingDrawer
          projectId="p1"
          config={CONFIG}
          onCreated={() => {}}
          onClose={() => {}}
        />
      </ThemeProvider>
    );
    const { rerender } = render(drawer());
    fireEvent.click(screen.getByRole("button", { name: /Product area/ }));
    await waitFor(() => expect(h.start).toHaveBeenCalledTimes(1));
    h.pricing = {
      data: {
        groupings: [
          {
            key: "",
            question: "which product area is it about",
            groups: 1,
            source: "preview",
          },
        ],
      },
    };
    rerender(drawer());
    const area = screen.getByRole("button", { name: /Product area/ });
    expect(area).toHaveAttribute("aria-pressed", "true");
    expect(area).toHaveTextContent("· 1 group");
    const kept = groupingPicks(
      { groupings: [{ key: "language", groups: 1 }] },
      "language",
    );
    expect(kept.map((pick) => pick.id)).toEqual([
      "area",
      "language",
      "urgency",
    ]);
  });

  it("offers the project's own attributes as picks, with their values", () => {
    const picks = attributePicks({
      suggested: [
        { key: "plan", label: "plan", type: "attribute", distinct: 4 },
        { key: "model", label: "Model", type: "system" },
        { key: "ide", label: "IDE", type: "attribute" },
      ],
    });
    expect(picks).toEqual([
      {
        id: "attr:plan",
        name: "plan",
        attribute: "plan",
        question: "Which plan is it?",
        icon: "solar:tag-linear",
        meta: "4 values",
        tip: "From your attribute “plan” · 4 values",
      },
      {
        id: "attr:ide",
        name: "IDE",
        attribute: "ide",
        question: "Which IDE is it?",
        icon: "solar:tag-linear",
        meta: null,
        tip: "From your attribute “IDE”",
      },
    ]);
  });
  it("leaves out picks the data shows make a single group", () => {
    const picks = groupingPicks({
      groupings: [
        { key: "language", question: "", groups: 1, source: "readings" },
      ],
    });
    expect(picks.map((pick) => pick.id)).toEqual(["area", "urgency"]);
    expect(
      attributePicks({
        suggested: [
          { key: "tier", label: "tier", type: "attribute", distinct: 1 },
          { key: "ide", label: "IDE", type: "attribute", distinct: 4 },
        ],
      }).map((pick) => pick.id),
    ).toEqual(["attr:ide"]);
    expect(
      seedLabels([
        { name: "Billing" },
        { name: "Other" },
        { name: " " },
        { name: "Shipping" },
      ]),
    ).toEqual(["Billing", "Shipping"]);
  });
  it("splits by a pick's attribute only while Topics finds the groups", () => {
    const pick = { id: "attr:plan", attribute: "plan" };
    expect(splitAttribute(pick, "auto")).toBe("plan");
    expect(splitAttribute(pick, "list")).toBeNull();
    expect(splitAttribute({ id: "area" }, "auto")).toBeNull();
    expect(splitAttribute(null, "auto")).toBeNull();
    const base = { projectId: "p1", question: "Which plan is it?" };
    expect(
      groupingBody({ ...base, mode: "auto", chips: ["x"], attribute: "plan" }),
    ).toEqual({
      project_id: "p1",
      question: "Which plan is it?",
      mode: "auto",
      labels: [],
      attribute: "plan",
    });
    expect(
      groupingBody({ ...base, mode: "list", chips: ["Free"], attribute: null }),
    ).toEqual({
      project_id: "p1",
      question: "Which plan is it?",
      mode: "list",
      labels: ["Free"],
    });
  });
  it("never lists a suggestion named like a fixed pick twice", () => {
    const picks = attributePicks({
      suggested: [{ key: "language", label: "Language", type: "attribute" }],
    });
    expect(picks).toEqual([]);
  });
  it("orders preview groups biggest first, with Other last", () => {
    const groups = previewGroups({
      topics: [
        { lens: "preview", name: "Other", sessions: 90 },
        { lens: "preview", name: "A", sessions: 10 },
        { lens: "preview", name: "B", sessions: 50 },
      ],
    });
    expect(groups.map((g) => g.name)).toEqual(["B", "A", "Other"]);
  });
  it("names a grouping from its question, and says when it is ready", () => {
    expect(groupingName("Which plan is the user on?")).toBe(
      "Which plan is the user on",
    );
    expect(readyText("Plan", 4)).toBe(
      "“Plan” is ready: 4 topics. Pick it in Group by.",
    );
    expect(readyText("Plan")).toBe("“Plan” is ready. Pick it in Group by.");
  });
  it("says once when a new grouping is ready, with Show it", () => {
    const onShow = vi.fn();
    const sorting = {
      lenses: [{ id: "lang", name: "Language", sorting: { pct: 0.4 } }],
    };
    const { rerender } = renderHook(
      ({ config }) => useLensReady(config, onShow),
      { initialProps: { config: sorting } },
    );
    expect(h.snack).not.toHaveBeenCalled();
    const ready = {
      lenses: [{ id: "lang", name: "Language" }],
      topics_per_lens: { lang: 3 },
    };
    rerender({ config: ready });
    rerender({ config: ready });
    expect(h.snack).toHaveBeenCalledTimes(1);
    const [text, options] = h.snack.mock.calls[0];
    expect(text).toBe("“Language” is ready: 3 topics. Pick it in Group by.");
    expect(options.variant).toBe("success");
    render(options.action("snack-1"));
    fireEvent.click(screen.getByRole("button", { name: "Show it" }));
    expect(onShow).toHaveBeenCalledWith("lang");
  });
  it("says when a new grouping's first sort failed", () => {
    const { rerender } = renderHook(({ config }) => useLensReady(config), {
      initialProps: {
        config: { lenses: [{ id: "lang", name: "Language", sorting: {} }] },
      },
    });
    rerender({
      config: { lenses: [{ id: "lang", name: "Language", failed: true }] },
    });
    expect(h.snack).toHaveBeenCalledWith(failedText("Language"), {
      variant: "error",
    });
  });
});

// The building state ends in one message: ready with Show it, or failed.
describe("useLensReady", () => {
  const lens = (more) => ({ id: "plan", name: "Plan", ...more });
  const SORTING = { lenses: [lens({ sorting: { done: 10, total: 40 } })] };
  const renderReady = (config, onShow) =>
    renderHook((props) => useLensReady(props.config, onShow), {
      initialProps: { config },
    });

  beforeEach(() => {
    h.snack.mockClear();
  });

  it("says a grouping is ready once its first sort ends, with Show it", () => {
    const onShow = vi.fn();
    const { rerender } = renderReady(SORTING, onShow);
    expect(h.snack).not.toHaveBeenCalled();
    rerender({ config: { lenses: [lens()], topics_per_lens: { plan: 4 } } });
    expect(h.snack).toHaveBeenCalledTimes(1);
    const [message, options] = h.snack.mock.calls[0];
    expect(message).toBe(readyText("Plan", 4));
    expect(options.variant).toBe("success");
    const toast = render(options.action("k1"));
    fireEvent.click(toast.getByRole("button", { name: "Show it" }));
    expect(onShow).toHaveBeenCalledWith("plan");
  });

  it("says a grouping's sort failed, and nothing for one turned off", () => {
    const { rerender } = renderReady(SORTING);
    rerender({ config: { lenses: [lens({ failed: true })] } });
    expect(h.snack).toHaveBeenCalledWith(failedText("Plan"), {
      variant: "error",
    });
    h.snack.mockClear();
    rerender({ config: SORTING });
    rerender({ config: { lenses: [lens({ enabled: false })] } });
    expect(h.snack).not.toHaveBeenCalled();
  });

  it("says nothing while a grouping that was sorting still sorts", () => {
    const { rerender } = renderReady(SORTING);
    rerender({ config: { ...SORTING } });
    expect(h.snack).not.toHaveBeenCalled();
  });
});
