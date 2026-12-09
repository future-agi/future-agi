import type { ReactNode } from "react";
import { MemoryRouter } from "react-router-dom";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import { handleError } from "src/utils/queryErrorHandler";

import type { ConfigPlan, WorkspaceConfigState } from "../api";
import PlanDrawer from "../PlanDrawer";
import PromoteDrawer from "../PromoteDrawer";
import SettingsAsCodeSection from "../SettingsAsCodeSection";

const apiMocks = vi.hoisted(() => ({
  fetchWorkspaceConfigState: vi.fn(),
  fetchConfigPlans: vi.fn(),
  fetchConfigPlanDetail: vi.fn(),
  applyConfigPlan: vi.fn(),
  createPromotePlan: vi.fn(),
  createRollbackPlan: vi.fn(),
}));

const workspaceState = vi.hoisted(() => ({
  currentWorkspaceId: "ws-staging",
  currentWorkspaceName: "staging",
  currentWorkspaceDisplayName: "Staging",
  currentWorkspaceRole: "workspace_admin",
  wsLevel: 8,
}));

const authState = vi.hoisted(() => ({
  user: { id: "u-1", organization_role: "Owner", role: "Owner" },
}));

const workspacesData = vi.hoisted(() => ({
  data: [
    { id: "ws-staging", name: "staging", display_name: "Staging" },
    { id: "ws-prod", name: "production", display_name: "Production" },
  ],
}));

vi.mock("../api", () => apiMocks);

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspaceState,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => authState,
}));

