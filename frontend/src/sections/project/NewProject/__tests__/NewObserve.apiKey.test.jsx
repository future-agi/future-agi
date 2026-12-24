import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { Events } from "src/utils/Mixpanel/EventNames";

const mocks = vi.hoisted(() => ({
  orgRole: "Owner",
  wsRole: null,
  trackEvent: vi.fn(),
  navigate: vi.fn(),
  get: vi.fn(),
}));

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mocks.navigate,
}));

vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationRole: mocks.orgRole }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceRole: mocks.wsRole }),
}));

vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: mocks.trackEvent,
  handleOnDocsClicked: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { get: mocks.get },
  endpoints: {
    project: { getCodeBlockTracer: "/tracer/project/project_sdk_code/" },
  },
}));

vi.mock("src/sections/keys/view/CreateApiKey", () => ({
  default: ({ open, source }) =>
    open ? <div data-testid="create-api-key-dialog">{source}</div> : null,
}));

vi.mock("../ObserveInstuments", () => ({
  default: () => <div data-testid="observe-instruments" />,
}));

const { default: NewObserve } = await import("../NewObserve");

describe("NewObserve API key creation guidance", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.orgRole = "Owner";
    mocks.wsRole = null;
    mocks.get.mockResolvedValue({
      data: {
        result: {
          installation_guide: { Python: "pip install traceai" },
          keys: { Python: "FI_API_KEY=YOUR_FI_API_KEY" },
          project_add_code: { Python: "register()" },
        },
      },
    });
  });

  it("shows Create API key CTA for org owners and opens dialog with observe_step source", async () => {
    render(<NewObserve />);

    const createBtn = await screen.findByRole("button", {
      name: "Create API key",
    });
    fireEvent.click(createBtn);

    expect(mocks.trackEvent).toHaveBeenCalledWith(
      Events.onboardingStartHereClicked,
      { surface: "observe_step", action: "create_key" },
    );
    expect(screen.getByTestId("create-api-key-dialog")).toHaveTextContent(
      "observe_step",
    );
  });

  it("shows admin guidance instead of Create API key button for members", async () => {
    mocks.orgRole = "Member";
    render(<NewObserve />);

    expect(
      await screen.findByText(
        "Ask an organization admin to create an API key for you.",
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Create API key" }),
    ).not.toBeInTheDocument();
  });

  it("hides API key buttons and member guidance when showApiKeyActions is false", async () => {
    const { unmount } = render(<NewObserve showApiKeyActions={false} />);

    expect(await screen.findByText("Load API keys")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Create API key" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Manage keys" }),
    ).not.toBeInTheDocument();

    unmount();

    mocks.orgRole = "Member";
    render(<NewObserve showApiKeyActions={false} />);

    expect(await screen.findByText("Load API keys")).toBeInTheDocument();
    expect(
      screen.queryByText(
        "Ask an organization admin to create an API key for you.",
      ),
    ).not.toBeInTheDocument();
  });
});
