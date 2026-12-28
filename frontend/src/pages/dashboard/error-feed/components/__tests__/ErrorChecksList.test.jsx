import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import ErrorChecksList from "../ErrorChecksList";
import ErrorMetadataPanel from "../ErrorMetadataPanel";

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useOrgMembers: () => ({ data: [] }),
}));
vi.mock("src/api/shared-links", () => ({
  useSharedIssueSidebar: () => ({ data: undefined, isLoading: false }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-1" }),
}));
vi.mock("src/api/errorFeed/alerts", () => ({
  useErrorFeedAlerts: () => ({ data: [], isLoading: false }),
}));
vi.mock("src/api/integrations", () => ({
  useIntegrationConnections: () => ({ data: [], isLoading: false }),
}));

const LONG_NAME =
  "qa_ud_voice_all_single_py_pct_20260925_with_a_much_longer_suffix";

const sidebarChecks = Array.from({ length: 12 }, (_, i) => ({
  label: i === 0 ? LONG_NAME : `check_${i}`,
  type: "deterministic",
  result: i % 4 === 0 ? "failed" : "passed",
  score: null,
  value: i % 4 === 0 ? "Failed" : "Passed",
}));

vi.mock("src/api/errorFeed/error-feed", () => ({
  useErrorFeedSidebar: () => ({
    data: {
      timeline: { age_days: 3 },
      evaluations: sidebarChecks,
      co_occurring_issues: [],
    },
    isLoading: false,
  }),
  useUpdateErrorFeedIssue: () => ({ mutate: vi.fn(), isPending: false }),
  useLinearTeams: () => ({ data: undefined, isLoading: false }),
  useCreateLinearIssue: () => ({ mutate: vi.fn(), isPending: false }),
}));

const checks = (n, overrides = {}) =>
  Array.from({ length: n }, (_, i) => ({
    label: `check_${i}`,
    result: "passed",
    ...overrides[i],
  }));

describe("ErrorChecksList", () => {
  it("truncates a very long check name and keeps the full name for hover", async () => {
    render(
      <ErrorChecksList checks={[{ label: LONG_NAME, result: "failed" }]} />,
    );

    const name = screen.getByText(LONG_NAME);
    const style = getComputedStyle(name);
    expect(style.whiteSpace).toBe("nowrap");
    expect(style.overflow).toBe("hidden");
    expect(style.textOverflow).toBe("ellipsis");
    // A flex child only shrinks below its text width with min-width 0.
    expect(style.minWidth).toBe("0");

    await userEvent.hover(name);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(LONG_NAME);
  });

  it("shows a status on every row and the failed and passed counts", async () => {
    render(
      <ErrorChecksList
        checks={[
          { label: "tone", result: "passed", score: 0.912 },
          { label: "word_count", result: "failed", value: "2 / 10" },
        ]}
      />,
    );

    expect(screen.getByText("1 failed")).toBeInTheDocument();
    expect(screen.getByText(/· 1 passed/)).toBeInTheDocument();
    // Passed checks stay hidden until asked for.
    let rows = screen.getAllByTestId("error-check-row");
    expect(rows).toHaveLength(1);
    expect(within(rows[0]).getByText("word_count")).toBeInTheDocument();
    expect(
      within(rows[0]).getByRole("img", { name: "Failed" }),
    ).toBeInTheDocument();

    await userEvent.click(
      screen.getByRole("button", { name: "Show 1 passed" }),
    );
    rows = screen.getAllByTestId("error-check-row");
    expect(rows).toHaveLength(2);
    expect(within(rows[1]).getByText("tone")).toBeInTheDocument();
    expect(
      within(rows[1]).getByRole("img", { name: "Passed" }),
    ).toBeInTheDocument();
    expect(within(rows[1]).getByText("0.91")).toBeInTheDocument();
  });

  it("shows five failed checks and expands to all of them", async () => {
    render(
      <ErrorChecksList
        checks={checks(
          12,
          Object.fromEntries(
            Array.from({ length: 8 }, (_, i) => [i, { result: "failed" }]),
          ),
        )}
      />,
    );

    expect(screen.getAllByTestId("error-check-row")).toHaveLength(5);
    await userEvent.click(
      screen.getByRole("button", { name: "Show all 8 failed" }),
    );
    expect(screen.getAllByTestId("error-check-row")).toHaveLength(8);
    await userEvent.click(
      screen.getByRole("button", { name: "Show 4 passed" }),
    );
    expect(screen.getAllByTestId("error-check-row")).toHaveLength(12);
    await userEvent.click(screen.getByRole("button", { name: "Show fewer" }));
    expect(screen.getAllByTestId("error-check-row")).toHaveLength(9);
  });

  it("says all passed and lists nothing until asked when no check failed", () => {
    render(<ErrorChecksList checks={checks(3)} />);
    expect(screen.getByText("All 3 passed")).toBeInTheDocument();
    expect(screen.queryAllByTestId("error-check-row")).toHaveLength(0);
    expect(screen.queryByRole("button", { name: /failed/ })).toBeNull();
    expect(
      screen.getByRole("button", { name: "Show 3 passed" }),
    ).toBeInTheDocument();
  });
});

describe("ErrorMetadataPanel checks", () => {
  it("never scrolls sideways and lists failed checks first", async () => {
    const { container } = render(
      <ErrorMetadataPanel
        error={{
          cluster_id: "E-1",
          status: "escalating",
          severity: "high",
          assignees: [],
          first_seen: "2026-12-20T12:00:00Z",
        }}
      />,
    );

    const panel = container.firstChild;
    expect(getComputedStyle(panel).overflowX).toBe("hidden");
    expect(getComputedStyle(panel).overflowY).toBe("auto");
    expect(screen.getByText("First seen")).toBeInTheDocument();

    // Failed checks lead, so the long failing name is in the short list.
    expect(screen.getByText(LONG_NAME)).toBeInTheDocument();
    // 3 of the 12 fail: only those show until the passed ones are asked for.
    expect(screen.getByText("3 failed")).toBeInTheDocument();
    expect(screen.getAllByTestId("error-check-row")).toHaveLength(3);
    await userEvent.click(
      screen.getByRole("button", { name: "Show 9 passed" }),
    );
    expect(screen.getAllByTestId("error-check-row")).toHaveLength(12);
  });
});
