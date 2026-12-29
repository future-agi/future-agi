import { describe, expect, it, vi } from "vitest";
import { render, screen, within } from "src/utils/test-utils";
import { MD_UP, rulesOf } from "src/utils/__tests__/styleRules";
import userEvent from "@testing-library/user-event";
import ErrorChecksList from "../ErrorChecksList";
import ErrorMetadataPanel from "../ErrorMetadataPanel";

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useOrgMembersInfinite: () => ({
    data: [],
    hasNextPage: false,
    fetchNextPage: () => {},
    isFetchingNextPage: false,
  }),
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

  it("lists every check, failed first, with a status on each row", () => {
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
    const rows = screen.getAllByTestId("error-check-row");
    expect(rows).toHaveLength(2);
    expect(within(rows[0]).getByText("word_count")).toBeInTheDocument();
    expect(
      within(rows[0]).getByRole("img", { name: "Failed" }),
    ).toBeInTheDocument();
    expect(within(rows[1]).getByText("tone")).toBeInTheDocument();
    expect(
      within(rows[1]).getByRole("img", { name: "Passed" }),
    ).toBeInTheDocument();
    expect(within(rows[1]).getByText("0.91")).toBeInTheDocument();
    // No toggles: the box shows every check and scrolls instead.
    expect(screen.queryByRole("button")).toBeNull();
  });

  it("keeps a long list in a box that scrolls on its own", () => {
    render(<ErrorChecksList checks={checks(23)} />);

    expect(screen.getAllByTestId("error-check-row")).toHaveLength(23);
    const box = screen.getByTestId("error-checks-scroll");
    const style = getComputedStyle(box);
    expect(style.overflowY).toBe("auto");
    expect(style.overflowX).toBe("hidden");
    expect(parseFloat(style.maxHeight)).toBeGreaterThan(0);
    // The heading and counts sit in the same box, above the scrolling list.
    const outer = screen.getByTestId("error-checks");
    expect(within(outer).getByText("Checks")).toBeInTheDocument();
    expect(within(outer).getByText("All 23 passed")).toBeInTheDocument();
    expect(box.contains(screen.getByText("Checks"))).toBe(false);
  });

  it("shows a text result on the row when there is no score", () => {
    render(
      <ErrorChecksList
        checks={[
          { label: "word_count", result: "failed", value: "2 / 10" },
          { label: "judge", result: "failed", value: "ERROR" },
          { label: "tone", result: "passed", score: 0.5, value: "fine" },
          { label: "plain", result: "failed", value: "failed" },
        ]}
      />,
    );
    const rows = screen.getAllByTestId("error-check-row");
    const detailOf = (row) =>
      within(row).queryByTestId("error-check-detail")?.textContent ?? null;
    expect(detailOf(rows[0])).toBe("2 / 10");
    expect(detailOf(rows[1])).toBe("ERROR");
    // A plain verdict adds nothing to the dot.
    expect(detailOf(rows[2])).toBeNull();
    // With a score, the score shows and the text stays in the tooltip.
    expect(within(rows[3]).getByText("0.50")).toBeInTheDocument();
    expect(detailOf(rows[3])).toBeNull();

    const style = getComputedStyle(
      within(rows[0]).getByTestId("error-check-detail"),
    );
    expect(style.textOverflow).toBe("ellipsis");
    expect(style.minWidth).toBe("0");
  });

  it("says all passed when no check failed", () => {
    render(<ErrorChecksList checks={checks(3)} />);
    expect(screen.getByText("All 3 passed")).toBeInTheDocument();
    expect(screen.getAllByTestId("error-check-row")).toHaveLength(3);
  });

  it("counts a check with no verdict as unscored, not passed", () => {
    render(
      <ErrorChecksList
        checks={[
          { label: "sentiment", result: "unscored", value: "positive" },
          { label: "tone", result: "passed", score: 0.9 },
          { label: "word_count", result: "failed", value: "2 / 10" },
        ]}
      />,
    );

    expect(screen.getByTestId("error-checks")).toHaveTextContent(
      "1 failed · 1 passed · 1 unscored",
    );
    const rows = screen.getAllByTestId("error-check-row");
    expect(rows).toHaveLength(3);
    expect(within(rows[0]).getByText("word_count")).toBeInTheDocument();
    expect(within(rows[1]).getByText("tone")).toBeInTheDocument();
    expect(within(rows[2]).getByText("sentiment")).toBeInTheDocument();
    const segments = Array.from(
      screen.getByTestId("error-checks-bar").children,
    ).map((s) => s.getAttribute("data-segment"));
    expect(segments).toEqual(["failed", "passed", "unscored"]);
  });

  it("never says passed when no check has a verdict", () => {
    render(
      <ErrorChecksList
        checks={[
          { label: "sentiment", result: "unscored", value: "positive" },
          { label: "topic", result: "unscored", value: "billing" },
        ]}
      />,
    );

    const box = screen.getByTestId("error-checks");
    expect(box).toHaveTextContent("2 unscored");
    expect(box).not.toHaveTextContent(/passed/);
    expect(screen.getAllByTestId("error-check-row")).toHaveLength(2);
    const segments = Array.from(
      screen.getByTestId("error-checks-bar").children,
    ).map((s) => s.getAttribute("data-segment"));
    expect(segments).toEqual(["unscored"]);
  });
});

describe("ErrorMetadataPanel checks", () => {
  it("never scrolls sideways and lists failed checks first", () => {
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
    // jsdom's computed style leaves out @media rules, so the column's own
    // scrolling from 900 px is read from the rules.
    expect(rulesOf(panel)[MD_UP]["overflow-y"]).toBe("auto");
    expect(screen.getByText("First seen")).toBeInTheDocument();

    // All 12 checks are listed; the 3 failed ones, long name included, lead.
    expect(screen.getByText("3 failed")).toBeInTheDocument();
    const rows = screen.getAllByTestId("error-check-row");
    expect(rows).toHaveLength(12);
    expect(within(rows[0]).getByText(LONG_NAME)).toBeInTheDocument();
    expect(rows[2].getAttribute("data-status")).toBe("Failed");
    expect(rows[3].getAttribute("data-status")).toBe("Passed");
  });
});

describe("ErrorMetadataPanel hide button", () => {
  const error = {
    cluster_id: "E-2",
    status: "escalating",
    severity: "high",
    assignees: [],
  };

  it("shows Hide panel beside Triage only when the page can hide it", async () => {
    const { unmount } = render(<ErrorMetadataPanel error={error} />);
    expect(screen.queryByRole("button", { name: "Hide panel" })).toBeNull();
    unmount();

    const onHide = vi.fn();
    render(<ErrorMetadataPanel error={error} onHide={onHide} />);
    await userEvent.click(screen.getByRole("button", { name: "Hide panel" }));
    expect(onHide).toHaveBeenCalledTimes(1);
  });
});
