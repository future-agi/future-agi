import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import CssBaseline from "@mui/material/CssBaseline";
import {
  fireEvent,
  render as rtlRender,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { render as baseRender } from "src/utils/test-utils";
import { palette } from "src/theme/palette";
import { paths } from "src/routes/paths";
import { CATALOGUE_SOURCE_KIND } from "../../catalogue/catalogueParams";

const axiosGet = vi.hoisted(() => vi.fn());
const axiosPost = vi.hoisted(() => vi.fn());
const enqueueSnackbar = vi.hoisted(() => vi.fn());
const authRoleState = vi.hoisted(() => ({ role: "Member" }));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => enqueueSnackbar(...args),
}));

vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: authRoleState.role }),
}));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => axiosGet(...args),
    post: (...args) => axiosPost(...args),
  },
}));

vi.mock("../../buildDrawer/starts/ReadyEnvironmentPanel", () => ({
  default: ({ item }) => (
    <div data-testid="ready-panel-stub">
      {`${item.world.name} on ${item.initialTab}`}
    </div>
  ),
}));

const {
  ENV_HUB_COMMUNITY_MODERATION_ACTION,
  ENV_HUB_ENTRY_STATUS,
  ENV_HUB_MODERATION_CATEGORY,
  ENV_HUB_MODERATION_CATEGORY_OPTIONS,
  ENV_HUB_REVIEW_DECISION,
  ENV_HUB_REVIEW_STATUS,
  moderateEnvHubCommunityEntry,
  reportEnvHubEntry,
  reviewEnvHubSubmission,
} = await import("src/api/env-hub/moderation");
const { default: SubmissionStatusPage } = await import(
  "../SubmissionStatusPage"
);
const { default: ModerateDialog } = await import("../ModerateDialog");
const { default: ReportDialog } = await import("../ReportDialog");
const { default: EnvironmentCatalogueView } = await import(
  "../../catalogue/EnvironmentCatalogueView"
);

const testTheme = createTheme({
  palette: palette("light"),
  spacing: (factor) => `${0.25 * factor}rem`,
});

const SUBMISSION_ID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee";

const makeCommunitySubmission = (overrides = {}) => ({
  id: SUBMISSION_ID,
  ref: "@community-lab/billing-bench",
  handle: "community-lab",
  name: "billing-bench",
  title: "Billing Bench",
  summary: "Community benchmark for subscription billing workflows.",
  version: "1.0.0",
  visibility: "public",
  entry_status: ENV_HUB_ENTRY_STATUS.LISTED,
  packaging_kind: "python_wheel",
  runtime_kind: "python",
  certification_status: "certified",
  certified_at: "2026-12-22T12:00:00Z",
  published_at: null,
  yanked_at: null,
  yanked_reason: "",
  created_at: "2026-12-22T11:30:00Z",
  review_status: ENV_HUB_REVIEW_STATUS.PENDING,
  reviewed_at: null,
  review_note: "",
  can_review: true,
  can_moderate: true,
  moderation_category: "",
  license_spdx: "Apache-2.0",
  license_notice: "Distributed under Apache-2.0 with dataset attribution.",
  data_licenses: [
    {
      scope: "data",
      spdx: "CC-BY-4.0",
      holder: "Community Lab",
      source_url: "https://example.org/datasets/billing-bench",
      attribution: "Adapted from Community Lab billing fixtures.",
    },
  ],
  answer_exposure: "withheld",
  parent_version_id: null,
  digests: {
    package_digest: "sha256:pkg1111111111111111",
    archive_sha256: "sha256:arc1111111111111111",
    environment_digest: "sha256:env1111111111111111",
    suite_digest: "sha256:suite1111111111111111",
    public_suite_digest: "sha256:pubsuite1111111111111111",
  },
  sample: { checked: 25, total: 25 },
  static_checks: [
    {
      id: "S1",
      group: "static",
      label: "Archive size limits",
      status: "passed",
      code: "",
      detail: "",
      reason: null,
      fix: null,
      checked: null,
      total: null,
      not_checked_count: null,
    },
  ],
  certification_checks: [
    {
      id: "C1",
      group: "certification",
      label: "Schema and tools",
      status: "passed",
      code: "",
      detail: "",
      reason: null,
      fix: null,
      checked: 25,
      total: 25,
      not_checked_count: null,
    },
  ],
  checks: [],
  failure: null,
  stripped_files: [],
  warnings: [],
  features: {
    private_registry: true,
    community_hub: true,
  },
  ...overrides,
});

