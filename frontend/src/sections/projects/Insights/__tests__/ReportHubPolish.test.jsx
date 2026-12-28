import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

const mocks = vi.hoisted(() => ({
  patch: vi.fn(),
  snack: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => mocks.snack(...args),
  closeSnackbar: () => {},
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: vi.fn(),
    post: vi.fn(),
    patch: (...args) => mocks.patch(...args),
    delete: vi.fn(),
  },
  readQuery: vi.fn(() => new Promise(() => {})),
  endpoints: {
    project: {
      insightsConfigs: () => "/tracer/insights/configs/",
      insightsConfig: (id) => `/tracer/insights/configs/${id}/`,
      insightsRuns: () => "/tracer/insights/runs/",
      insightsRun: (id) => `/tracer/insights/runs/${id}/`,
      insightsRunUnits: (id) => `/tracer/insights/runs/${id}/units/`,
      insightsEstimate: () => "/tracer/insights/estimate/",
    },
  },
}));

// The drawer's filter bar and attribute editor are not under test here.
vi.mock("src/sections/projects/ScopeFilterBar", () => ({
  default: () => null,
}));
vi.mock("../NewReportTune", () => ({ AttributesEditor: () => null }));

import { InsightsHubContext } from "src/sections/insights-hub/hubContext";
import ReportRail from "../ReportRail";
import EditDrawer from "../EditDrawer";
import { ReportHeader } from "../ReportPage";
import { unitTitle } from "../insightsLenses";

const HUB = { inHub: true, projectId: "p1", setProject: () => {} };

function renderIn(ui, { hub = false } = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const theme = createTheme({ palette: palette("light"), typography });
  const tree = (
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter>{ui}</MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>
  );
  return render(
    hub ? (
      <InsightsHubContext.Provider value={HUB}>
        {tree}
      </InsightsHubContext.Provider>
    ) : (
      tree
    ),
  );
}

// Five categories: 40, 30, 15, 10 and 5 of 100.
const CATEGORIES = [
  ["c1", "Refunds", 40],
  ["c2", "Order status", 30],
  ["c3", "Sizing", 15],
  ["c4", "Returns", 10],
  ["c5", "Discounts", 5],
];

const config = {
  id: "cfg-1",
  name: "What people ask",
  unit: "sessions",
  lens: "usage",
  question: "What are people asking for?",
  has_taxonomy: true,
  attributes: [],
  sample_size: 300,
  scope: { preset: "fixed", label: "Handed over" },
  taxonomy: {
    tops: CATEGORIES.map(([id, name]) => ({ id, name, level: 1 })),
  },
  latest_run: {
    id: "run-1",
    status: "completed",
    stage: "done",
    created_at: "2026-11-20T10:00:00Z",
    finished_at: "2026-11-20T10:05:00Z",
    sample_size: 100,
    analysed_count: 100,
    distribution: CATEGORIES.map(([id, name, count]) => ({
      category_id: id,
      name,
      count,
      share: count / 100,
      status: "active",
    })),
    scope: { label: "All" },
  },
};

const ok = (result) => Promise.resolve({ data: { status: true, result } });

beforeEach(() => {
  mocks.patch.mockImplementation((url, body) => ok({ ...config, ...body }));
});

afterEach(() => {
  vi.clearAllMocks();
});

