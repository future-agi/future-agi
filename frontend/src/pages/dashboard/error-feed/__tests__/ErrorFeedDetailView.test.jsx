import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import { MD_UP, rulesOf } from "src/utils/__tests__/styleRules";
import { copyToClipboard } from "src/utils/utils";
import { enqueueSnackbar } from "notistack";
import ErrorFeedDetailView from "../ErrorFeedDetailView";
import { downloadFile } from "../exportTracesCsv";

const CLUSTER_ID = "E-9C01E76F";
const exportMutate = vi.hoisted(() => vi.fn());
const detailMock = vi.hoisted(() => ({
  status: "escalating",
  project_id: "proj-1",
  status_origin: "system",
  status_changed_at: null,
  error_type: "llm",
}));

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ id: CLUSTER_ID }),
}));

vi.mock("src/api/errorFeed/error-feed", () => ({
  useErrorFeedList: () => ({ data: { data: [] }, isLoading: false }),
  useErrorFeedRedirect: () => ({
    data: { resolved_cluster_id: CLUSTER_ID },
    isLoading: false,
    isError: false,
  }),
  useErrorFeedDetail: () => ({
    data: {
      row: {
        cluster_id: CLUSTER_ID,
        project_id: detailMock.project_id,
        project: "qa_eval_tags_continuous_2026_09_24_with_a_long_name",
        users_affected: 0,
        error: {
          name: "Agent picks the wrong region",
          type: detailMock.error_type,
        },
        status: detailMock.status,
        status_origin: detailMock.status_origin,
        status_changed_at: detailMock.status_changed_at,
        severity: "high",
        trace_count: 5,
      },
      description: "The agent reads the region from the stale profile.",
      fix_hypothesis: "Read the region from the current request.",
      falsifier: "Wrong regions continue after the agent reads the request.",
    },
    isLoading: false,
  }),
  useUpdateErrorFeedIssue: () => ({ mutate: vi.fn(), isPending: false }),
  useExportErrorFeedTraces: () => ({ mutate: exportMutate, isPending: false }),
}));

vi.mock("../exportTracesCsv", async (importOriginal) => ({
  ...(await importOriginal()),
  downloadFile: vi.fn(),
}));

vi.mock("src/utils/utils", async (importOriginal) => ({
  ...(await importOriginal()),
  copyToClipboard: vi.fn(),
}));

vi.mock("notistack", async (importOriginal) => {
  const enqueueSnackbar = vi.fn();
  return {
    ...(await importOriginal()),
    enqueueSnackbar,
    useSnackbar: () => ({ enqueueSnackbar }),
  };
});

vi.mock("src/components/share-dialog", () => ({ ShareDialog: () => null }));
vi.mock("../useAnalyzeRunner", () => ({ useAnalyzeRunner: () => {} }));
vi.mock("../components/ErrorMetadataPanel", () => ({
  default: ({ onHide, hideButtonRef }) => (
    <div data-testid="metadata-panel">
      <button type="button" onClick={onHide} ref={hideButtonRef}>
        Hide panel
      </button>
    </div>
  ),
  LinearTeamPicker: () => null,
}));
vi.mock("../components/OverviewTab", () => ({ default: () => null }));
vi.mock("../components/TracesTab", () => ({ default: () => null }));
vi.mock("../components/TrendsTab", () => ({ default: () => null }));
vi.mock("../components/ClusterHeadlineCard", () => ({ default: () => null }));
vi.mock("../components/AnalyzeTab", () => ({ default: () => null }));
vi.mock("../epoch/IssueEpochAction", () => ({
  default: () => <button type="button" data-testid="header-epoch-action" />,
}));
vi.mock("../epoch/IssueEpochStrip", () => ({ default: () => null }));
vi.mock("../epoch/RunEpochDrawer", () => ({
  default: ({ open }) => (open ? <div data-testid="run-epoch-open" /> : null),
}));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { FIX_MY_AGENT: "fix_my_agent" },
  useFeatureAllowed: () => ({ allowed: true, isLoading: false }),
}));
vi.mock("src/api/errorFeed/epochFromIssue", () => ({
  useIssueEpoch: () => ({ status: null, known: true }),
}));

describe("Error Feed detail: phone layout", () => {
  it("stacks the issue and its Triage panel, side by side from 900 px", () => {
    render(<ErrorFeedDetailView />);
    const page = screen.getByTestId("issue-page");
    const rules = rulesOf(page);
    expect(rules.base["flex-direction"]).toBe("column");
    expect(rules.base.overflow).toBe("auto");
    expect(rules[MD_UP]["flex-direction"]).toBe("row");
    expect(rules[MD_UP].overflow).toBe("hidden");
    const main = rulesOf(page.firstElementChild);
    expect(main.base.flex).toBe("none");
    expect(main[MD_UP].flex).toBe("1");
  });

  it("gives the title its own line above the buttons on a phone", () => {
    render(<ErrorFeedDetailView />);
    const buttons = screen.getByTestId("issue-actions");
    expect(rulesOf(buttons).base["flex-wrap"]).toBe("wrap");
    expect(rulesOf(buttons)[MD_UP]["flex-wrap"]).toBe("nowrap");
    const header = rulesOf(buttons.parentElement);
    expect(header.base["flex-direction"]).toBe("column");
    expect(header[MD_UP]["flex-direction"]).toBe("row");
  });
});