vi.mock("src/api/workspaces/list", () => ({
  useWorkspacesList: () => ({ data: workspacesData.data }),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

const testTheme = createTheme({
  palette: {
    // @ts-expect-error custom DS palette tokens used in components
    status: {
      success: { bg: "#e8f5e9", fg: "#1b5e20", solid: "#2e7d32" },
      warning: { bg: "#fff8e1", fg: "#b45309", solid: "#d97706" },
      danger: { bg: "#ffebee", fg: "#b91c1c", solid: "#dc2626" },
      info: { bg: "#e3f2fd", fg: "#1d4ed8", solid: "#2563eb" },
      neutral: { bg: "#f3f4f6", fg: "#4b5563", solid: "#6b7280" },
    },
  },
});

function renderWithProviders(
  ui: ReactNode,
  initialEntries = ["/dashboard/settings/developer"],
  queryClient?: QueryClient,
) {
  const client =
    queryClient ??
    new QueryClient({
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={testTheme}>
        <MemoryRouter initialEntries={initialEntries}>{ui}</MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

function makePlan(overrides: Partial<ConfigPlan> = {}): ConfigPlan {
  return {
    id: "7f3a9c21-0000-4000-8000-000000000001",
    ref: "plan-7f3a9c21",
    workspace: { id: "ws-staging", name: "staging" },
    origin: "file",
    source_label: "futureagi.settings.yaml @ 3c9e1d2",
    source_workspace: null,
    source_plan_ref: null,
    status: "pending",
    summary: { add: 1, change: 1, remove: 0, adopt: 0 },
    has_irreversible: false,
    can_rollback: false,
    changes: [
      {
        kind: "prompts",
        key: "refund-policy",
        op: "add",
        summary: "New prompt (gpt-4o-mini)",
        object_id: null,
        base_hash: "absent",
        target_hash: "hash-a",
        before_spec: null,
        before_version_id: null,
        removed_at: null,
        reversible: true,
        undo_note: "Removes the prompt again",
        drift: false,
      },
      {
        kind: "prompts",
        key: "support-greeting",
        op: "change",
        summary: "New default version (system message changed)",
        object_id: "00000000-0000-4000-8000-000000000011",
        base_hash: "hash-old",
        target_hash: "hash-new",
        before_spec: null,
        before_version_id: "00000000-0000-4000-8000-000000000022",
        removed_at: null,
        reversible: true,
        undo_note: "Sets v1 back as the default; new version stays in history",
        drift: false,
      },
    ],
    results: [],
    is_stale: false,
    stale_items: [],
    created_by: { id: "u-1", name: "Priya N." },
    created_at: new Date().toISOString(),
    applied_by: null,
    applied_at: null,
    ...overrides,
  };
}

describe("PlanDrawer", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("renders a pending reversible plan without the irreversible checkbox and applies on click", async () => {
    const pending = makePlan();
    const applied = makePlan({
      status: "applied",
      applied_by: { id: "u-1", name: "Priya N." },
      applied_at: new Date().toISOString(),
      results: [
        {
          kind: "prompts",
          key: "refund-policy",
          status: "applied",
          error_code: null,
          message: null,
          object_id: "00000000-0000-4000-8000-000000000099",
          after_hash: "hash-a",
          new_version_id: null,
          removed_at: null,
        },
      ],
    });
    apiMocks.fetchConfigPlanDetail.mockResolvedValue(pending);
    apiMocks.applyConfigPlan.mockResolvedValue(applied);

    renderWithProviders(
      <PlanDrawer
        open
        workspaceId="ws-staging"
        planRef="plan-7f3a9c21"
        canApply
        onClose={vi.fn()}
      />,
    );

    expect(
      await screen.findByText("prompts/refund-policy"),
    ).toBeInTheDocument();
    expect(screen.getByText("prompts/support-greeting")).toBeInTheDocument();
    // Irreversible checkbox stays hidden in v1 when all changes are reversible.
    expect(
      screen.queryByText(/I understand one change is irreversible/i),
    ).not.toBeInTheDocument();

    const applyBtn = screen.getByRole("button", { name: "Apply to staging" });
    expect(applyBtn).toBeEnabled();
    fireEvent.click(applyBtn);

    await waitFor(() => {
      expect(apiMocks.applyConfigPlan).toHaveBeenCalledWith("plan-7f3a9c21", {
        acknowledge_irreversible: false,
      });
    });
    expect(await screen.findByText("Applied to staging.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Applied" })).toBeDisabled();
  });

  it("shows the stale banner and disables Apply when the plan is out of date", async () => {
    apiMocks.fetchConfigPlanDetail.mockResolvedValue(
      makePlan({
        is_stale: true,
        stale_items: [
          {
            kind: "prompts",
            key: "support-greeting",
            reason: "Changed in the workspace after this plan was created.",
          },
        ],
      }),
    );

    renderWithProviders(
      <PlanDrawer
        open
        workspaceId="ws-staging"
        planRef="plan-7f3a9c21"
        canApply
        onClose={vi.fn()}
      />,
    );

    expect(
      await screen.findByText(/Out of date · run fagi settings plan again/i),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Apply to staging" }),
    ).toBeDisabled();
  });

  it("shows the partial-apply banner and per-row statuses when apply stopped partway", async () => {
    apiMocks.fetchConfigPlanDetail.mockResolvedValue(
      makePlan({
        status: "partially_applied",
        results: [
          {
            kind: "prompts",
            key: "refund-policy",
            status: "applied",
            error_code: null,
            message: null,
            object_id: null,
            after_hash: "hash-a",
            new_version_id: null,
            removed_at: null,
          },
          {
            kind: "prompts",
            key: "support-greeting",
            status: "failed",
            error_code: "name_taken",
            message:
              "a prompt with this name was created while the plan applied",
            object_id: null,
            after_hash: null,
            new_version_id: null,
            removed_at: null,
          },
        ],
      }),
    );

    renderWithProviders(
      <PlanDrawer
        open
        workspaceId="ws-staging"
        planRef="plan-7f3a9c21"
        canApply
        onClose={vi.fn()}
      />,
    );

    expect(
      await screen.findByText(
        /1 of 2 applied · prompts\/support-greeting: a prompt with this name was created while the plan applied · plan again/i,
      ),
    ).toBeInTheDocument();
    expect(screen.getByText("Applied")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Apply to staging" }),
    ).toBeDisabled();
  });

  it("requires ticking the irreversible confirmation when has_irreversible is true", async () => {
    const plan = makePlan({
      has_irreversible: true,
      changes: [
        {
          ...makePlan().changes[0],
          op: "remove",
          reversible: false,
          undo_note: "Cannot be undone",
        },
      ],
    });
    apiMocks.fetchConfigPlanDetail.mockResolvedValue(plan);

    renderWithProviders(
      <PlanDrawer
        open
        workspaceId="ws-staging"
        planRef="plan-7f3a9c21"
        canApply
        onClose={vi.fn()}
      />,
    );

    const checkbox = await screen.findByRole("checkbox", {
      name: /I understand one change is irreversible/i,
    });
    const applyBtn = screen.getByRole("button", { name: "Apply to staging" });
    expect(applyBtn).toBeDisabled();

    fireEvent.click(checkbox);
    expect(applyBtn).toBeEnabled();
  });
});

describe("PromoteDrawer", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("gates promotion on typing the exact target workspace name", async () => {
    const promotePlan = makePlan({
      ref: "plan-99aabbcc",
      origin: "promote",
      workspace: { id: "ws-prod", name: "production" },
      source_workspace: { id: "ws-staging", name: "staging" },
      source_plan_ref: "plan-11223344",
      source_label: "from staging @ plan-11223344",
    });
    apiMocks.createPromotePlan.mockResolvedValue(promotePlan);
    apiMocks.applyConfigPlan.mockResolvedValue({
      ...promotePlan,
      status: "applied",
    });

    renderWithProviders(
      <PromoteDrawer
        open
        targetWorkspaceId="ws-prod"
        targetWorkspaceName="production"
        workspaces={workspacesData.data}
        canApply
        onClose={vi.fn()}
      />,
    );

    const select = screen.getByLabelText("Source workspace");
    expect(select).toHaveTextContent("Select source workspace");
    fireEvent.mouseDown(select);
    fireEvent.click(await screen.findByRole("option", { name: "staging" }));

    expect(
      await screen.findByText("prompts/refund-policy"),
    ).toBeInTheDocument();

    const promoteBtn = screen.getByRole("button", {
      name: "Promote to production",
    });
    expect(promoteBtn).toBeDisabled();

    const confirmInput = screen.getByPlaceholderText(
      'Type "production" to confirm',
    );
    fireEvent.change(confirmInput, { target: { value: "staging" } });
    expect(promoteBtn).toBeDisabled();

    fireEvent.change(confirmInput, { target: { value: "production" } });
    expect(promoteBtn).toBeEnabled();

    fireEvent.click(promoteBtn);
    await waitFor(() => {
      expect(apiMocks.applyConfigPlan).toHaveBeenCalledWith("plan-99aabbcc", {
        acknowledge_irreversible: false,
      });
    });
  });

  it("maps source_drifted API errors to plain prose without raw error codes", async () => {
    apiMocks.createPromotePlan.mockRejectedValue({
      response: {
        data: {
          code: "source_drifted",
          drifted_keys: ["prompts/support-greeting"],
        },
      },
    });

    renderWithProviders(
      <PromoteDrawer
        open
        targetWorkspaceId="ws-prod"
        targetWorkspaceName="production"
        workspaces={workspacesData.data}
        canApply
        onClose={vi.fn()}
      />,
    );

    fireEvent.mouseDown(screen.getByLabelText("Source workspace"));
    fireEvent.click(await screen.findByRole("option", { name: "staging" }));

    const alert = await screen.findByRole("alert");
    expect(alert.textContent).toContain("prompts/support-greeting");
    expect(alert.textContent).not.toContain("source_drifted");
  });

  it("marks createPromotePlan and applyConfigPlan as errorHandled so global mutation handler does not fire a duplicate error toast", async () => {
    const queryClient = new QueryClient({
      mutationCache: new MutationCache({
        onError: (error, variables, context, mutation) =>
          handleError(error, variables, context, mutation),
      }),
      defaultOptions: {
        queries: { retry: false },
        mutations: { retry: false },
      },
    });

    apiMocks.createPromotePlan.mockRejectedValueOnce({
      statusCode: 400,
      code: "source_drifted",
      result: "Source drifted",
      response: {
        data: {
          code: "source_drifted",
          drifted_keys: ["prompts/support-greeting"],
        },
      },
    });

    renderWithProviders(
      <PromoteDrawer
        open
        targetWorkspaceId="ws-prod"
        targetWorkspaceName="production"
        workspaces={[
          ...workspacesData.data,
          { id: "ws-dev", name: "dev", display_name: "Dev" },
        ]}
        canApply
        onClose={vi.fn()}
      />,
      ["/dashboard/settings/developer"],
      queryClient,
    );

    fireEvent.mouseDown(screen.getByLabelText("Source workspace"));
    fireEvent.click(await screen.findByRole("option", { name: "staging" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "prompts/support-greeting",
    );
    expect(enqueueSnackbar).not.toHaveBeenCalled();

    const pendingPromote = makePlan({
      ref: "plan-99aabbcc",
      origin: "promote",
      workspace: { id: "ws-prod", name: "production" },
      source_workspace: { id: "ws-dev", name: "dev" },
      source_plan_ref: "plan-11223344",
    });
    apiMocks.createPromotePlan.mockResolvedValueOnce(pendingPromote);
    apiMocks.applyConfigPlan.mockRejectedValueOnce({
      statusCode: 409,
      code: "plan_stale",
      result: "Plan is out of date",
      response: { data: { code: "plan_stale" } },
    });

    fireEvent.mouseDown(screen.getByLabelText("Source workspace"));
    fireEvent.click(await screen.findByRole("option", { name: "dev" }));
    expect(
      await screen.findByText("prompts/refund-policy"),
    ).toBeInTheDocument();

    fireEvent.change(
      screen.getByPlaceholderText('Type "production" to confirm'),
      { target: { value: "production" } },
    );
    fireEvent.click(
      screen.getByRole("button", { name: "Promote to production" }),
    );

    await waitFor(() => {
      expect(apiMocks.applyConfigPlan).toHaveBeenCalled();
    });
    expect(enqueueSnackbar).not.toHaveBeenCalled();

    const mutations = queryClient.getMutationCache().getAll();
    expect(mutations.length).toBeGreaterThanOrEqual(2);
    for (const mutation of mutations) {
      expect(mutation.options.meta).toEqual({ errorHandled: true });
    }
  });
});

describe("SettingsAsCodeSection", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    const state: WorkspaceConfigState = {
      workspace: { id: "ws-staging", name: "staging" },
      items: [
        {
          kind: "prompts",
          key: "support-greeting",
          object_id: "00000000-0000-4000-8000-000000000011",
          state: "drift",
          last_plan: "plan-7f3a9c21",
        },
      ],
      document: { version: 1, prompts: {} },
    };
    apiMocks.fetchWorkspaceConfigState.mockResolvedValue(state);
    apiMocks.fetchConfigPlans.mockImplementation(({ applied }) =>
      Promise.resolve({
        count: 1,
        results: applied
          ? [makePlan({ status: "applied", can_rollback: true })]
          : [makePlan({ status: "pending" })],
      }),
    );
    apiMocks.fetchConfigPlanDetail.mockResolvedValue(makePlan());
  });

  it("renders Vel v2 wording, managed drift state, history, and opens PlanDrawer via ?plan=", async () => {
    renderWithProviders(<SettingsAsCodeSection />, [
      "/dashboard/settings/developer?plan=plan-7f3a9c21",
    ]);

    expect(
      screen.getAllByText("Profile = workspace · never deploys your agent")
        .length,
    ).toBeGreaterThanOrEqual(1);
    expect(await screen.findByText("Drift")).toBeInTheDocument();
    // Deep link opened PlanDrawer automatically.
    expect(
      await screen.findByText("Plan plan-7f3a9c21 · profile staging"),
    ).toBeInTheDocument();
    // Close the deep-linked drawer so background table actions are accessible.
    fireEvent.click(screen.getByRole("button", { name: "Close" }));
    expect(
      await screen.findByRole("button", { name: "Roll back" }),
    ).toBeInTheDocument();
  });

  it("shows applied/total count, Partial badge, and Inspect alongside Roll back for partially applied plans, and omits zero summary counts", async () => {
    const partialPlan = makePlan({
      id: "00000000-0000-4000-8000-000000000099",
      ref: "plan-675ec446",
      status: "partially_applied",
      can_rollback: true,
      summary: { add: 2, change: 0, remove: 0, adopt: 0 },
      results: [
        {
          kind: "prompts",
          key: "refund-policy",
          status: "applied",
          error_code: null,
          message: null,
          object_id: null,
          after_hash: "hash-a",
          new_version_id: null,
          removed_at: null,
        },
        {
          kind: "prompts",
          key: "support-greeting",
          status: "failed",
          error_code: "name_taken",
          message: "conflict",
          object_id: null,
          after_hash: null,
          new_version_id: null,
          removed_at: null,
        },
      ],
    });
    apiMocks.fetchConfigPlans.mockImplementation(({ applied }) =>
      Promise.resolve({
        count: applied ? 1 : 0,
        results: applied ? [partialPlan] : [],
      }),
    );
    apiMocks.fetchConfigPlanDetail.mockResolvedValue(partialPlan);

    renderWithProviders(<SettingsAsCodeSection />, [
      "/dashboard/settings/developer",
    ]);

    expect(await screen.findByText("Partial")).toBeInTheDocument();
    expect(screen.getByText(/1 of 2 applied/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Inspect" })).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Roll back" }),
    ).toBeInTheDocument();

    // Open drawer and confirm zero counts (~0, −0) are omitted from the summary strip.
    fireEvent.click(screen.getByRole("button", { name: "Inspect" }));
    expect(await screen.findByText("+2")).toBeInTheDocument();
    expect(screen.queryByText("~0")).not.toBeInTheDocument();
    expect(screen.queryByText("−0")).not.toBeInTheDocument();
  });

  it("expands ChangeDiffTable rows to show before_spec details, undo note, and revision hashes", async () => {
    const detailedPlan = makePlan({
      changes: [
        {
          ...makePlan().changes[1],
          before_spec: {
            model: "gpt-4o-mini",
            messages: [{ role: "system", content: "Old refund rule." }],
          },
        },
      ],
    });
    apiMocks.fetchConfigPlanDetail.mockResolvedValue(detailedPlan);

    renderWithProviders(
      <PlanDrawer
        open
        workspaceId="ws-staging"
        planRef="plan-7f3a9c21"
        canApply
        onClose={vi.fn()}
      />,
    );

    const toggle = await screen.findByTestId(
      "diff-row-toggle-prompts/support-greeting",
    );
    expect(toggle).toHaveAttribute("aria-expanded", "false");
    fireEvent.click(toggle);

    const details = await screen.findByTestId(
      "diff-row-details-prompts/support-greeting",
    );
    expect(details).toHaveTextContent("gpt-4o-mini");
    expect(details).toHaveTextContent("Old refund rule.");
    expect(details).toHaveTextContent("hash-old → hash-new");
    expect(details).toHaveTextContent("Sets v1 back as the default");
  });

  it("reconciles post-promote receipt with server appliedPlans after rollback clears can_rollback", async () => {
    const appliedPromote = makePlan({
      ref: "plan-99aabbcc",
      origin: "promote",
      status: "applied",
      can_rollback: true,
      workspace: { id: "ws-staging", name: "staging" },
      source_workspace: { id: "ws-prod", name: "production" },
      source_plan_ref: "plan-11223344",
      summary: { add: 1, change: 0, remove: 0, adopt: 0 },
    });
    let rolledBack = false;
    apiMocks.fetchConfigPlans.mockImplementation(({ applied }) =>
      Promise.resolve({
        count: applied ? 1 : 0,
        results: applied
          ? [{ ...appliedPromote, can_rollback: !rolledBack }]
          : [],
      }),
    );

    const { unmount } = renderWithProviders(<SettingsAsCodeSection />, [
      "/dashboard/settings/developer",
    ]);

    const receipt = await screen.findByTestId("last-promote-receipt");
    expect(receipt).toHaveTextContent("Undo promote");
    unmount();

    rolledBack = true;
    renderWithProviders(<SettingsAsCodeSection />, [
      "/dashboard/settings/developer",
    ]);
    const updatedReceipt = await screen.findByTestId("last-promote-receipt");
    expect(updatedReceipt).toHaveTextContent("Last promoted from production");
    expect(updatedReceipt).not.toHaveTextContent("Undo promote");
  });

  it("uses clear example placeholders in CLI commands, shows persistent post-promote receipt, and explains disabled Promote when < 2 workspaces", async () => {
    const appliedPromote = makePlan({
      ref: "plan-99aabbcc",
      origin: "promote",
      status: "applied",
      can_rollback: true,
      workspace: { id: "ws-staging", name: "staging" },
      source_workspace: { id: "ws-prod", name: "production" },
      source_plan_ref: "plan-11223344",
      summary: { add: 1, change: 0, remove: 0, adopt: 0 },
    });
    apiMocks.fetchConfigPlans.mockImplementation(({ applied }) =>
      Promise.resolve({
        count: applied ? 1 : 0,
        results: applied ? [appliedPromote] : [],
      }),
    );

    renderWithProviders(<SettingsAsCodeSection />, [
      "/dashboard/settings/developer",
    ]);

    // Persistent post-promote receipt with rollback command.
    const receipt = await screen.findByTestId("last-promote-receipt");
    expect(receipt).toHaveTextContent("Last promoted from production");
    expect(receipt).toHaveTextContent("plan-99aabbcc");
    expect(receipt).toHaveTextContent(
      "fagi settings rollback --profile staging --plan plan-99aabbcc",
    );

    // CLI snippet uses clear example placeholders instead of hardcoded production / plan-7f3a9c21.
    const cliText = (
      await screen.findByText(/--from <source-workspace> --to staging/)
    ).textContent;
    expect(cliText).toContain("--plan <plan-id>");
    expect(cliText).not.toContain("plan-7f3a9c21");
    expect(cliText).not.toContain("--to production");

    // Inline explanation when org has fewer than 2 workspaces.
    const prevWorkspaces = workspacesData.data;
    workspacesData.data = [
      { id: "ws-staging", name: "staging", display_name: "Staging" },
    ];
    try {
      renderWithProviders(<SettingsAsCodeSection />, [
        "/dashboard/settings/developer",
      ]);
      expect(
        await screen.findByTestId("promote-disabled-hint"),
      ).toHaveTextContent(/Create another workspace to promote/i);
    } finally {
      workspacesData.data = prevWorkspaces;
    }
  });
});