describe("Reports rail card legend", () => {
  const renderRail = (options) =>
    renderIn(
      <ReportRail
        configsQuery={{ data: [config], isLoading: false, isError: false }}
        selectedId={config.id}
        onToggle={() => {}}
        onNew={() => {}}
        onOpen={() => {}}
        onRerun={() => {}}
        onDeleted={() => {}}
      />,
      options,
    );

  it("keeps the top 3 in the hub and counts the rest in +N more", async () => {
    renderRail({ hub: true });
    expect(screen.getByText("Refunds")).toBeInTheDocument();
    expect(screen.getByText("Order status")).toBeInTheDocument();
    expect(screen.getByText("Sizing")).toBeInTheDocument();
    expect(screen.queryByText("Returns")).toBeNull();
    expect(screen.queryByText("Discounts")).toBeNull();
    const more = screen.getByText("+2 more");
    fireEvent.mouseOver(more);
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent("Returns 10% · Discounts 5%");
  });

  it("shows no overflow when the run has 3 categories or fewer", () => {
    const three = {
      ...config,
      latest_run: {
        ...config.latest_run,
        distribution: config.latest_run.distribution.slice(0, 3),
      },
    };
    renderIn(
      <ReportRail
        configsQuery={{ data: [three], isLoading: false, isError: false }}
        onToggle={() => {}}
        onNew={() => {}}
        onOpen={() => {}}
        onRerun={() => {}}
        onDeleted={() => {}}
      />,
      { hub: true },
    );
    expect(screen.getByText("Sizing")).toBeInTheDocument();
    expect(screen.queryByText(/^\+\d+ more$/)).toBeNull();
  });

  it("fills New report in the hub as the primary button", () => {
    renderRail({ hub: true });
    expect(screen.getByRole("button", { name: "New report" })).toHaveClass(
      "MuiButton-containedPrimary",
    );
  });

  it("counts every hidden category, including those the bar folds into Other", async () => {
    // Eight categories: the bar keeps 5 and folds the smallest 3 into Other.
    const eight = [
      ...CATEGORIES,
      ["c6", "Shipping", 4],
      ["c7", "Gift cards", 3],
      ["c8", "Warranty", 2],
    ];
    const wide = {
      ...config,
      taxonomy: { tops: eight.map(([id, name]) => ({ id, name, level: 1 })) },
      latest_run: {
        ...config.latest_run,
        distribution: eight.map(([id, name, count]) => ({
          category_id: id,
          name,
          count,
          share: count / 109,
          status: "active",
        })),
      },
    };
    renderIn(
      <ReportRail
        configsQuery={{ data: [wide], isLoading: false, isError: false }}
        onToggle={() => {}}
        onNew={() => {}}
        onOpen={() => {}}
        onRerun={() => {}}
        onDeleted={() => {}}
      />,
      { hub: true },
    );
    expect(screen.getByText("Sizing")).toBeInTheDocument();
    expect(screen.queryByText("Other")).toBeNull();
    fireEvent.mouseOver(screen.getByText("+5 more"));
    const tip = await screen.findByRole("tooltip");
    ["Returns", "Discounts", "Shipping", "Gift cards", "Warranty"].forEach(
      (name) => expect(tip).toHaveTextContent(name),
    );
    expect(tip).not.toHaveTextContent("Other");
  });

  const withUnmatched = (rows) => ({
    ...config,
    latest_run: {
      ...config.latest_run,
      distribution: [
        ...rows,
        {
          category_id: "u1",
          name: "Other",
          count: 25,
          share: 0.2,
          status: "unmatched",
        },
      ],
    },
  });

  const renderOne = (one, { onOpen = () => {} } = {}) =>
    renderIn(
      <ReportRail
        configsQuery={{ data: [one], isLoading: false, isError: false }}
        onToggle={() => {}}
        onNew={() => {}}
        onOpen={onOpen}
        onRerun={() => {}}
        onDeleted={() => {}}
      />,
      { hub: true },
    );

  it("counts unmatched rows in +N more and lists them last as Other", async () => {
    // Five named categories plus 25 unmatched, of 125.
    renderOne(withUnmatched(config.latest_run.distribution));
    expect(screen.queryByText("Other")).toBeNull();
    const more = screen.getByRole("button", { name: /^3 more: / });
    expect(more).toHaveTextContent("+3 more");
    fireEvent.mouseOver(more);
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent("Returns 8% · Discounts 4% · Other 20%");
  });

  it("counts Other in +N more past 3 named categories", async () => {
    // Three named categories plus 25 unmatched, of 110.
    renderOne(withUnmatched(config.latest_run.distribution.slice(0, 3)));
    expect(screen.getByText("Sizing")).toBeInTheDocument();
    expect(screen.queryByText("Other")).toBeNull();
    const more = screen.getByRole("button", { name: /^1 more: / });
    expect(more).toHaveTextContent("+1 more");
    fireEvent.mouseOver(more);
    expect(await screen.findByRole("tooltip")).toHaveTextContent("Other 23%");
  });

  it("shows Other in the legend when fewer than 3 named categories remain", () => {
    renderOne(withUnmatched(config.latest_run.distribution.slice(0, 2)));
    expect(screen.getByText("Order status")).toBeInTheDocument();
    expect(screen.getByText("Other")).toBeInTheDocument();
    expect(screen.queryByText(/^\+\d+ more$/)).toBeNull();
  });

  it("ranks the legend by the run's counts, not the bar's colour slots", async () => {
    // Nine saved categories: the ninth has no colour slot of its own, so the
    // bar folds it into Other, yet it is the run's largest (64 of 100).
    const nine = [
      ["c1", "Refunds", 8],
      ["c2", "Order status", 7],
      ["c3", "Sizing", 6],
      ["c4", "Returns", 5],
      ["c5", "Discounts", 4],
      ["c6", "Shipping", 3],
      ["c7", "Gift cards", 2],
      ["c8", "Warranty", 1],
      ["c9", "Billing", 64],
    ];
    renderOne({
      ...config,
      taxonomy: { tops: nine.map(([id, name]) => ({ id, name, level: 1 })) },
      latest_run: {
        ...config.latest_run,
        distribution: nine.map(([id, name, count]) => ({
          category_id: id,
          name,
          count,
          share: count / 100,
          status: "active",
        })),
      },
    });
    expect(screen.getByText("Billing")).toBeInTheDocument();
    expect(screen.getByText("Refunds")).toBeInTheDocument();
    expect(screen.getByText("Order status")).toBeInTheDocument();
    expect(screen.queryByText("Sizing")).toBeNull();
    const more = screen.getByRole("button", { name: /^6 more: / });
    expect(more).toHaveTextContent("+6 more");
    fireEvent.mouseOver(more);
    const tip = await screen.findByRole("tooltip");
    expect(tip).toHaveTextContent("Sizing 6%");
    expect(tip).not.toHaveTextContent("Billing");
  });

  it("names the hidden categories on keyboard focus and never opens the report from +N more", async () => {
    const onOpen = vi.fn();
    const user = userEvent.setup();
    renderOne(config, { onOpen });
    act(() =>
      screen
        .getByRole("button", { name: `Actions for ${config.name}` })
        .focus(),
    );
    await user.tab();
    const more = screen.getByRole("button", { name: /^2 more: / });
    expect(more).toHaveFocus();
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "Returns 10% · Discounts 5%",
    );
    await user.keyboard("{Enter}");
    await user.click(more);
    expect(onOpen).not.toHaveBeenCalled();
    await user.click(
      screen.getByRole("link", { name: `Open report ${config.name}` }),
    );
    expect(onOpen).toHaveBeenCalledWith(config.id);
  });

  it("keeps the full legend on the Observe page", () => {
    renderRail();
    CATEGORIES.forEach(([, name]) =>
      expect(screen.getByText(name)).toBeInTheDocument(),
    );
    expect(screen.queryByText(/^\+\d+ more$/)).toBeNull();
  });
});