describe("Error Feed detail: Copy cluster ID", () => {
  beforeEach(() => {
    detailMock.status = "escalating";
    detailMock.status_changed_at = null;
    vi.mocked(copyToClipboard).mockReset();
    vi.mocked(enqueueSnackbar).mockReset();
  });

  it("copies the cluster ID and briefly turns the button into a check", async () => {
    vi.mocked(copyToClipboard).mockResolvedValue(true);
    render(<ErrorFeedDetailView />);

    await userEvent.click(
      screen.getByRole("button", { name: "Copy cluster ID" }),
    );

    expect(copyToClipboard).toHaveBeenCalledWith(CLUSTER_ID);
    expect(
      await screen.findByRole("button", { name: "Copied" }),
    ).toBeInTheDocument();
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    await waitFor(
      () =>
        expect(
          screen.getByRole("button", { name: "Copy cluster ID" }),
        ).toBeInTheDocument(),
      { timeout: 3000 },
    );
  });

  it("says so when the copy fails", async () => {
    vi.mocked(copyToClipboard).mockResolvedValue(false);
    render(<ErrorFeedDetailView />);

    await userEvent.click(
      screen.getByRole("button", { name: "Copy cluster ID" }),
    );

    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Couldn't copy the cluster ID",
      { variant: "error" },
    );
  });
});

describe("Error Feed detail: Export", () => {
  const overview = {
    pattern_summary: { insights: [] },
    representative_traces: [
      { id: "t-1", timestamp: "2026-11-18T10:00:00Z", evidence: {} },
    ],
    representative_total: 5,
  };

  beforeEach(() => {
    exportMutate.mockReset();
    exportMutate.mockImplementation((_vars, { onSuccess }) =>
      onSuccess(overview),
    );
    vi.mocked(downloadFile).mockReset();
  });

  const choose = async (item) => {
    render(<ErrorFeedDetailView />);
    await userEvent.click(screen.getByRole("button", { name: "Export" }));
    await userEvent.click(screen.getByRole("menuitem", { name: item }));
  };

  it("opens the menus with focus on the first item, not the section label", async () => {
    render(<ErrorFeedDetailView />);
    expect(screen.getByRole("button", { name: "Resolve" })).toBeInTheDocument();
    await userEvent.click(screen.getByRole("button", { name: "Export" }));
    expect(document.activeElement).toHaveAttribute("role", "menuitem");
    await userEvent.keyboard("{Escape}");
    await userEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(screen.getByRole("menuitem", { name: "Acknowledge" })).toHaveFocus();
  });

  it("downloads the traces as CSV", async () => {
    await choose(/^Traces/);

    expect(exportMutate).toHaveBeenCalledWith(
      { clusterId: CLUSTER_ID },
      expect.any(Object),
    );
    expect(downloadFile).toHaveBeenCalledWith(
      expect.stringMatching(/^trace_id,timestamp,/),
      `error-feed-${CLUSTER_ID}-traces.csv`,
      "text/csv;charset=utf-8",
    );
  });

  it("downloads the stored analysis as Markdown", async () => {
    await choose(/^Analysis/);

    expect(exportMutate).toHaveBeenCalledWith(
      { clusterId: CLUSTER_ID, repLimit: 10 },
      expect.any(Object),
    );
    const [markdown, filename, type] = vi.mocked(downloadFile).mock.calls[0];
    expect(filename).toBe(`error-feed-${CLUSTER_ID}-analysis.md`);
    expect(type).toBe("text/markdown;charset=utf-8");
    expect(markdown).toContain(
      "## Suggested change\n\nRead the region from the current request.",
    );
    expect(markdown).toContain("### t-1");
  });
});

describe("Error Feed detail: openEpoch query param (C4)", () => {
  beforeEach(() => {
    detailMock.status = "escalating";
    detailMock.status_changed_at = null;
  });

  it("auto-opens RunEpochDrawer when ?openEpoch=1 is present and clears the param", async () => {
    window.history.replaceState(
      null,
      "",
      `/dashboard/error-feed/${CLUSTER_ID}?openEpoch=1`,
    );
    render(<ErrorFeedDetailView />);
    expect(await screen.findByTestId("run-epoch-open")).toBeInTheDocument();
    await waitFor(() => expect(window.location.search).toBe(""));
  });
});

