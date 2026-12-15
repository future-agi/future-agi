import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import type { ReactElement } from "react";

import { scenarioFromApi } from "src/api/simulate-environments/scenarios";
import ScenarioDrawer from "../ScenarioDrawer";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal<typeof import("src/utils/axios")>();
  return {
    ...actual,
    default: {
      get: vi.fn(async () => ({ data: { tags: ["risk=refund", "billing"] } })),
      put: vi.fn(async () => ({ data: { tags: ["risk=refund"] } })),
      post: vi.fn(async () => ({ data: {} })),
    },
  };
});

function renderWithQuery(ui: ReactElement) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
}

const API_ROW = {
  id: "s1",
  scenario_key: "refund_after_delivery",
  number: 4,
  name: "refund_after_delivery",
  use_case: "Process refund after delivery",
  instruction: "Ask for a refund after delivery.",
  tests: "The agent checks the return window.",
  branch: "refund",
  suite: "Refund release gate",
  tags: ["risk=refund"],
  persona: { name: "Marcus Chen", gender: "male", age_group: "40-50" },
  sub_goals: ["verify_order", "check_window", "issue_refund"],
  draft_change: "changed",
  lifecycle: {
    state: "active",
    must_pass: true,
    sources: [],
    negative_controls: [],
    proof: {
      proved: true,
      controls: [
        { name: "skip_verify", why: "", ran: true, failed: true, assumed: [] },
        { name: "refund_twice", why: "", ran: true, failed: true, assumed: [] },
      ],
    },
  },
};

describe("ScenarioDrawer Wave 1 enhancements", () => {
  it("renders inline Must pass toggle in header and calls onToggleMustPass", () => {
    const onToggleMustPass = vi.fn();
    const mappedRow = scenarioFromApi(API_ROW);

    renderWithQuery(
      <ScenarioDrawer
        envId="env-1"
        row={mappedRow}
        onClose={vi.fn()}
        onEdit={vi.fn()}
        onToggleMustPass={onToggleMustPass}
      />,
    );

    const toggleButton = screen.getByRole("button", {
      name: `Remove must pass from ${mappedRow.name}`,
    });
    expect(toggleButton).toHaveAttribute("aria-pressed", "true");
    expect(screen.getAllByText("Active").length).toBeGreaterThanOrEqual(2);
    expect(
      screen.getByRole("button", { name: "Edit scenario" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: `More actions for ${mappedRow.name}` }),
    ).toBeInTheDocument();
    expect(
      within(screen.getByTestId("lifecycle-actions")).getByRole("button", {
        name: "Validate scenario against the environment",
      }),
    ).toBeInTheDocument();
    fireEvent.click(toggleButton);
    expect(onToggleMustPass).toHaveBeenCalledWith(mappedRow);
  });

  it("renders 4 summary tiles (Recent runs, Sub-goals, Checks, Changes)", () => {
    const mappedRow = scenarioFromApi(API_ROW);
    renderWithQuery(
      <ScenarioDrawer
        envId="env-1"
        row={mappedRow}
        onClose={vi.fn()}
        onEdit={vi.fn()}
      />,
    );

    const summaryStrip = screen.getByTestId("scenario-summary-tiles");
    expect(within(summaryStrip).getByText("Recent runs")).toBeInTheDocument();
    expect(within(summaryStrip).getByText("Sub-goals")).toBeInTheDocument();
    expect(within(summaryStrip).getByText("3")).toBeInTheDocument();
    expect(within(summaryStrip).getByText("Checks")).toBeInTheDocument();
    expect(within(summaryStrip).getByText("2/2")).toBeInTheDocument();
    expect(within(summaryStrip).getByText("Changes")).toBeInTheDocument();
    expect(within(summaryStrip).getByText("Changed")).toBeInTheDocument();
  });

  it("renders Tags and suites section with tags, suite name, Add to suite when versioned, and shared-history note", () => {
    const mappedRow = scenarioFromApi(API_ROW);
    renderWithQuery(
      <ScenarioDrawer
        envId="env-1"
        row={mappedRow}
        versioned
        onClose={vi.fn()}
        onEdit={vi.fn()}
      />,
    );

    expect(screen.getByText("Tags and suites")).toBeInTheDocument();
    expect(screen.getByText("risk=refund")).toBeInTheDocument();
    expect(screen.getByText("Refund release gate")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Add to suite" })).toBeInTheDocument();
    expect(
      screen.getByText(
        "Being in two suites is still one scenario, with one history.",
      ),
    ).toBeInTheDocument();
  });

  it("hides Add to suite on unversioned environments and unsaved draft additions", () => {
    const mappedRow = scenarioFromApi({ ...API_ROW, draft_change: "added" });
    const { rerender } = renderWithQuery(
      <ScenarioDrawer
        envId="env-1"
        row={mappedRow}
        versioned
        onClose={vi.fn()}
        onEdit={vi.fn()}
      />,
    );
    expect(screen.queryByRole("button", { name: "Add to suite" })).toBeNull();

    rerender(
      <QueryClientProvider
        client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}
      >
        <ScenarioDrawer
          envId="env-1"
          row={scenarioFromApi(API_ROW)}
          versioned={false}
          onClose={vi.fn()}
          onEdit={vi.fn()}
        />
      </QueryClientProvider>,
    );
    expect(screen.queryByRole("button", { name: "Add to suite" })).toBeNull();
  });

  it("hides Must pass toggle when locked", () => {
    const mappedRow = scenarioFromApi(API_ROW);
    renderWithQuery(
      <ScenarioDrawer
        envId="env-1"
        row={mappedRow}
        onClose={vi.fn()}
        onEdit={vi.fn()}
        onToggleMustPass={vi.fn()}
        locked
      />,
    );

    expect(
      screen.queryByRole("button", {
        name: `Remove must pass from ${mappedRow.name}`,
      }),
    ).toBeNull();
  });
});
