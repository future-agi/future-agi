/* eslint-disable react/prop-types */
import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { getNextStepLabel, menuesConstant } from "../constant";

const mockAuthState = { user: { organization_role: "Owner" } };
const mockWorkspaceState = { currentWorkspaceRole: "workspace_admin" };
const mockTrackPostHog = vi.fn();
const mockGetCodeBlock = vi.fn();

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => mockAuthState,
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => mockWorkspaceState,
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    currentOrganizationRole: mockAuthState.user?.organization_role,
  }),
}));

vi.mock("src/utils/PostHog/posthog", () => ({
  trackPostHogEvent: (...args) => mockTrackPostHog(...args),
}));

vi.mock("src/utils/Mixpanel", () => ({
  handleOnDocsClicked: vi.fn(),
  trackEvent: vi.fn(),
  Events: { apikeys: "api_keys_copied" },
}));

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => mockGetCodeBlock(...args) },
  endpoints: {
    project: { getCodeBlockTracer: "/tracer/project/project_sdk_code/" },
  },
}));

vi.mock("src/sections/keys/view/CreateApiKey", () => ({
  default: ({ open, onClose, source }) =>
    open ? (
      <div data-testid="create-api-key-dialog" data-source={source}>
        <button type="button" onClick={onClose}>
          Close dialog
        </button>
      </div>
    ) : null,
}));

vi.mock("../setup-steps/InitialSetupOptions/VideoContent", () => ({
  default: () => <div data-testid="video-content" />,
}));

vi.mock("../GetStartedDemoVideo", () => ({
  default: () => null,
}));

vi.mock("src/sections/project/NewProject/ObserveInstuments", () => ({
  default: () => null,
}));

vi.mock("src/sections/project/NewProject/InstructionCodeCopy", () => ({
  default: ({ text, onCopy }) => (
    <button type="button" onClick={onCopy}>
      {text}
    </button>
  ),
}));

import SetupObsabilityInApplication, {
  OBSERVE_POLL_INTERVAL_MS,
  OBSERVE_POLL_MAX_DURATION_MS,
} from "../setup-steps/InitialSetupOptions/SetupObsabilityInApplication";
import NewObserve from "src/sections/project/NewProject/NewObserve";

const theme = createTheme({
  palette: {
    background: { neutral: "#f5f5f5" },
    status: {
      success: { bg: "#ecfdf5", fg: "#15803d", border: "#86efac" },
    },
  },
});

const renderWithProviders = (ui) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <ThemeProvider theme={theme}>
      <MemoryRouter>
        <QueryClientProvider client={client}>{ui}</QueryClientProvider>
      </MemoryRouter>
    </ThemeProvider>,
  );
};

describe("getNextStepLabel & step order", () => {
  it("lists Connect your app first and Add model provider keys fifth", () => {
    expect(menuesConstant.menusList.map((m) => m.label)).toEqual([
      "SetupObsabilityInApplication",
      "createFirstDataset",
      "createFirstEvaluation",
      "RunFirstExperiment",
      "addKeys",
      "inviteTeamMembers",
    ]);
    expect(menuesConstant.menusList[0].title).toBe("Connect your app");
    expect(menuesConstant.menusList[4].title).toBe("Add model provider keys");
  });

  it("derives the next step in menusList order and returns completed at the end", () => {
    expect(getNextStepLabel("SetupObsabilityInApplication")).toBe(
      "createFirstDataset",
    );
    expect(getNextStepLabel("createFirstDataset")).toBe(
      "createFirstEvaluation",
    );
    expect(getNextStepLabel("createFirstEvaluation")).toBe(
      "RunFirstExperiment",
    );
    expect(getNextStepLabel("RunFirstExperiment")).toBe("addKeys");
    expect(getNextStepLabel("addKeys")).toBe("inviteTeamMembers");
    expect(getNextStepLabel("inviteTeamMembers")).toBe("completed");
  });
});