describe("Error Feed detail: Reopened banner", () => {
  beforeEach(() => {
    detailMock.status = "reopened";
    detailMock.status_origin = "system";
    detailMock.status_changed_at = new Date(
      Date.now() - 15 * 60_000,
    ).toISOString();
  });

  it("renders ReopenedBanner, suppresses duplicate header Run Epoch, and opens RunEpochDrawer on Fix again click", async () => {
    render(<ErrorFeedDetailView />);

    expect(screen.getByTestId("reopened-banner")).toBeInTheDocument();
    expect(screen.queryByTestId("header-epoch-action")).not.toBeInTheDocument();
    expect(screen.queryByTestId("run-epoch-open")).not.toBeInTheDocument();

    await userEvent.click(screen.getByTestId("reopened-fix-again"));
    expect(screen.getByTestId("run-epoch-open")).toBeInTheDocument();
  });

  it("omits the error type pill chip when error.type formats to an empty label", () => {
    const previousType = detailMock.error_type;
    detailMock.error_type = "Error";
    try {
      const { container } = render(<ErrorFeedDetailView />);
      const chipLabels = Array.from(
        container.querySelectorAll(".MuiChip-label"),
      ).map((element) => element.textContent?.trim() ?? "");
      expect(chipLabels.every((label) => label.length > 0)).toBe(true);
      expect(screen.queryByLabelText("Error type")).not.toBeInTheDocument();
    } finally {
      detailMock.error_type = previousType;
    }
  });
});

describe("Error Feed detail: header chips (TH-16385)", () => {
  it("keeps the chips on one line and shortens the long ones", async () => {
    render(<ErrorFeedDetailView />);

    const type = screen.getByTestId("issue-header-type");
    const project = screen.getByTestId("issue-header-project");
    const row = type.parentElement;
    expect(project.parentElement).toBe(row);
    expect(getComputedStyle(row).flexWrap).toBe("nowrap");
    expect(getComputedStyle(row).overflow).toBe("hidden");
    // The long chips may shrink; the short counts keep their width.
    expect(getComputedStyle(type).minWidth).toBe("0");
    expect(getComputedStyle(project).minWidth).toBe("0");
    const traces = screen.getByRole("button", { name: /5 linked traces/ });
    expect(getComputedStyle(traces).flexShrink).toBe("0");
    expect(getComputedStyle(traces).whiteSpace).toBe("nowrap");

    // A shortened chip shows its full text on hover.
    await userEvent.hover(project);
    expect(await screen.findByRole("tooltip")).toHaveTextContent(
      "qa_eval_tags_continuous_2026_09_24_with_a_long_name",
    );
  });
});

describe("Error Feed detail: hide the right panel", () => {
  // This test environment has no localStorage, so give the page an
  // in-memory one.
  beforeEach(() => {
    const store = new Map();
    vi.stubGlobal("localStorage", {
      getItem: (k) => (store.has(k) ? store.get(k) : null),
      setItem: (k, v) => store.set(k, String(v)),
      removeItem: (k) => store.delete(k),
      clear: () => store.clear(),
    });
  });
  afterEach(() => vi.unstubAllGlobals());

  it("hides the panel to a strip, shows it again, and remembers the choice", async () => {
    const { unmount } = render(<ErrorFeedDetailView />);
    expect(screen.getByTestId("metadata-panel")).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Hide panel" }));
    expect(screen.queryByTestId("metadata-panel")).not.toBeInTheDocument();
    expect(screen.getByTestId("error-panel-strip")).toBeInTheDocument();
    expect(window.localStorage.getItem("error-feed:side-panel-hidden")).toBe(
      "1",
    );

    // Still hidden after a reload.
    unmount();
    render(<ErrorFeedDetailView />);
    expect(screen.queryByTestId("metadata-panel")).not.toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Show panel" }));
    expect(screen.getByTestId("metadata-panel")).toBeInTheDocument();
    expect(screen.queryByTestId("error-panel-strip")).not.toBeInTheDocument();
    expect(
      window.localStorage.getItem("error-feed:side-panel-hidden"),
    ).toBeNull();
  });

  it("moves focus to the button that replaces the pressed one", async () => {
    render(<ErrorFeedDetailView />);
    await userEvent.click(screen.getByRole("button", { name: "Hide panel" }));
    expect(screen.getByRole("button", { name: "Show panel" })).toHaveFocus();
    await userEvent.click(screen.getByRole("button", { name: "Show panel" }));
    expect(screen.getByRole("button", { name: "Hide panel" })).toHaveFocus();
  });

  it("animates the width, but not for reduced motion", async () => {
    render(<ErrorFeedDetailView />);
    const slot = screen.getByTestId("error-panel-slot");
    expect(getComputedStyle(slot).width).toBe("268px");
    expect(getComputedStyle(slot).transition).toMatch(/width/);
    await userEvent.click(screen.getByRole("button", { name: "Hide panel" }));
    expect(getComputedStyle(slot).width).toBe("40px");
    const css = [...document.querySelectorAll("style")]
      .map((el) => el.textContent)
      .join("");
    expect(css).toMatch(
      /prefers-reduced-motion: ?reduce\)\s*\{[^}]*transition: ?none/,
    );
  });
});
