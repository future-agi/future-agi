import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import CssBaseline from "@mui/material/CssBaseline";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { palette } from "src/theme/palette";
import { paths } from "src/routes/paths";

const axiosGet = vi.hoisted(() => vi.fn());

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => axiosGet(...args),
  },
}));

const { default: SubmissionStatusPage } = await import(
  "../SubmissionStatusPage"
);

const testTheme = createTheme({
  palette: palette("light"),
  spacing: (factor) => `${0.25 * factor}rem`,
});

const STATIC_CHECK_IDS = [
  ["S1", "Archive size limits"],
  ["S2", "Safe archive paths"],
  ["S3", "Manifest schema"],
  ["S4", "Licence check"],
  ["S5", "Uploaded proofs stripped"],
  ["S6", "Withheld globs"],
  ["S7", "No agent code (public only)"],
  ["S8", "Python wheel validation"],
  ["S9", "Secret scan"],
  ["S10", "Digest blocklist"],
];

const CERT_CHECK_IDS = [
  ["C1", "Schema and tools"],
  ["C2", "Reference passes"],
  ["C3", "Baselines fail"],
  ["C4", "Held-out material absent"],
  ["C5", "No text leak"],
  ["C6", "Deterministic seal"],
  ["C7", "Task splits"],
  ["C8", "Public preview"],
];

const buildChecks = (specs, group, overridesById = {}, defaultStatus = "waiting") =>
  specs.map(([id, label]) => ({
    id,
    group,
    label,
    status: defaultStatus,
    code: "",
    detail: "",
    reason: null,
    fix: null,
    checked: null,
    total: null,
    not_checked_count: null,
    ...(overridesById[id] || {}),
  }));

const makeSubmissionPayload = (overrides = {}) => {
  const staticChecks =
    overrides.static_checks ||
    buildChecks(STATIC_CHECK_IDS, "static", {}, "waiting");
  const certificationChecks =
    overrides.certification_checks ||
    buildChecks(CERT_CHECK_IDS, "certification", {}, "waiting");

  return {
    id: "11111111-2222-3333-4444-555555555555",
    ref: "@acme/support-world",
    handle: "acme",
    name: "support-world",
    title: "Support World",
    summary: "Customer support environment for billing and refunds.",
    version: "1.0.0",
    visibility: "private",
    entry_status: "listed",
    packaging_kind: "python_wheel",
    runtime_kind: "python",
    certification_status: "certifying",
    certified_at: null,
    published_at: null,
    yanked_at: null,
    yanked_reason: "",
    created_at: "2026-12-22T10:00:00Z",
    parent_version_id: null,
    digests: {
      package_digest: "sha256:pkg1234567890abcdef",
      archive_sha256: "sha256:arc1234567890abcdef",
      environment_digest: "",
      suite_digest: "",
      public_suite_digest: "",
    },
    sample: {
      checked: null,
      total: null,
    },
    static_checks: staticChecks,
    certification_checks: certificationChecks,
    checks: [...staticChecks, ...certificationChecks],
    failure: null,
    stripped_files: [],
    warnings: [],
    features: {
      private_registry: true,
      community_hub: false,
    },
    ...overrides,
  };
};

const renderSubmissionRoute = (
  submissionId = "11111111-2222-3333-4444-555555555555",
  props = {},
) => {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
    },
  });

  return render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={testTheme}>
        <CssBaseline />
        <MemoryRouter
          initialEntries={[
            paths.dashboard.simulate.environments.submission(submissionId),
          ]}
        >
          <Routes>
            <Route
              path="/dashboard/simulate/environments/submissions/:id"
              element={<SubmissionStatusPage {...props} />}
            />
            <Route
              path="/dashboard/simulate/environments/templates"
              element={<div data-testid="catalogue-destination">Catalogue</div>}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
};