const COMMUNITY_CATALOGUE_ENTRY = {
  id: "rel-community-billing",
  entry_key: "hub:community-lab/billing-bench",
  name: "Billing Bench",
  tagline: "Community benchmark for subscription billing workflows.",
  description: "Community benchmark for subscription billing workflows.",
  source_kind: CATALOGUE_SOURCE_KIND.COMMUNITY,
  source_label: "Community",
  source_host: "Community Lab",
  source_url: null,
  agent_type: "chat",
  agent_type_label: "Chat",
  task_type: "transactions_billing",
  task_type_label: "Transactions & billing",
  category: "saas",
  category_label: "SaaS",
  license_spdx: "Apache-2.0",
  license_notice: "Distributed under Apache-2.0.",
  support_status: "ready_to_run",
  support_label: "Ready to run",
  support_note: "",
  can_run: false,
  tasks_count: 25,
  splits: ["train", "test"],
  split_counts: { train: 15, test: 10 },
  rl_access: "rl_ready",
  rl_access_label: "RL ready",
  release_version: "1.0.0",
  release_status: "locked",
  release_status_label: "Locked release",
  usage_count: 12,
  interest_count: 0,
  user_requested: false,
  is_user_added: false,
  system: false,
  created_at: "2026-12-22T12:00:00Z",
  release: null,
  hub_ref: "@community-lab/billing-bench",
  hub_handle: "community-lab",
  hub_name: "billing-bench",
  hub_version: "1.0.0",
  can_fork: true,
  can_report: true,
  can_moderate: true,
};

const renderSubmissionRoute = (submissionId = SUBMISSION_ID, props = {}) => {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });

  return rtlRender(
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

const renderDialog = (ui) => {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });

  return rtlRender(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={testTheme}>
        <CssBaseline />
        {ui}
      </ThemeProvider>
    </QueryClientProvider>,
  );
};

const renderCatalogue = (
  route = "/dashboard/simulate/environments/templates",
) => {
  window.history.pushState({}, "", route);
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });

  return baseRender(
    <QueryClientProvider client={queryClient}>
      <EnvironmentCatalogueView onBack={vi.fn()} />
    </QueryClientProvider>,
  );
};

const selectMuiOption = (combobox, optionText) => {
  fireEvent.mouseDown(combobox);
  const listbox = screen.getByRole("listbox");
  fireEvent.click(within(listbox).getByRole("option", { name: optionText }));
};