describe("SetupObsabilityInApplication (Connect your app)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockAuthState.user = { organization_role: "Owner" };
    mockWorkspaceState.currentWorkspaceRole = "workspace_admin";
    mockGetCodeBlock.mockResolvedValue({
      data: {
        result: {
          installation_guide: { Python: "pip install fi", TypeScript: "npm i fi" },
          keys: { Python: "YOUR_FI_API_KEY", TypeScript: "YOUR_FI_API_KEY" },
          tracer: { Python: "register()", TypeScript: "register()" },
        },
      },
    });
    Object.defineProperty(document, "hidden", {
      configurable: true,
      value: false,
    });
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("opens CreateApiKey inline for Owner/Admin and hides it for Member", () => {
    renderWithProviders(
      <SetupObsabilityInApplication setCurrentLabel={vi.fn()} />,
    );

    const createBtn = screen.getByRole("button", { name: "Create API key" });
    fireEvent.click(createBtn);
    expect(screen.getByTestId("create-api-key-dialog")).toHaveAttribute(
      "data-source",
      "get_started",
    );
    expect(mockTrackPostHog).toHaveBeenCalledWith("get_started_cta_clicked", {
      step: "observe",
      cta: "create_api_key",
    });

    fireEvent.click(screen.getByRole("button", { name: "Close dialog" }));
    expect(screen.queryByTestId("create-api-key-dialog")).toBeNull();
  });

  it("renders Create API key button for org Member with workspace_admin role", () => {
    mockAuthState.user = { organization_role: "Member" };
    mockWorkspaceState.currentWorkspaceRole = "workspace_admin";

    renderWithProviders(
      <SetupObsabilityInApplication setCurrentLabel={vi.fn()} />,
    );

    expect(
      screen.getByRole("button", { name: "Create API key" }),
    ).toBeInTheDocument();
    expect(screen.queryByText("Ask an admin for an API key.")).toBeNull();
  });

  it("shows ask-an-admin copy instead of Create API key button for Member", () => {
    mockAuthState.user = { organization_role: "Member" };
    mockWorkspaceState.currentWorkspaceRole = "member";

    renderWithProviders(
      <SetupObsabilityInApplication setCurrentLabel={vi.fn()} />,
    );

    expect(screen.queryByRole("button", { name: "Create API key" })).toBeNull();
    expect(
      screen.getByText("Ask an admin for an API key."),
    ).toBeInTheDocument();
  });

  it("renders only one Create API key CTA for Owner and one ask-admin notice for Member after NewObserve loads", async () => {
    const { unmount } = renderWithProviders(
      <SetupObsabilityInApplication setCurrentLabel={vi.fn()} />,
    );

    expect(await screen.findByText("pip install fi")).toBeInTheDocument();
    expect(
      screen.getAllByRole("button", { name: "Create API key" }),
    ).toHaveLength(1);
    expect(screen.queryByRole("button", { name: "Manage keys" })).toBeNull();
    expect(
      screen.queryByText(
        "Ask an organization admin to create an API key for you.",
      ),
    ).toBeNull();

    unmount();

    mockAuthState.user = { organization_role: "Member" };
    mockWorkspaceState.currentWorkspaceRole = "member";
    renderWithProviders(
      <SetupObsabilityInApplication setCurrentLabel={vi.fn()} />,
    );

    expect(await screen.findByText("pip install fi")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Create API key" })).toBeNull();
    expect(screen.queryByRole("button", { name: "Manage keys" })).toBeNull();
    expect(screen.getAllByText("Ask an admin for an API key.")).toHaveLength(1);
    expect(
      screen.queryByText(
        "Ask an organization admin to create an API key for you.",
      ),
    ).toBeNull();
  });

  it("polls first-checks every 10s and stops when tab hidden, after 10 min, or when observe completes", () => {
    vi.useFakeTimers();
    const refetchChecks = vi.fn();

    const { rerender } = renderWithProviders(
      <SetupObsabilityInApplication
        setCurrentLabel={vi.fn()}
        observeCompleted={false}
        refetchChecks={refetchChecks}
      />,
    );

    act(() => {
      vi.advanceTimersByTime(OBSERVE_POLL_INTERVAL_MS * 2);
    });
    expect(refetchChecks).toHaveBeenCalledTimes(2);

    // Pause while document is hidden
    Object.defineProperty(document, "hidden", {
      configurable: true,
      value: true,
    });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
      vi.advanceTimersByTime(OBSERVE_POLL_INTERVAL_MS * 3);
    });
    expect(refetchChecks).toHaveBeenCalledTimes(2);

    // Resume and verify it stops at 10 minutes
    Object.defineProperty(document, "hidden", {
      configurable: true,
      value: false,
    });
    act(() => {
      document.dispatchEvent(new Event("visibilitychange"));
      vi.advanceTimersByTime(OBSERVE_POLL_MAX_DURATION_MS + OBSERVE_POLL_INTERVAL_MS);
    });
    const callsAtCap = refetchChecks.mock.calls.length;
    act(() => {
      vi.advanceTimersByTime(OBSERVE_POLL_INTERVAL_MS * 5);
    });
    expect(refetchChecks).toHaveBeenCalledTimes(callsAtCap);

    // Completed state shows First trace received and View your trace
    rerender(
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <QueryClientProvider client={new QueryClient()}>
            <SetupObsabilityInApplication
              setCurrentLabel={vi.fn()}
              observeCompleted={true}
              refetchChecks={refetchChecks}
            />
          </QueryClientProvider>
        </MemoryRouter>
      </ThemeProvider>,
    );
    expect(screen.getByText("First trace received")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "View your trace" }),
    ).toBeInTheDocument();
  });
});

describe("NewObserve opt-in placeholder hint", () => {
  beforeEach(() => {
    mockGetCodeBlock.mockResolvedValue({
      data: {
        result: {
          installation_guide: { Python: "pip install fi", TypeScript: "npm i fi" },
          keys: { Python: "YOUR_FI_API_KEY", TypeScript: "YOUR_FI_API_KEY" },
          tracer: { Python: "register()", TypeScript: "register()" },
        },
      },
    });
  });

  it("omits placeholder hint by default and shows it when showPlaceholderHint is true", async () => {
    const { rerender } = renderWithProviders(<NewObserve />);
    expect(await screen.findByText("pip install fi")).toBeInTheDocument();
    expect(
      screen.queryByText(/Replace YOUR_FI_API_KEY and YOUR_FI_SECRET_KEY/i),
    ).toBeNull();

    rerender(
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <QueryClientProvider client={new QueryClient()}>
            <NewObserve showPlaceholderHint />
          </QueryClientProvider>
        </MemoryRouter>
      </ThemeProvider>,
    );
    expect(
      await screen.findByText(
        /Replace YOUR_FI_API_KEY and YOUR_FI_SECRET_KEY/i,
      ),
    ).toBeInTheDocument();
  });
});