describe("SubmissionStatusPage", () => {
  beforeEach(() => {
    axiosGet.mockReset();
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it("builds submission routes cleanly under paths.dashboard.simulate.environments", () => {
    expect(paths.dashboard.simulate.environments.submissions).toBe(
      "/dashboard/simulate/environments/submissions",
    );
    expect(paths.dashboard.simulate.environments.submission("abc")).toBe(
      "/dashboard/simulate/environments/submissions/abc",
    );
  });

  it("renders a loading skeleton while fetching submission status", () => {
    axiosGet.mockImplementation(() => new Promise(() => {}));

    renderSubmissionRoute();

    expect(screen.getByTestId("submission-status-loading")).toBeInTheDocument();
    expect(
      screen.getByRole("progressbar", { name: "Loading submission status" }),
    ).toBeInTheDocument();
  });

  it("stays hidden and renders an unavailable empty state on 404 (flag OFF or cross-org)", async () => {
    axiosGet.mockRejectedValueOnce({
      statusCode: 404,
      detail: "Not found.",
    });

    renderSubmissionRoute();

    expect(
      await screen.findByTestId("submission-status-unavailable"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("submission-status-page")).toBeNull();
    expect(screen.queryByText("Archive size limits")).toBeNull();
    expect(screen.queryByText("Schema and tools")).toBeNull();
  });

  it("stays hidden with zero submission controls when server reports features.private_registry is false", async () => {
    axiosGet.mockResolvedValueOnce({
      data: makeSubmissionPayload({
        features: { private_registry: false, community_hub: false },
      }),
    });

    renderSubmissionRoute();

    expect(
      await screen.findByTestId("submission-status-unavailable"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("submission-status-page")).toBeNull();
    expect(screen.queryByText("Support World")).toBeNull();
    expect(screen.queryByText("Archive size limits")).toBeNull();
  });

  it("renders an error state on non-404 failures and retries when requested", async () => {
    axiosGet
      .mockRejectedValueOnce({
        statusCode: 500,
        detail: "Certification service temporarily unavailable.",
      })
      .mockResolvedValueOnce({
        data: makeSubmissionPayload({
          certification_status: "certified",
          static_checks: buildChecks(STATIC_CHECK_IDS, "static", {}, "passed"),
          certification_checks: buildChecks(
            CERT_CHECK_IDS,
            "certification",
            {},
            "passed",
          ),
        }),
      });

    renderSubmissionRoute();

    const errorView = await screen.findByTestId("submission-status-error");
    expect(errorView).toHaveTextContent(
      "Certification service temporarily unavailable.",
    );

    fireEvent.click(within(errorView).getByRole("button", { name: "Retry" }));

    expect(
      await screen.findByTestId("submission-status-page"),
    ).toBeInTheDocument();
    expect(axiosGet).toHaveBeenCalledTimes(2);
  });

  it("renders an empty checks state when no checks have been recorded yet", async () => {
    axiosGet.mockResolvedValueOnce({
      data: makeSubmissionPayload({
        certification_status: "none",
        static_checks: [],
        certification_checks: [],
        checks: [],
      }),
    });

    renderSubmissionRoute();

    expect(
      await screen.findByText("No checks recorded yet"),
    ).toBeInTheDocument();
  });

  it("polls S1-S10 and C1-C8 from waiting to passed, displays sample sizes, reads 'not measured' (never 0) when unmeasured, and stops polling once certified", async () => {
    const waitingPayload = makeSubmissionPayload({
      certification_status: "certifying",
      sample: { checked: null, total: null },
      static_checks: buildChecks(STATIC_CHECK_IDS, "static", {}, "waiting"),
      certification_checks: buildChecks(
        CERT_CHECK_IDS,
        "certification",
        {},
        "waiting",
      ),
    });

    const passedPayload = makeSubmissionPayload({
      certification_status: "certified",
      certified_at: "2026-12-22T10:05:00Z",
      published_at: "2026-12-22T10:05:01Z",
      digests: {
        package_digest: "sha256:pkg1234567890abcdef",
        archive_sha256: "sha256:arc1234567890abcdef",
        environment_digest: "sha256:env1234567890abcdef",
        suite_digest: "sha256:suite1234567890abcdef",
        public_suite_digest: "sha256:pubsuite1234567890abcdef",
      },
      sample: { checked: 200, total: 500 },
      static_checks: buildChecks(STATIC_CHECK_IDS, "static", {}, "passed"),
      certification_checks: buildChecks(
        CERT_CHECK_IDS,
        "certification",
        {
          C2: { status: "passed", checked: 200, total: 500 },
          C3: { status: "passed", checked: 200, total: 500 },
          C5: {
            status: "passed",
            checked: 200,
            total: 500,
            not_checked_count: 3,
          },
          C8: { status: "not_checked", checked: null, total: null },
        },
        "passed",
      ),
    });

    axiosGet
      .mockResolvedValueOnce({ data: waitingPayload })
      .mockResolvedValueOnce({ data: passedPayload });

    renderSubmissionRoute("11111111-2222-3333-4444-555555555555", {
      pollIntervalMs: 30,
    });

    expect(
      await screen.findByTestId("submission-status-page"),
    ).toBeInTheDocument();
    expect(axiosGet).toHaveBeenCalledWith(
      "/simulate/api/hub/submissions/11111111-2222-3333-4444-555555555555/",
    );

    const overallSample = screen.getByTestId("submission-sample-size");
    expect(overallSample).toHaveTextContent("not measured");
    expect(overallSample.textContent).not.toMatch(/\b0\b/);

    for (const [id] of [...STATIC_CHECK_IDS, ...CERT_CHECK_IDS]) {
      const row = document.querySelector(`[data-check-id="${id}"]`);
      expect(row).not.toBeNull();
      expect(row).toHaveAttribute("data-check-status", "waiting");
      expect(within(row).getByText("Waiting")).toBeInTheDocument();
      const sampleEl = within(row).getByTestId(`check-sample-${id}`);
      expect(sampleEl).toHaveTextContent("not measured");
      expect(sampleEl.textContent).not.toMatch(/\b0\b/);
    }

    await waitFor(() => {
      expect(
        screen.getByTestId("submission-certification-status"),
      ).toHaveTextContent("Certified");
    });

    expect(screen.getByTestId("submission-sample-size")).toHaveTextContent(
      "200 of 500",
    );

    const s1Row = document.querySelector('[data-check-id="S1"]');
    expect(s1Row).toHaveAttribute("data-check-status", "passed");
    expect(within(s1Row).getByText("Passed")).toBeInTheDocument();
    // A passed check without a task sample shows only its verdict.
    expect(within(s1Row).queryByTestId("check-sample-S1")).toBeNull();

    const c2Row = document.querySelector('[data-check-id="C2"]');
    expect(c2Row).toHaveAttribute("data-check-status", "passed");
    expect(within(c2Row).getByTestId("check-sample-C2")).toHaveTextContent(
      "200 of 500 tasks checked",
    );

    const c5Row = document.querySelector('[data-check-id="C5"]');
    expect(within(c5Row).getByTestId("check-sample-C5")).toHaveTextContent(
      "200 of 500 tasks checked · 3 not checked",
    );

    const c8Row = document.querySelector('[data-check-id="C8"]');
    expect(c8Row).toHaveAttribute("data-check-status", "not_checked");
    expect(within(c8Row).getByText("Not checked")).toBeInTheDocument();
    expect(within(c8Row).getByTestId("check-sample-C8")).toHaveTextContent(
      "not measured",
    );

    const callCountAtCertified = axiosGet.mock.calls.length;
    await new Promise((resolve) => setTimeout(resolve, 90));
    expect(axiosGet.mock.calls.length).toBe(callCountAtCertified);
  });

  it("displays failure reason and fix on a rejected submission and stops polling", async () => {
    const rejectedPayload = makeSubmissionPayload({
      certification_status: "rejected",
      sample: { checked: 15, total: 15 },
      static_checks: buildChecks(STATIC_CHECK_IDS, "static", {}, "passed"),
      certification_checks: buildChecks(
        CERT_CHECK_IDS,
        "certification",
        {
          C1: { status: "passed" },
          C2: { status: "passed", checked: 15, total: 15 },
          C3: {
            status: "failed",
            code: "vacuous_nop",
            detail: "nop baseline scored 1.0 on 3 tasks",
            reason: "The nop baseline scored 1.0 on tasks task-01, task-02.",
            fix: "Ensure untouched and nop baselines do not score 1.0.",
            checked: 15,
            total: 15,
          },
          C4: { status: "not_checked" },
          C5: { status: "not_checked" },
          C6: { status: "not_checked" },
          C7: { status: "not_checked" },
          C8: { status: "not_checked" },
        },
        "not_checked",
      ),
      failure: {
        code: "vacuous_nop",
        reason: "The nop baseline scored 1.0 on tasks task-01, task-02.",
        fix: "Ensure untouched and nop baselines do not score 1.0.",
      },
    });

    axiosGet.mockResolvedValueOnce({ data: rejectedPayload });

    renderSubmissionRoute("11111111-2222-3333-4444-555555555555", {
      pollIntervalMs: 30,
    });

    const banner = await screen.findByTestId("submission-failure-banner");
    expect(
      screen.getByTestId("submission-certification-status"),
    ).toHaveTextContent("Rejected");
    expect(
      within(banner).getByTestId("submission-failure-reason"),
    ).toHaveTextContent(
      "The nop baseline scored 1.0 on tasks task-01, task-02.",
    );
    expect(
      within(banner).getByTestId("submission-failure-fix"),
    ).toHaveTextContent(
      "Ensure untouched and nop baselines do not score 1.0.",
    );

    const c3Row = document.querySelector('[data-check-id="C3"]');
    expect(c3Row).toHaveAttribute("data-check-status", "failed");
    expect(within(c3Row).getByText("Failed")).toBeInTheDocument();
    expect(within(c3Row).getByTestId("check-reason-C3")).toHaveTextContent(
      "The nop baseline scored 1.0 on tasks task-01, task-02.",
    );
    expect(within(c3Row).getByTestId("check-fix-C3")).toHaveTextContent(
      "Ensure untouched and nop baselines do not score 1.0.",
    );

    await new Promise((resolve) => setTimeout(resolve, 90));
    expect(axiosGet).toHaveBeenCalledTimes(1);
  });

  it("renders title, summary, reason, fix, and task text strictly as plain text without injecting HTML", async () => {
    const xssTitle = '<script>window.__xss=1</script>Support Env';
    const xssSummary = '<img src="x" onerror="window.__xss=2" />Task prompt';
    const xssReason = 'Leaked task text: <img src="x" onerror="alert(1)" />';
    const xssFix = 'Remove <script>evil()</script> from held-out task prompts.';

    axiosGet.mockResolvedValueOnce({
      data: makeSubmissionPayload({
        title: xssTitle,
        summary: xssSummary,
        certification_status: "rejected",
        static_checks: buildChecks(STATIC_CHECK_IDS, "static", {}, "passed"),
        certification_checks: buildChecks(
          CERT_CHECK_IDS,
          "certification",
          {
            C5: {
              status: "failed",
              code: "text_leak",
              detail: xssReason,
              reason: xssReason,
              fix: xssFix,
              checked: 10,
              total: 10,
            },
          },
          "passed",
        ),
        failure: {
          code: "text_leak",
          reason: xssReason,
          fix: xssFix,
        },
      }),
    });

    const { container } = renderSubmissionRoute();

    expect(await screen.findByText(xssTitle)).toBeInTheDocument();
    expect(screen.getByText(xssSummary)).toBeInTheDocument();
    expect(
      screen.getByTestId("submission-failure-reason"),
    ).toHaveTextContent(xssReason);
    expect(screen.getByTestId("submission-failure-fix")).toHaveTextContent(
      xssFix,
    );
    expect(screen.getByTestId("check-reason-C5")).toHaveTextContent(xssReason);
    expect(screen.getByTestId("check-fix-C5")).toHaveTextContent(xssFix);

    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("img")).toBeNull();
  });
});