describe("Report header", () => {
  const renderHeader = (options) =>
    renderIn(
      <ReportHeader
        config={config}
        run={config.latest_run}
        onRunNow={() => {}}
        onEdit={() => {}}
        onRediscover={() => {}}
        onDelete={() => {}}
        onDetails={() => {}}
      />,
      options,
    );

  // The design's header has one unit chip; its lens and scope are the
  // chip's tooltip, not text beside it.
  it("shows the unit as one chip in the hub, its lens in the chip's tooltip", async () => {
    renderHeader({ hub: true });
    const unit = unitTitle(config.unit);
    const chip = screen.getByText(unit).closest(".MuiChip-root");
    expect(chip).not.toBeNull();
    const meta = screen.getByTestId("report-meta");
    expect(meta).not.toHaveTextContent(unit);
    expect(meta).not.toHaveTextContent("Usage");
    fireEvent.mouseOver(chip);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      /^What this report reads · Usage/,
    );
  });

  // The design's chip tooltip is "<lens> · <scope>". A scope the server
  // saved with no label still names the days it read.
  it("gives the run's days in the chip's tooltip when its scope has no label", async () => {
    const year = new Date().getFullYear();
    const run = {
      ...config.latest_run,
      scope: {
        preset: "Custom",
        filters: [],
        window: [
          new Date(year, 11, 13).toISOString(),
          new Date(year, 11, 19, 23, 59, 59, 999).toISOString(),
        ],
      },
    };
    renderIn(
      <ReportHeader
        config={config}
        run={run}
        onRunNow={() => {}}
        onEdit={() => {}}
        onRediscover={() => {}}
        onDelete={() => {}}
        onDetails={() => {}}
      />,
      { hub: true },
    );
    const unit = unitTitle(config.unit);
    const chip = screen.getByText(unit).closest(".MuiChip-root");
    fireEvent.mouseOver(chip);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "What this report reads · Usage · Dec 13–19",
    );
  });

  it("keeps the unit in the meta line on the Observe page", () => {
    renderHeader();
    const unit = unitTitle(config.unit);
    expect(document.querySelector(".MuiChip-root")).toBeNull();
    expect(
      screen.getByTestId("report-meta").textContent.startsWith(`${unit} · `),
    ).toBe(true);
  });

  it("makes Run now an outlined secondary action beside Edit in the hub", () => {
    renderHeader({ hub: true });
    const runNow = screen.getByRole("button", { name: "Run now" });
    expect(runNow).toHaveClass("MuiButton-outlined");
    expect(runNow).not.toHaveClass("MuiButton-contained");
    expect(runNow).not.toHaveClass("MuiButton-containedPrimary");
    expect(screen.getByRole("button", { name: "Edit" })).toHaveClass(
      "MuiButton-outlined",
    );
  });

  it("puts Delete report after a divider in the report's menu", () => {
    renderHeader({ hub: true });
    fireEvent.click(
      screen.getByRole("button", { name: "More report actions" }),
    );
    const remove = screen.getByRole("menuitem", { name: "Delete report" });
    expect(remove.previousElementSibling).toHaveClass("MuiDivider-root");
  });

  it("keeps Run now the filled primary action on the Observe page", () => {
    renderHeader();
    expect(screen.getByRole("button", { name: "Run now" })).toHaveClass(
      "MuiButton-containedPrimary",
    );
  });

  const nameBox = () => screen.queryByRole("textbox", { name: "Report name" });

  const rename = (value) => {
    fireEvent.click(screen.getByRole("button", { name: "Rename report" }));
    const input = nameBox();
    fireEvent.change(input, { target: { value } });
    return input;
  };

  // As the prototype: the whole name is selected, so typing replaces it.
  it("selects the whole name when the rename opens", async () => {
    renderHeader({ hub: true });
    fireEvent.click(screen.getByRole("button", { name: "Rename report" }));
    const input = nameBox();
    await waitFor(() => expect(input).toHaveFocus());
    expect(input.selectionStart).toBe(0);
    expect(input.selectionEnd).toBe(config.name.length);
  });

  it("says Report renamed once the hub saves a new name", async () => {
    renderHeader({ hub: true });
    fireEvent.blur(rename("Top questions"));
    await waitFor(() =>
      expect(mocks.snack).toHaveBeenCalledWith("Report renamed", {
        variant: "success",
      }),
    );
    expect(mocks.patch).toHaveBeenCalledWith(
      `/tracer/insights/configs/${config.id}/`,
      { name: "Top questions" },
    );
    expect(mocks.snack).toHaveBeenCalledTimes(1);
  });

  it("says Report renamed when Enter saves the name", async () => {
    renderHeader({ hub: true });
    const input = rename("Top questions");
    input.focus();
    fireEvent.keyDown(input, { key: "Enter" });
    await waitFor(() =>
      expect(mocks.snack).toHaveBeenCalledWith("Report renamed", {
        variant: "success",
      }),
    );
    expect(mocks.patch).toHaveBeenCalledTimes(1);
  });

  it("saves the next rename after an edit is cancelled", async () => {
    renderHeader({ hub: true });
    fireEvent.keyDown(rename("Something else"), { key: "Escape" });
    await waitFor(() => expect(nameBox()).toBeNull());
    fireEvent.blur(rename("Top questions"));
    await waitFor(() => expect(mocks.patch).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(mocks.snack).toHaveBeenCalledTimes(1));
  });

  it("says nothing when the rename fails", async () => {
    mocks.patch.mockImplementation(() =>
      Promise.reject(Object.assign(new Error("Failed"), { statusCode: 500 })),
    );
    renderHeader({ hub: true });
    fireEvent.blur(rename("Top questions"));
    await waitFor(() => expect(mocks.patch).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(nameBox()).not.toBeDisabled());
    expect(mocks.snack).not.toHaveBeenCalled();
  });

  it("says nothing when the name is unchanged or the edit is cancelled", async () => {
    renderHeader({ hub: true });
    fireEvent.blur(rename(config.name));
    await waitFor(() => expect(nameBox()).toBeNull());
    const input = rename("Something else");
    fireEvent.keyDown(input, { key: "Escape" });
    await waitFor(() => expect(nameBox()).toBeNull());
    expect(mocks.patch).not.toHaveBeenCalled();
    expect(mocks.snack).not.toHaveBeenCalled();
  });

  it("renames without a toast on the Observe page", async () => {
    renderHeader();
    fireEvent.blur(rename("Top questions"));
    await waitFor(() => expect(mocks.patch).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(nameBox()).toBeNull());
    expect(mocks.snack).not.toHaveBeenCalled();
  });
});

