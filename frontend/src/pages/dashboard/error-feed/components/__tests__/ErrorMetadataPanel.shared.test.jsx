import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";
import { MD_UP, rulesOf } from "src/utils/__tests__/styleRules";
import ErrorMetadataPanel from "../ErrorMetadataPanel";
import { SharedIssueContext } from "../../sharedIssueContext";
import { useErrorFeedStore } from "../../store";
import { palette } from "src/theme/palette";

const mocks = vi.hoisted(() => ({
  useOrgMembersInfinite: vi.fn(() => ({
    data: [],
    hasNextPage: false,
    fetchNextPage: vi.fn(),
    isFetchingNextPage: false,
  })),
  useErrorFeedSidebar: vi.fn(() => ({ data: undefined, isLoading: false })),
  useLinearTeams: vi.fn(() => ({ data: undefined, isLoading: false })),
  useSharedIssueSidebar: vi.fn(() => ({ data: undefined, isLoading: false })),
  useCanTriageErrorFeed: vi.fn(() => true),
  mutate: vi.fn(),
}));

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useOrgMembersInfinite: mocks.useOrgMembersInfinite,
}));
vi.mock("src/api/shared-links", () => ({
  useSharedIssueSidebar: mocks.useSharedIssueSidebar,
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-1" }),
}));
vi.mock("src/api/errorFeed/error-feed", () => ({
  useErrorFeedSidebar: mocks.useErrorFeedSidebar,
  useUpdateErrorFeedIssue: () => ({ mutate: mocks.mutate, isPending: false }),
  useLinearTeams: mocks.useLinearTeams,
  useCreateLinearIssue: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("src/api/errorFeed/alerts", () => ({
  useErrorFeedAlerts: () => ({ data: [], isLoading: false }),
}));
vi.mock("src/api/integrations", () => ({
  useIntegrationConnections: () => ({ data: [], isLoading: false }),
}));
vi.mock("src/utils/errorFeedPermissions", () => ({
  useCanTriageErrorFeed: () => mocks.useCanTriageErrorFeed(),
}));

const error = {
  cluster_id: "E-1",
  status: "escalating",
  severity: "high",
  assignees: ["owner@acme.test"],
  trace_count: 8,
  first_seen: "2026-10-21T12:00:00Z",
  external_issue_url: "https://linear.app/acme/issue/ISSUE-1",
  external_issue_id: "ISSUE-1",
};

const shared = {
  token: "tok",
  sidebar: {
    timeline: { age_days: 5 },
    evaluations: [
      { label: "Groundedness", type: "deterministic", result: "failed", value: "Failed" },
    ],
    co_occurring_issues: [],
  },
};

describe("ErrorMetadataPanel layout", () => {
  it("takes the phone's width and stays a 268 px column from 900 px", () => {
    const { container } = render(
      <SharedIssueContext.Provider value={shared}>
        <ErrorMetadataPanel error={error} />
      </SharedIssueContext.Provider>,
    );
    const rules = rulesOf(container.firstElementChild);
    expect(rules.base.width).toBe("100%");
    expect(rules.base["overflow-y"]).toBe("visible");
    expect(rules[MD_UP].width).toBe("268px");
    expect(rules[MD_UP]["overflow-y"]).toBe("auto");
    expect(rules.base["border-width"]).toBe("1px 0 0");
    expect(rules[MD_UP]["border-width"]).toBe("0 0 0 1px");
  });
});

describe("ErrorMetadataPanel on a shared issue", () => {
  it("shows triage and metadata as text with no editing or Linear actions", () => {
    render(
      <SharedIssueContext.Provider value={shared}>
        <ErrorMetadataPanel error={error} />
      </SharedIssueContext.Provider>,
    );

    expect(screen.getByText("owner@acme.test")).toBeInTheDocument();
    expect(screen.getByText("Groundedness")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /ISSUE-1/ })).toHaveAttribute(
      "href",
      "https://linear.app/acme/issue/ISSUE-1",
    );
    expect(
      screen.queryByRole("button", { name: /connect|create issue/i }),
    ).not.toBeInTheDocument();
    for (const [orgId] of mocks.useOrgMembersInfinite.mock.calls) {
      expect(orgId).toBeFalsy();
    }
    for (const [clusterId] of mocks.useErrorFeedSidebar.mock.calls) {
      expect(clusterId).toBeFalsy();
    }
    expect(mocks.useLinearTeams).not.toHaveBeenCalled();
  });

  it("follows the trace picked in Traces affected", () => {
    useErrorFeedStore.setState({
      selectedTraceIdByCluster: { "E-1": "trace-2" },
    });
    mocks.useSharedIssueSidebar.mockReturnValue({
      data: {
        ...shared.sidebar,
        evaluations: [
          { label: "Tool schema", type: "deterministic", result: "unscored", value: "Mismatch" },
        ],
      },
      isLoading: false,
    });

    render(
      <SharedIssueContext.Provider value={shared}>
        <ErrorMetadataPanel error={error} />
      </SharedIssueContext.Provider>,
    );

    expect(mocks.useSharedIssueSidebar).toHaveBeenCalledWith("tok", "trace-2");
    expect(screen.getByText("Tool schema")).toBeInTheDocument();
    expect(screen.queryByText("Groundedness")).not.toBeInTheDocument();
  });

  it("does not show the first trace's metadata while the picked trace loads", () => {
    useErrorFeedStore.setState({
      selectedTraceIdByCluster: { "E-1": "trace-3" },
    });
    mocks.useSharedIssueSidebar.mockReturnValue({
      data: undefined,
      isLoading: true,
    });

    render(
      <SharedIssueContext.Provider value={shared}>
        <ErrorMetadataPanel error={error} />
      </SharedIssueContext.Provider>,
    );

    expect(screen.queryByText("Groundedness")).not.toBeInTheDocument();
  });

  it("never links a Linear URL that is not http or https", () => {
    render(
      <SharedIssueContext.Provider value={shared}>
        <ErrorMetadataPanel
          // Assembled so the lint rule against script URLs stays quiet.
          error={{
            ...error,
            external_issue_url: ["javascript", "alert(1)"].join(":"),
          }}
        />
      </SharedIssueContext.Provider>,
    );

    expect(
      screen.queryByRole("link", { name: /ISSUE-1/ }),
    ).not.toBeInTheDocument();
    expect(screen.getByText("ISSUE-1")).toBeInTheDocument();
  });
});

describe("ErrorMetadataPanel Checks colours", () => {
  it("colours each check by the verdict the API sends", () => {
    const { status } = palette("light");
    useErrorFeedStore.setState({ selectedTraceIdByCluster: {} });
    render(
      <SharedIssueContext.Provider
        value={{
          ...shared,
          sidebar: {
            ...shared.sidebar,
            evaluations: [
              { label: "Refund policy", type: "deterministic", result: "failed", value: "Failed" },
              { label: "Groundedness", type: "llm_judge", result: "passed", score: 0.9 },
              { label: "Sentiment", type: "deterministic", result: "unscored", value: "positive" },
            ],
          },
        }}
      >
        <ErrorMetadataPanel error={error} />
      </SharedIssueContext.Provider>,
    );

    const dotOf = (label) =>
      within(
        screen.getByText(label).closest("[data-testid='error-check-row']"),
      ).getByRole("img");
    expect(dotOf("Refund policy")).toHaveStyle({
      backgroundColor: status.danger.solid,
    });
    expect(dotOf("Groundedness")).toHaveStyle({
      backgroundColor: status.success.solid,
    });
    const unscored = dotOf("Sentiment");
    expect(unscored).not.toHaveStyle({ backgroundColor: status.danger.solid });
    expect(unscored).not.toHaveStyle({ backgroundColor: status.success.solid });
    // The header counts agree with the dots: the unscored check is no pass.
    expect(screen.getByTestId("error-checks")).toHaveTextContent(
      "1 failed · 1 passed · 1 unscored",
    );
  });
});

describe("ErrorMetadataPanel severity not assessed", () => {
  it("labels a default severity Pending, not Medium", () => {
    render(
      <ErrorMetadataPanel
        error={{
          ...error,
          severity: "medium",
          severity_source: "default",
          severity_assessment_status: "pending",
        }}
      />,
    );
    expect(screen.getByText("Pending")).toBeInTheDocument();
    expect(screen.queryByText("Medium")).not.toBeInTheDocument();
  });

  it("shows the real label once assessed", () => {
    render(
      <ErrorMetadataPanel
        error={{
          ...error,
          severity: "medium",
          severity_source: "llm",
          severity_assessment_status: "completed",
        }}
      />,
    );
    expect(screen.getByText("Medium")).toBeInTheDocument();
  });
});

describe("ErrorMetadataPanel issue switching and details", () => {
  it("resets severity and owner state when the issue changes", () => {
    mocks.useOrgMembersInfinite.mockReturnValue({
      data: [
        { email: "alice@acme.test", name: "Alice" },
        { email: "bob@acme.test", name: "Bob" },
      ],
    });
    const { rerender } = render(
      <ErrorMetadataPanel
        error={{
          ...error,
          cluster_id: "E-1",
          severity: "critical",
          assignees: ["alice@acme.test"],
        }}
      />,
    );
    expect(screen.getByText("Critical")).toBeInTheDocument();
    expect(screen.getByText("Alice")).toBeInTheDocument();

    rerender(
      <ErrorMetadataPanel
        error={{
          ...error,
          cluster_id: "E-2",
          severity: "low",
          assignees: ["bob@acme.test"],
        }}
      />,
    );
    expect(screen.getByText("Low")).toBeInTheDocument();
    expect(screen.getByText("Bob")).toBeInTheDocument();
    expect(screen.queryByText("Critical")).not.toBeInTheDocument();
    mocks.useOrgMembersInfinite.mockReturnValue({ data: [] });
  });

  it("shows Age and distinguishes manual reopen", () => {
    useErrorFeedStore.setState({ selectedTraceIdByCluster: {} });
    render(
      <SharedIssueContext.Provider value={shared}>
        <ErrorMetadataPanel
          error={{
            ...error,
            status: "reopened",
            status_origin: "manual",
            status_changed_at: "2026-10-22T12:00:00Z",
          }}
        />
      </SharedIssueContext.Provider>,
    );
    expect(screen.getByText("Age")).toBeInTheDocument();
    expect(screen.getByText("5 days")).toBeInTheDocument();
    expect(screen.getByText("Reopened manually")).toBeInTheDocument();
  });
});

describe("ErrorMetadataPanel Linear sidebar actions by workspace role", () => {
  afterEach(() => {
    mocks.useCanTriageErrorFeed.mockReturnValue(true);
    mocks.useLinearTeams.mockReturnValue({ data: undefined, isLoading: false });
  });

  const unlinkedError = {
    ...error,
    external_issue_url: null,
    external_issue_id: null,
  };

  it("hides Create issue for read-only viewers when Linear is connected", () => {
    mocks.useCanTriageErrorFeed.mockReturnValue(false);
    mocks.useLinearTeams.mockReturnValue({
      data: { connected: true, teams: [{ id: "team-1", name: "Platform" }] },
      isLoading: false,
    });

    render(<ErrorMetadataPanel error={unlinkedError} />);

    expect(screen.getByText("Connected")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /create issue/i }),
    ).not.toBeInTheDocument();
  });

  it("hides Connect for read-only viewers when Linear is not connected", () => {
    mocks.useCanTriageErrorFeed.mockReturnValue(false);
    mocks.useLinearTeams.mockReturnValue({
      data: { connected: false, teams: [] },
      isLoading: false,
    });

    render(<ErrorMetadataPanel error={unlinkedError} />);

    expect(screen.getByText("Not connected")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /^connect$/i }),
    ).not.toBeInTheDocument();
  });

  it("keeps the View link action for read-only viewers when an issue is already linked", () => {
    mocks.useCanTriageErrorFeed.mockReturnValue(false);
    mocks.useLinearTeams.mockReturnValue({
      data: { connected: true, teams: [] },
      isLoading: false,
    });

    render(
      <ErrorMetadataPanel
        error={{
          ...error,
          external_issue_url: "https://linear.app/acme/issue/LIN-1",
          external_issue_id: "LIN-1",
        }}
      />,
    );

    expect(
      screen.getByRole("button", { name: /view lin-1/i }),
    ).toBeInTheDocument();
  });

  it("lets members with triage access open the Linear team picker", () => {
    mocks.useCanTriageErrorFeed.mockReturnValue(true);
    mocks.useLinearTeams.mockReturnValue({
      data: { connected: true, teams: [{ id: "team-1", name: "Platform" }] },
      isLoading: false,
    });

    render(<ErrorMetadataPanel error={unlinkedError} />);

    fireEvent.click(screen.getByRole("button", { name: /create issue/i }));
    expect(screen.getByText("Create Linear Issue")).toBeInTheDocument();
  });
});