describe("PF-33 Moderation API client, maintainer UI, and report dialog", () => {
  beforeEach(() => {
    authRoleState.role = "Member";
    axiosGet.mockReset();
    axiosPost.mockReset();
    enqueueSnackbar.mockReset();
  });

  afterEach(() => {
    vi.clearAllMocks();
  });

  it("exports frozen moderation enums and calls review, moderate, and report endpoints with exact contracts", async () => {
    expect(Object.isFrozen(ENV_HUB_REVIEW_STATUS)).toBe(true);
    expect(Object.isFrozen(ENV_HUB_REVIEW_DECISION)).toBe(true);
    expect(Object.isFrozen(ENV_HUB_COMMUNITY_MODERATION_ACTION)).toBe(true);
    expect(Object.isFrozen(ENV_HUB_MODERATION_CATEGORY)).toBe(true);
    expect(Object.isFrozen(ENV_HUB_MODERATION_CATEGORY_OPTIONS)).toBe(true);
    expect(ENV_HUB_MODERATION_CATEGORY_OPTIONS.map((item) => item.value)).toEqual([
      "security issue",
      "licence issue",
      "breaks Hub rules",
      "publisher's request",
    ]);

    axiosPost.mockResolvedValue({ data: { ok: true } });

    await reviewEnvHubSubmission({
      submissionId: SUBMISSION_ID,
      decision: ENV_HUB_REVIEW_DECISION.APPROVE,
      note: "  Looks good.  ",
    });
    expect(axiosPost).toHaveBeenCalledWith(
      `/simulate/api/hub/submissions/${SUBMISSION_ID}/review/`,
      { decision: "approve", note: "Looks good." },
    );

    await moderateEnvHubCommunityEntry({
      handle: "@community-lab",
      name: "billing-bench",
      action: ENV_HUB_COMMUNITY_MODERATION_ACTION.QUARANTINE,
      category: ENV_HUB_MODERATION_CATEGORY.SECURITY_ISSUE,
      note: "  Internal note  ",
    });
    expect(axiosPost).toHaveBeenCalledWith(
      "/simulate/api/hub/environments/community-lab/billing-bench/moderate/",
      {
        action: "quarantine",
        category: "security issue",
        note: "Internal note",
      },
    );

    await reportEnvHubEntry({
      handle: "@community-lab",
      name: "billing-bench",
      category: ENV_HUB_MODERATION_CATEGORY.BREAKS_HUB_RULES,
      note: "Contains disallowed content.",
    });
    expect(axiosPost).toHaveBeenCalledWith(
      "/simulate/api/hub/environments/community-lab/billing-bench/moderate/",
      {
        action: "report",
        category: "breaks Hub rules",
        note: "Contains disallowed content.",
      },
    );
  });

  it("hides review panel and maintainer moderation controls when features.community_hub is false", async () => {
    axiosGet.mockResolvedValueOnce({
      data: makeCommunitySubmission({
        can_review: true,
        can_moderate: true,
        features: { private_registry: true, community_hub: false },
      }),
    });

    renderSubmissionRoute();

    expect(
      await screen.findByTestId("submission-status-page"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("maintainer-review-panel")).toBeNull();
    expect(screen.queryByTestId("submission-moderation-section")).toBeNull();
    expect(screen.queryByTestId("review-approve-button")).toBeNull();
    expect(screen.queryByTestId("review-reject-button")).toBeNull();
    expect(screen.queryByTestId("submission-quarantine-button")).toBeNull();
    expect(screen.queryByTestId("submission-remove-button")).toBeNull();
  });

  it("hides review panel and moderation controls for non-maintainers even when community_hub is true", async () => {
    axiosGet.mockResolvedValueOnce({
      data: makeCommunitySubmission({
        can_review: false,
        can_moderate: false,
        review_note: "Private maintainer note should not show",
      }),
    });

    renderSubmissionRoute();

    expect(
      await screen.findByTestId("submission-status-page"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("maintainer-review-panel")).toBeNull();
    expect(screen.queryByTestId("submission-moderation-section")).toBeNull();
    expect(
      screen.queryByText("Private maintainer note should not show"),
    ).toBeNull();
  });

  it("Flow B12: renders checks and Licences & attribution with safe https link and plain text, and lets a maintainer approve a certified submission", async () => {
    const initialSubmission = makeCommunitySubmission({
      license_notice: "<script>window.__xss=1</script>Apache notice",
      data_licenses: [
        {
          scope: "data",
          spdx: "CC-BY-4.0",
          holder: "Community Lab",
          source_url: "https://example.org/datasets/billing-bench",
          attribution: "Adapted from Community Lab.",
        },
        {
          scope: "data",
          spdx: "MIT",
          holder: "Unsafe Source",
          source_url: ["javascript", "alert(1)"].join(":"),
          attribution: "Untrusted link should not be clickable.",
        },
      ],
    });
    const approvedSubmission = makeCommunitySubmission({
      review_status: ENV_HUB_REVIEW_STATUS.APPROVED,
      reviewed_at: "2026-12-22T12:15:00Z",
      published_at: "2026-12-22T12:15:00Z",
      review_note: "Checked licences and sandbox checks.",
    });

    axiosGet
      .mockResolvedValueOnce({ data: initialSubmission })
      .mockResolvedValueOnce({ data: approvedSubmission });
    axiosPost.mockResolvedValueOnce({
      data: {
        id: SUBMISSION_ID,
        ref: "@community-lab/billing-bench",
        handle: "community-lab",
        name: "billing-bench",
        version: "1.0.0",
        decision: "approve",
        review_status: "approved",
        reviewed_at: "2026-12-22T12:15:00Z",
        review_note: "Checked licences and sandbox checks.",
        published_at: "2026-12-22T12:15:00Z",
        entry_status: "listed",
      },
    });

    const { container } = renderSubmissionRoute();

    const licencesSection = await screen.findByTestId(
      "submission-licences-section",
    );
    expect(licencesSection).toHaveTextContent("Apache-2.0");
    expect(licencesSection).toHaveTextContent(
      "<script>window.__xss=1</script>Apache notice",
    );
    expect(licencesSection).toHaveTextContent(
      "Held-out answers are only on the platform",
    );
    expect(licencesSection).toHaveTextContent("Community Lab");
    expect(licencesSection).toHaveTextContent("CC-BY-4.0");
    expect(licencesSection).toHaveTextContent("Adapted from Community Lab.");

    const safeLink = within(licencesSection).getByRole("link", {
      name: /https:\/\/example\.org\/datasets\/billing-bench/,
    });
    expect(safeLink).toHaveAttribute(
      "href",
      "https://example.org/datasets/billing-bench",
    );
    expect(safeLink).toHaveAttribute("rel", "nofollow ugc noopener");
    expect(
      within(licencesSection).queryByRole("link", { name: /javascript:/ }),
    ).toBeNull();
    expect(container.querySelector("script")).toBeNull();

    const reviewPanel = screen.getByTestId("maintainer-review-panel");
    expect(
      within(reviewPanel).getByTestId("review-status-badge"),
    ).toHaveTextContent("Pending review");

    fireEvent.change(within(reviewPanel).getByTestId("review-note-input"), {
      target: { value: "Checked licences and sandbox checks." },
    });
    fireEvent.click(within(reviewPanel).getByTestId("review-approve-button"));

    await waitFor(() => {
      expect(axiosPost).toHaveBeenCalledWith(
        `/simulate/api/hub/submissions/${SUBMISSION_ID}/review/`,
        {
          decision: "approve",
          note: "Checked licences and sandbox checks.",
        },
      );
    });

    await waitFor(() => {
      expect(
        within(screen.getByTestId("maintainer-review-panel")).getByTestId(
          "review-status-badge",
        ),
      ).toHaveTextContent("Approved");
    });
  });

  it("Flow B12: blocks reject when note is empty or whitespace and submits reject once a note is provided", async () => {
    const initialSubmission = makeCommunitySubmission();
    const rejectedSubmission = makeCommunitySubmission({
      review_status: ENV_HUB_REVIEW_STATUS.REJECTED,
      reviewed_at: "2026-12-22T12:20:00Z",
      review_note: "Missing data licence attribution URL.",
    });

    axiosGet
      .mockResolvedValueOnce({ data: initialSubmission })
      .mockResolvedValueOnce({ data: rejectedSubmission });
    axiosPost.mockResolvedValueOnce({
      data: {
        id: SUBMISSION_ID,
        ref: "@community-lab/billing-bench",
        handle: "community-lab",
        name: "billing-bench",
        version: "1.0.0",
        decision: "reject",
        review_status: "rejected",
        reviewed_at: "2026-12-22T12:20:00Z",
        review_note: "Missing data licence attribution URL.",
        published_at: null,
        entry_status: "listed",
      },
    });

    renderSubmissionRoute();

    const reviewPanel = await screen.findByTestId("maintainer-review-panel");
    fireEvent.click(within(reviewPanel).getByTestId("review-reject-button"));
    expect(axiosPost).not.toHaveBeenCalled();
    expect(reviewPanel).toHaveTextContent(
      /review note is required when rejecting/i,
    );

    fireEvent.change(within(reviewPanel).getByTestId("review-note-input"), {
      target: { value: "   " },
    });
    fireEvent.click(within(reviewPanel).getByTestId("review-reject-button"));
    expect(axiosPost).not.toHaveBeenCalled();

    fireEvent.change(within(reviewPanel).getByTestId("review-note-input"), {
      target: { value: "Missing data licence attribution URL." },
    });
    fireEvent.click(within(reviewPanel).getByTestId("review-reject-button"));

    await waitFor(() => {
      expect(axiosPost).toHaveBeenCalledWith(
        `/simulate/api/hub/submissions/${SUBMISSION_ID}/review/`,
        {
          decision: "reject",
          note: "Missing data licence attribution URL.",
        },
      );
    });

    await waitFor(() => {
      expect(
        within(screen.getByTestId("maintainer-review-panel")).getByTestId(
          "review-status-badge",
        ),
      ).toHaveTextContent("Rejected");
    });
    expect(screen.getByTestId("review-recorded-note")).toHaveTextContent(
      "Missing data licence attribution URL.",
    );
    // A rejection is confirmed in red, matching the Rejected badge, not in green.
    expect(screen.getByTestId("review-action-success").className).toMatch(
      /MuiAlert-\w*Error/,
    );
  });

  it("shows neutral Not public badge and zero moderation actions for a pending community submission", async () => {
    axiosGet.mockResolvedValueOnce({
      data: makeCommunitySubmission({
        review_status: ENV_HUB_REVIEW_STATUS.PENDING,
        published_at: null,
        entry_status: ENV_HUB_ENTRY_STATUS.LISTED,
      }),
    });

    renderSubmissionRoute();

    const moderationSection = await screen.findByTestId(
      "submission-moderation-section",
    );
    const entryStatusBadge = within(moderationSection).getByTestId(
      "submission-entry-status-badge",
    );
    expect(entryStatusBadge).toHaveTextContent("Not public");
    expect(entryStatusBadge).toHaveAttribute("data-status-role", "neutral");
    expect(entryStatusBadge).not.toHaveTextContent("Listed");
    expect(
      within(moderationSection).getByTestId(
        "submission-moderation-not-public-note",
      ),
    ).toHaveTextContent(
      "This submission is not publicly listed yet. Moderation actions become available after approval.",
    );
    expect(
      within(moderationSection).queryByTestId("submission-quarantine-button"),
    ).toBeNull();
    expect(
      within(moderationSection).queryByTestId("submission-restore-button"),
    ).toBeNull();
    expect(
      within(moderationSection).queryByTestId("submission-remove-button"),
    ).toBeNull();
    expect(screen.queryByTestId("moderate-dialog")).toBeNull();
  });

  it("shows neutral Not public badge and zero moderation actions for a rejected community submission", async () => {
    axiosGet.mockResolvedValueOnce({
      data: makeCommunitySubmission({
        review_status: ENV_HUB_REVIEW_STATUS.REJECTED,
        published_at: null,
        entry_status: ENV_HUB_ENTRY_STATUS.LISTED,
        reviewed_at: "2026-12-22T12:20:00Z",
        review_note: "Missing data licence attribution URL.",
      }),
    });

    renderSubmissionRoute();

    const moderationSection = await screen.findByTestId(
      "submission-moderation-section",
    );
    const entryStatusBadge = within(moderationSection).getByTestId(
      "submission-entry-status-badge",
    );
    expect(entryStatusBadge).toHaveTextContent("Not public");
    expect(entryStatusBadge).toHaveAttribute("data-status-role", "neutral");
    expect(
      within(moderationSection).getByTestId(
        "submission-moderation-not-public-note",
      ),
    ).toHaveTextContent(
      "This submission was rejected and is not publicly listed.",
    );
    expect(
      within(moderationSection).queryByTestId("submission-quarantine-button"),
    ).toBeNull();
    expect(
      within(moderationSection).queryByTestId("submission-restore-button"),
    ).toBeNull();
    expect(
      within(moderationSection).queryByTestId("submission-remove-button"),
    ).toBeNull();
    expect(screen.queryByTestId("moderate-dialog")).toBeNull();
  });

  it("shows neutral Not public badge and never defaults to Listed when entry_status is missing on an unpublished submission", async () => {
    axiosGet.mockResolvedValueOnce({
      data: makeCommunitySubmission({
        review_status: ENV_HUB_REVIEW_STATUS.NONE,
        published_at: null,
        entry_status: undefined,
      }),
    });

    renderSubmissionRoute();

    const moderationSection = await screen.findByTestId(
      "submission-moderation-section",
    );
    const entryStatusBadge = within(moderationSection).getByTestId(
      "submission-entry-status-badge",
    );
    expect(entryStatusBadge).toHaveTextContent("Not public");
    expect(entryStatusBadge).toHaveAttribute("data-status-role", "neutral");
    expect(entryStatusBadge).not.toHaveTextContent("Listed");
    expect(
      within(moderationSection).queryByTestId("submission-quarantine-button"),
    ).toBeNull();
    expect(
      within(moderationSection).queryByTestId("submission-restore-button"),
    ).toBeNull();
    expect(
      within(moderationSection).queryByTestId("submission-remove-button"),
    ).toBeNull();
    expect(screen.queryByTestId("moderate-dialog")).toBeNull();
  });

  it("transitions Entry moderation from Not public with no actions to Listed with Quarantine and Remove after approving a pending submission", async () => {
    const pendingSubmission = makeCommunitySubmission({
      review_status: ENV_HUB_REVIEW_STATUS.PENDING,
      published_at: null,
      entry_status: ENV_HUB_ENTRY_STATUS.LISTED,
    });
    const approvedSubmission = makeCommunitySubmission({
      review_status: ENV_HUB_REVIEW_STATUS.APPROVED,
      reviewed_at: "2026-12-22T12:15:00Z",
      published_at: "2026-12-22T12:15:00Z",
      entry_status: ENV_HUB_ENTRY_STATUS.LISTED,
    });

    axiosGet
      .mockResolvedValueOnce({ data: pendingSubmission })
      .mockResolvedValueOnce({ data: approvedSubmission });
    axiosPost.mockResolvedValueOnce({
      data: {
        id: SUBMISSION_ID,
        ref: "@community-lab/billing-bench",
        handle: "community-lab",
        name: "billing-bench",
        version: "1.0.0",
        decision: "approve",
        review_status: "approved",
        reviewed_at: "2026-12-22T12:15:00Z",
        review_note: "",
        published_at: "2026-12-22T12:15:00Z",
        entry_status: "listed",
      },
    });

    renderSubmissionRoute();

    const moderationSection = await screen.findByTestId(
      "submission-moderation-section",
    );
    expect(
      within(moderationSection).getByTestId("submission-entry-status-badge"),
    ).toHaveTextContent("Not public");
    expect(
      within(moderationSection).getByTestId("submission-entry-status-badge"),
    ).toHaveAttribute("data-status-role", "neutral");
    expect(
      within(moderationSection).queryByTestId("submission-quarantine-button"),
    ).toBeNull();
    expect(
      within(moderationSection).queryByTestId("submission-restore-button"),
    ).toBeNull();
    expect(
      within(moderationSection).queryByTestId("submission-remove-button"),
    ).toBeNull();

    fireEvent.click(screen.getByTestId("review-approve-button"));

    await waitFor(() => {
      const updatedSection = screen.getByTestId(
        "submission-moderation-section",
      );
      const badge = within(updatedSection).getByTestId(
        "submission-entry-status-badge",
      );
      expect(badge).toHaveTextContent("Listed");
      expect(badge).toHaveAttribute("data-status-role", "success");
    });

    const updatedSection = screen.getByTestId("submission-moderation-section");
    expect(
      within(updatedSection).getByTestId("submission-quarantine-button"),
    ).toBeInTheDocument();
    expect(
      within(updatedSection).getByTestId("submission-remove-button"),
    ).toBeInTheDocument();
    expect(
      within(updatedSection).queryByTestId("submission-restore-button"),
    ).toBeNull();
    expect(
      within(updatedSection).queryByTestId(
        "submission-moderation-not-public-note",
      ),
    ).toBeNull();
  });

  it("Flow B13: Remove requires category, non-empty note, and completing the second confirmation step before calling API, and shows public category only in notice", async () => {
    const privateNote = "Confidential DMCA ticket #9912 — never show publicly";
    const listedSubmission = makeCommunitySubmission({
      review_status: ENV_HUB_REVIEW_STATUS.APPROVED,
      published_at: "2026-12-22T12:15:00Z",
    });
    const removedSubmission = makeCommunitySubmission({
      review_status: ENV_HUB_REVIEW_STATUS.APPROVED,
      published_at: "2026-12-22T12:15:00Z",
      entry_status: ENV_HUB_ENTRY_STATUS.REMOVED,
      moderation_category: ENV_HUB_MODERATION_CATEGORY.LICENCE_ISSUE,
      moderation_note: privateNote,
    });

    axiosGet
      .mockResolvedValueOnce({ data: listedSubmission })
      .mockResolvedValueOnce({ data: removedSubmission });
    axiosPost.mockResolvedValueOnce({
      data: {
        action: "remove",
        ref: "@community-lab/billing-bench",
        handle: "community-lab",
        name: "billing-bench",
        status: "removed",
        version: null,
        yanked_at: null,
        yanked_reason: "",
        latest_version: "1.0.0",
        category: "licence issue",
        blocked_digests: ["sha256:pkg1111111111111111"],
      },
    });

    renderSubmissionRoute();

    fireEvent.click(await screen.findByTestId("submission-remove-button"));

    const dialog = await screen.findByTestId("moderate-dialog");
    expect(dialog).toHaveTextContent(
      "The category is shown publicly on notices; the note is private and never shown publicly.",
    );

    // Clicking continue without category or note is blocked.
    fireEvent.click(within(dialog).getByTestId("moderate-continue-button"));
    expect(axiosPost).not.toHaveBeenCalled();
    expect(dialog).toHaveTextContent(/select a public category/i);

    selectMuiOption(
      within(dialog).getByTestId("moderate-category-select"),
      "Licence issue",
    );
    fireEvent.click(within(dialog).getByTestId("moderate-continue-button"));
    expect(axiosPost).not.toHaveBeenCalled();
    expect(dialog).toHaveTextContent(/note is required to remove/i);

    fireEvent.change(within(dialog).getByTestId("moderate-note-input"), {
      target: { value: privateNote },
    });
    fireEvent.click(within(dialog).getByTestId("moderate-continue-button"));

    // Step 2 confirmation shown; API still NOT called yet.
    expect(axiosPost).not.toHaveBeenCalled();
    const confirmSummary = await within(dialog).findByTestId(
      "moderate-remove-confirm-summary",
    );
    expect(confirmSummary).toHaveTextContent(/blocklist/i);
    expect(confirmSummary).toHaveTextContent("licence issue");

    // Back preserves category and note.
    fireEvent.click(within(dialog).getByTestId("moderate-back-button"));
    expect(within(dialog).getByTestId("moderate-note-input")).toHaveValue(
      privateNote,
    );

    // Advance again and confirm removal.
    fireEvent.click(within(dialog).getByTestId("moderate-continue-button"));
    fireEvent.click(
      await within(dialog).findByTestId("moderate-confirm-remove-button"),
    );

    await waitFor(() => {
      expect(axiosPost).toHaveBeenCalledWith(
        "/simulate/api/hub/environments/community-lab/billing-bench/moderate/",
        {
          action: "remove",
          category: "licence issue",
          note: privateNote,
        },
      );
    });

    const noticeBanner = await screen.findByTestId(
      "submission-moderation-notice",
    );
    expect(noticeBanner).toHaveTextContent("licence issue");
    expect(noticeBanner).not.toHaveTextContent(privateNote);
    expect(screen.queryByText(privateNote)).toBeNull();
    // Moderation state leads the header; the certificate badge is muted.
    expect(
      screen.getByTestId("submission-header-moderation-status"),
    ).toHaveTextContent("Removed");
    expect(
      screen.getByTestId("submission-certification-status"),
    ).toHaveAttribute("data-status-role", "neutral");
  });

  it("Flow B15: quarantines a listed entry showing public category only in notice, then restores it back to listed", async () => {
    const privateQuarantineNote = "Internal security escalation #4421";
    const listedSubmission = makeCommunitySubmission({
      review_status: ENV_HUB_REVIEW_STATUS.APPROVED,
      published_at: "2026-12-22T12:15:00Z",
    });
    const quarantinedSubmission = makeCommunitySubmission({
      review_status: ENV_HUB_REVIEW_STATUS.APPROVED,
      published_at: "2026-12-22T12:15:00Z",
      entry_status: ENV_HUB_ENTRY_STATUS.QUARANTINED,
      moderation_category: ENV_HUB_MODERATION_CATEGORY.SECURITY_ISSUE,
      moderation_note: privateQuarantineNote,
    });

    axiosGet
      .mockResolvedValueOnce({ data: listedSubmission })
      .mockResolvedValueOnce({ data: quarantinedSubmission })
      .mockResolvedValueOnce({ data: listedSubmission });
    axiosPost
      .mockResolvedValueOnce({
        data: {
          action: "quarantine",
          ref: "@community-lab/billing-bench",
          handle: "community-lab",
          name: "billing-bench",
          status: "quarantined",
          version: null,
          yanked_at: null,
          yanked_reason: "",
          latest_version: "1.0.0",
          category: "security issue",
        },
      })
      .mockResolvedValueOnce({
        data: {
          action: "restore",
          ref: "@community-lab/billing-bench",
          handle: "community-lab",
          name: "billing-bench",
          status: "listed",
          version: null,
          yanked_at: null,
          yanked_reason: "",
          latest_version: "1.0.0",
        },
      });

    renderSubmissionRoute();

    fireEvent.click(await screen.findByTestId("submission-quarantine-button"));
    const quarantineDialog = await screen.findByTestId("moderate-dialog");
    selectMuiOption(
      within(quarantineDialog).getByTestId("moderate-category-select"),
      "Security issue",
    );
    fireEvent.change(
      within(quarantineDialog).getByTestId("moderate-note-input"),
      {
        target: { value: privateQuarantineNote },
      },
    );
    fireEvent.click(
      within(quarantineDialog).getByTestId("moderate-submit-button"),
    );

    await waitFor(() => {
      expect(axiosPost).toHaveBeenCalledWith(
        "/simulate/api/hub/environments/community-lab/billing-bench/moderate/",
        {
          action: "quarantine",
          category: "security issue",
          note: privateQuarantineNote,
        },
      );
    });

    const noticeBanner = await screen.findByTestId(
      "submission-moderation-notice",
    );
    expect(noticeBanner).toHaveTextContent("security issue");
    expect(noticeBanner).not.toHaveTextContent(privateQuarantineNote);

    fireEvent.click(screen.getByTestId("submission-restore-button"));
    const restoreDialog = await screen.findByTestId("moderate-dialog");
    fireEvent.change(within(restoreDialog).getByTestId("moderate-note-input"), {
      target: { value: "Verified clean after audit." },
    });
    fireEvent.click(
      within(restoreDialog).getByTestId("moderate-submit-button"),
    );

    await waitFor(() => {
      expect(axiosPost).toHaveBeenCalledWith(
        "/simulate/api/hub/environments/community-lab/billing-bench/moderate/",
        {
          action: "restore",
          note: "Verified clean after audit.",
        },
      );
    });

    await waitFor(() => {
      expect(screen.queryByTestId("submission-moderation-notice")).toBeNull();
    });
  });

  it("ModerateDialog displays API error without closing on failure", async () => {
    const onClose = vi.fn();
    axiosPost.mockRejectedValueOnce({
      statusCode: 409,
      detail: "Entry is already quarantined.",
    });

    renderDialog(
      <ModerateDialog
        open
        onClose={onClose}
        handle="community-lab"
        name="billing-bench"
        entryStatus={ENV_HUB_ENTRY_STATUS.LISTED}
        initialAction={ENV_HUB_COMMUNITY_MODERATION_ACTION.QUARANTINE}
      />,
    );

    const dialog = screen.getByTestId("moderate-dialog");
    selectMuiOption(
      within(dialog).getByTestId("moderate-category-select"),
      "Security issue",
    );
    fireEvent.click(within(dialog).getByTestId("moderate-submit-button"));

    expect(await within(dialog).findByTestId("moderate-error")).toHaveTextContent(
      "Entry is already quarantined.",
    );
    expect(onClose).not.toHaveBeenCalled();
  });

  it("ReportDialog requires category, submits report action, renders success confirmation, and surfaces rate-limit errors", async () => {
    axiosPost
      .mockRejectedValueOnce({
        statusCode: 429,
        detail: "Request was throttled. Expected available in 60 seconds.",
      })
      .mockResolvedValueOnce({
        data: {
          action: "report",
          ref: "@community-lab/billing-bench",
          handle: "community-lab",
          name: "billing-bench",
          status: "listed",
          version: null,
          yanked_at: null,
          yanked_reason: "",
          latest_version: "1.0.0",
          category: "security issue",
        },
      });

    renderDialog(
      <ReportDialog
        open
        onClose={vi.fn()}
        handle="community-lab"
        name="billing-bench"
        entryRef="@community-lab/billing-bench"
        title="Billing Bench"
      />,
    );

    const dialog = screen.getByTestId("report-dialog");
    fireEvent.click(within(dialog).getByTestId("report-submit-button"));
    expect(axiosPost).not.toHaveBeenCalled();
    expect(dialog).toHaveTextContent(/select a category/i);

    selectMuiOption(
      within(dialog).getByTestId("report-category-select"),
      "Security issue",
    );
    fireEvent.change(within(dialog).getByTestId("report-note-input"), {
      target: { value: "Suspicious outbound host reference." },
    });
    fireEvent.click(within(dialog).getByTestId("report-submit-button"));

    expect(await within(dialog).findByTestId("report-error")).toHaveTextContent(
      "Request was throttled. Expected available in 60 seconds.",
    );

    fireEvent.click(within(dialog).getByTestId("report-submit-button"));

    await waitFor(() => {
      expect(axiosPost).toHaveBeenLastCalledWith(
        "/simulate/api/hub/environments/community-lab/billing-bench/moderate/",
        {
          action: "report",
          category: "security issue",
          note: "Suspicious outbound host reference.",
        },
      );
    });
    expect(
      await within(dialog).findByTestId("report-success"),
    ).toBeInTheDocument();
  });

  it("CatalogueEntryDrawer shows Report (even for Viewer) and Moderate when community_hub is ON, hides both when flag OFF, and refetches catalogue after moderation", async () => {
    authRoleState.role = "Viewer";
    let entries = [COMMUNITY_CATALOGUE_ENTRY];

    axiosGet.mockImplementation((url) => {
      if (url.includes("/simulate/api/harness-releases/catalogue/")) {
        return Promise.resolve({
          data: {
            results: entries,
            total: entries.length,
            filtered_total: entries.length,
            facets: {
              source: [
                {
                  value: "community",
                  label: "Community",
                  count: entries.length,
                },
              ],
            },
            features: {
              private_registry: true,
              community_hub: true,
            },
          },
        });
      }
      return Promise.resolve({ data: {} });
    });

    axiosPost.mockImplementation((url, payload) => {
      if (url.endsWith("/moderate/") && payload.action === "report") {
        return Promise.resolve({
          data: {
            action: "report",
            ref: "@community-lab/billing-bench",
            handle: "community-lab",
            name: "billing-bench",
            status: "listed",
            version: null,
            yanked_at: null,
            yanked_reason: "",
            latest_version: "1.0.0",
            category: payload.category,
          },
        });
      }
      if (url.endsWith("/moderate/") && payload.action === "quarantine") {
        entries = [];
        return Promise.resolve({
          data: {
            action: "quarantine",
            ref: "@community-lab/billing-bench",
            handle: "community-lab",
            name: "billing-bench",
            status: "quarantined",
            version: null,
            yanked_at: null,
            yanked_reason: "",
            latest_version: "1.0.0",
            category: payload.category,
          },
        });
      }
      return Promise.resolve({ data: {} });
    });

    const firstRender = renderCatalogue();

    fireEvent.click(
      await screen.findByRole("button", { name: "Open Billing Bench" }),
    );

    const drawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });

    const reportButton = within(drawer).getByTestId("report-open-button");
    expect(reportButton).toBeEnabled();
    fireEvent.click(reportButton);

    const reportDialog = await screen.findByTestId("report-dialog");
    selectMuiOption(
      within(reportDialog).getByTestId("report-category-select"),
      "Breaks Hub rules",
    );
    fireEvent.click(within(reportDialog).getByTestId("report-submit-button"));
    expect(
      await within(reportDialog).findByTestId("report-success"),
    ).toBeInTheDocument();
    fireEvent.click(within(reportDialog).getByTestId("report-done-button"));

    // Maintainer quarantines from drawer; private note must not appear in catalogue banner.
    const privateNote = "Internal moderator triage note #7788";
    fireEvent.click(within(drawer).getByTestId("moderate-open-button"));
    const moderateDialog = await screen.findByTestId("moderate-dialog");
    selectMuiOption(
      within(moderateDialog).getByTestId("moderate-category-select"),
      "Security issue",
    );
    fireEvent.change(
      within(moderateDialog).getByTestId("moderate-note-input"),
      {
        target: { value: privateNote },
      },
    );
    fireEvent.click(
      within(moderateDialog).getByTestId("moderate-submit-button"),
    );

    const banner = await screen.findByTestId("catalogue-moderated-banner");
    expect(banner).toHaveTextContent("@community-lab/billing-bench");
    expect(banner).toHaveTextContent("security issue");
    expect(banner).not.toHaveTextContent(privateNote);
    await waitFor(() => {
      expect(
        document.querySelector('[data-catalogue-surface="entry-drawer"]'),
      ).toBeNull();
    });

    firstRender.unmount();

    // Flag OFF: zero Report or Moderate buttons in CatalogueEntryDrawer.
    entries = [COMMUNITY_CATALOGUE_ENTRY];
    axiosGet.mockImplementation((url) => {
      if (url.includes("/simulate/api/harness-releases/catalogue/")) {
        return Promise.resolve({
          data: {
            results: entries,
            total: entries.length,
            filtered_total: entries.length,
            facets: {
              source: [{ value: "community", label: "Community", count: 1 }],
            },
            features: {
              private_registry: true,
              community_hub: false,
            },
          },
        });
      }
      return Promise.resolve({ data: {} });
    });

    renderCatalogue();
    fireEvent.click(
      await screen.findByRole("button", { name: "Open Billing Bench" }),
    );
    const flagOffDrawer = await waitFor(() => {
      const node = document.querySelector(
        '[data-catalogue-surface="entry-drawer"]',
      );
      expect(node).not.toBeNull();
      return node;
    });
    expect(within(flagOffDrawer).queryByTestId("report-open-button")).toBeNull();
    expect(
      within(flagOffDrawer).queryByTestId("moderate-open-button"),
    ).toBeNull();
    expect(screen.queryByTestId("report-dialog")).toBeNull();
    expect(screen.queryByTestId("moderate-dialog")).toBeNull();
  });
});