describe("Edit report drawer", () => {
  const renderDrawer = (options, { hasRun = true } = {}) =>
    renderIn(
      <EditDrawer
        open
        projectId="p1"
        config={config}
        hasRun={hasRun}
        scopeLabel="Handed over"
        onClose={() => {}}
        onRunNow={() => {}}
      />,
      options,
    );

  // The design's "Save for next run" in the hub, "Save" on Observe.
  const footerOf = () =>
    screen.getByRole("button", { name: /^Save/ }).parentElement;

  it("says the run on screen stays as it is beside Save in the hub", () => {
    renderDrawer({ hub: true });
    expect(
      within(footerOf()).getByText("This run stays as it is."),
    ).toBeInTheDocument();
  });

  // The design's words: "Changes apply to the next run", Cancel and
  // "Save for next run" (were "from the next run", Close and Save).
  it("uses the design's subtitle and buttons in the hub", () => {
    renderDrawer({ hub: true });
    expect(
      screen.getByText("Changes apply to the next run"),
    ).toBeInTheDocument();
    expect(
      within(footerOf()).getByRole("button", { name: "Cancel" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Save for next run" }),
    ).toBeInTheDocument();
    expect(
      within(footerOf()).queryByRole("button", { name: "Close" }),
    ).toBeNull();
  });

  it("closes on save in the hub, with a toast that can run it now", async () => {
    const onClose = vi.fn();
    const onRunNow = vi.fn();
    renderIn(
      <EditDrawer
        open
        projectId="p1"
        config={config}
        hasRun
        scopeLabel="Handed over"
        onClose={onClose}
        onRunNow={onRunNow}
      />,
      { hub: true },
    );
    fireEvent.click(screen.getByRole("button", { name: "Save for next run" }));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));
    expect(mocks.snack).toHaveBeenCalledWith(
      "Saved. The next run uses these settings.",
      expect.objectContaining({ variant: "success" }),
    );
    // The toast's Run now starts the next run.
    const [, { action }] = mocks.snack.mock.calls[0];
    renderIn(action("toast-1"));
    fireEvent.click(screen.getByRole("button", { name: "Run now" }));
    expect(onRunNow).toHaveBeenCalledTimes(1);
  });

  it("names the scope and the sample it read, as the design does", () => {
    renderIn(
      <EditDrawer
        open
        projectId="p1"
        config={{
          ...config,
          scope: { preset: "7D", label: "Past 7D", filters: [] },
        }}
        hasRun
        scopeLabel="Dec 13–19"
        sampled={1000}
        onClose={() => {}}
        onRunNow={() => {}}
      />,
      { hub: true },
    );
    expect(screen.getByTestId("edit-scope")).toHaveTextContent(
      "Dec 13–19 · 1,000 sessions",
    );
    expect(screen.getByTestId("edit-scope")).not.toHaveTextContent("All");
  });

  it("has no note for a report that has not run yet", () => {
    renderDrawer({ hub: true }, { hasRun: false });
    expect(
      screen.getByRole("button", { name: "Save for next run" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("This run stays as it is.")).toBeNull();
  });

  it("shows what blocks Save instead of the note", () => {
    renderDrawer({ hub: true });
    fireEvent.change(screen.getByDisplayValue(config.name), {
      target: { value: " " },
    });
    expect(within(footerOf()).getByText("Add a name")).toBeInTheDocument();
    expect(screen.queryByText("This run stays as it is.")).toBeNull();
  });

  it("has no note on the Observe page", () => {
    renderDrawer();
    expect(screen.getByRole("button", { name: "Save" })).toBeInTheDocument();
    expect(screen.queryByText("This run stays as it is.")).toBeNull();
  });

  // As the design: the scope reads as it is, its editor a click away.
  it("shows a date-and-filters scope read-only until Change scope", () => {
    renderIn(
      <EditDrawer
        open
        projectId="p1"
        config={{
          ...config,
          scope: {
            preset: "7D",
            label: "Past 7D",
            filters: [],
          },
        }}
        hasRun
        scopeLabel="Past 7D"
        onClose={() => {}}
        onRunNow={() => {}}
      />,
      { hub: true },
    );
    expect(screen.getByTestId("edit-scope")).toHaveTextContent(/^Scope/);
    expect(screen.queryByText("Which data")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Change scope" }));
    expect(screen.getByText("Which data")).toBeInTheDocument();
    expect(screen.queryByTestId("edit-scope")).toBeNull();
  });

  // As the design warns under the question.
  it("says a new question finds new categories", () => {
    renderDrawer({ hub: true });
    expect(
      screen.getByText(
        "Changing the question finds new categories on the next run.",
      ),
    ).toBeInTheDocument();
  });

  it("shows and preserves a custom saved sample_size in the Sample size select", () => {
    renderIn(
      <EditDrawer
        open
        projectId="p1"
        config={{ ...config, sample_size: 200 }}
        hasRun
        scopeLabel="Past 7D"
        onClose={() => {}}
        onRunNow={() => {}}
      />,
      { hub: true },
    );

    const select = screen.getByLabelText("Sample size");
    expect(select).toHaveTextContent("200");

    fireEvent.mouseDown(select);
    const listbox = screen.getByRole("listbox");
    expect(
      within(listbox)
        .getAllByRole("option")
        .map((el) => el.textContent),
    ).toEqual(["50", "100", "200", "300", "500", "1,000"]);

    fireEvent.click(within(listbox).getByRole("option", { name: "300" }));
    expect(select).toHaveTextContent("300");

    fireEvent.mouseDown(select);
    expect(
      within(screen.getByRole("listbox")).getByRole("option", { name: "200" }),
    ).toBeInTheDocument();
  });
});