describe("ErrorMetadataPanel assignee pagination and fallback label", () => {
  afterEach(() => {
    mocks.useOrgMembersInfinite.mockReturnValue({
      data: [],
      hasNextPage: false,
      fetchNextPage: vi.fn(),
      isFetchingNextPage: false,
    });
    mocks.mutate.mockClear();
  });

  it("shows the assigned email instead of Assign when the assignee is not in loaded members", () => {
    mocks.useOrgMembersInfinite.mockReturnValue({
      data: [{ email: "member1@acme.test", name: "Member One" }],
      hasNextPage: true,
      fetchNextPage: vi.fn(),
      isFetchingNextPage: false,
    });

    render(
      <ErrorMetadataPanel
        error={{
          ...error,
          assignees: ["user31@acme.test"],
        }}
      />,
    );

    expect(screen.getByText("user31@acme.test")).toBeInTheDocument();
    expect(screen.queryByText("Assign")).not.toBeInTheDocument();
  });

  it("shows Assign only when no assignee is set", () => {
    render(
      <ErrorMetadataPanel
        error={{
          ...error,
          assignees: [],
        }}
      />,
    );

    expect(screen.getByText("Assign")).toBeInTheDocument();
  });

  it("fetches the next page on scroll and lets the user pick a member from page 2", () => {
    const fetchNextPage = vi.fn();
    mocks.useOrgMembersInfinite.mockReturnValue({
      data: [
        { email: "member1@acme.test", name: "Member One" },
        { email: "user31@acme.test", name: "User Thirty-One" },
      ],
      hasNextPage: true,
      fetchNextPage,
      isFetchingNextPage: false,
    });

    render(
      <ErrorMetadataPanel
        error={{
          ...error,
          assignees: [],
        }}
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Change assignee" }));
    const menuPaper = screen.getByRole("menu").parentElement;
    Object.defineProperty(menuPaper, "scrollTop", { value: 300, configurable: true });
    Object.defineProperty(menuPaper, "clientHeight", { value: 200, configurable: true });
    Object.defineProperty(menuPaper, "scrollHeight", { value: 500, configurable: true });
    fireEvent.scroll(menuPaper);
    expect(fetchNextPage).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByText("User Thirty-One"));
    expect(mocks.mutate).toHaveBeenCalledWith({
      clusterId: "E-1",
      assignee: "user31@acme.test",
    });
  });
});
