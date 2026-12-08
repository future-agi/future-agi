import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  renderWithRouter,
  screen,
  within,
} from "src/utils/test-utils";
import { GITHUB_INSTALL_OUTCOMES } from "src/sections/settings/integrations/constants";
import GitHubConnectFlow from "../GitHubConnectFlow";

const mockConnect = vi.fn();
const mockStartScan = vi.fn();
const installWindow = vi.hoisted(() => ({
  status: "idle",
  error: null,
  open: () => {},
  focus: () => {},
  dismiss: () => {},
}));
const githubState = vi.hoisted(() => ({
  data: null,
  connections: null,
  isLoading: false,
  isError: false,
  refetch: () => {},
}));
const mockSourceRepositories = vi.hoisted(() => vi.fn());
const mockSourceBranches = vi.hoisted(() => vi.fn());
const scanState = vi.hoisted(() => ({
  data: null,
  isError: false,
  error: null,
  refetch: () => {},
}));

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => vi.fn() };
});

vi.mock("src/api/integrations", () => ({
  useGitHubConnection: () => ({ ...githubState }),
  useGitHubConnections: () => ({
    ...githubState,
    data:
      githubState.connections !== null
        ? githubState.connections
        : githubState.data
          ? [githubState.data]
          : [],
  }),
  useSourceRepositories: (...args) => mockSourceRepositories(...args),
  useSourceBranches: (...args) => mockSourceBranches(...args),
}));

vi.mock("src/api/agents/agentConnect", () => ({
  useStartScan: () => ({ mutate: mockStartScan, isPending: false }),
  useAgentScan: () => ({ ...scanState }),
  useConnectAgent: () => ({ mutate: mockConnect, isPending: false }),
}));

const checkState = vi.hoisted(() => ({
  ready: true,
  status: "idle",
  result: undefined,
  error: null,
  run: vi.fn(),
  reset: vi.fn(),
}));

vi.mock("../useConnectPreflight", () => ({ default: () => checkState }));

vi.mock("src/sections/settings/integrations/useGitHubInstallWindow", () => ({
  default: () => ({ ...installWindow }),
}));

vi.mock("src/hooks/use-debounce", () => ({ useDebounce: (value) => value }));

const mockProjects = vi.hoisted(() => ({ current: [] }));
vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects: () => Promise.resolve(mockProjects.current),
}));

vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "Member" }),
}));

const DRAFT_KEY = "agents.connect.github.draft";
const SCANNED = {
  kind: "github",
  repository: "acme/one",
  visibility: "public",
};
const TWO_AGENTS = {
  status: "found",
  commitSha: null,
  agents: [
    { name: "x", subfolder: "", entry: "x.py", envNames: ["X_KEY"] },
    { name: "y", subfolder: "", entry: "y.py", envNames: ["Y_KEY"] },
  ],
};

const startAt = (draft, props = {}) => {
  sessionStorage.setItem(DRAFT_KEY, JSON.stringify(draft));
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  renderWithRouter(
    <QueryClientProvider client={client}>
      <GitHubConnectFlow {...props} />
    </QueryClientProvider>,
  );
};

const pick = (name) =>
  fireEvent.click(
    within(screen.getByTestId(`found-agent-${name}`)).getByRole("radio"),
  );

const next = () =>
  fireEvent.click(screen.getByRole("button", { name: /^Continue/ }));

const continueButton = () => screen.getByRole("button", { name: /^Continue/ });

const back = () =>
  fireEvent.click(screen.getByRole("button", { name: /^Back/ }));

const connectBody = () => {
  fireEvent.click(screen.getByRole("button", { name: /^Connect agent/ }));
  return mockConnect.mock.calls[0][0];
};

beforeEach(() => {
  sessionStorage.clear();
  checkState.ready = true;
  checkState.run.mockReset();
  mockConnect.mockReset();
  mockStartScan.mockReset();
  mockProjects.current = [];
  scanState.data = null;
  installWindow.status = "idle";
  installWindow.error = null;
  installWindow.open = vi.fn();
  installWindow.focus = vi.fn();
  githubState.data = null;
  githubState.connections = null;
  githubState.isError = false;
  githubState.refetch = vi.fn();
  mockSourceRepositories.mockReset();
  mockSourceRepositories.mockReturnValue({ data: [], isFetching: false });
  mockSourceBranches.mockReset();
  mockSourceBranches.mockReturnValue({ data: [], isFetching: false });
});

describe("GitHubConnectFlow", () => {
  it("lists the agents under the link as soon as it is given, then continues", () => {
    startAt({ mode: "link", link: "acme/one", stage: "pick" });

    expect(mockStartScan).toHaveBeenCalledTimes(1);
    const [scanned, callbacks] = mockStartScan.mock.calls[0];
    expect(scanned).toEqual(SCANNED);
    expect(screen.queryByRole("button", { name: "Find agents" })).toBeNull();

    scanState.data = TWO_AGENTS;
    act(() => callbacks.onSuccess({ id: "scan-1" }));

    expect(
      screen.getByPlaceholderText("https://github.com/owner/repo"),
    ).toHaveValue("acme/one");
    expect(continueButton()).toBeDisabled();
    pick("x");
    expect(continueButton()).toBeEnabled();
    next();
    expect(
      screen.getByRole("button", { name: /^Connect agent/ }),
    ).toBeInTheDocument();
  });

  it("drops a scan of a repository that was changed while it ran", () => {
    startAt({ mode: "link", link: "acme/one", stage: "pick" });
    const [scanned, callbacks] = mockStartScan.mock.calls[0];
    expect(scanned.repository).toBe("acme/one");

    const linkBox = screen.getByPlaceholderText(
      "https://github.com/owner/repo",
    );
    fireEvent.change(linkBox, { target: { value: "acme/two" } });
    fireEvent.blur(linkBox);
    expect(mockStartScan.mock.calls[1][0].repository).toBe("acme/two");
    scanState.data = TWO_AGENTS;
    act(() => callbacks.onSuccess({ id: "scan-1" }));

    expect(screen.queryByTestId("found-agent-x")).toBeNull();
    expect(continueButton()).toBeDisabled();
  });

  it("waits for Enter, a paste or leaving the field before reading a typed link", () => {
    startAt({ mode: "link", link: "", stage: "pick" });
    const linkBox = screen.getByPlaceholderText(
      "https://github.com/owner/repo",
    );
    const branchBox = screen.getByPlaceholderText("Default branch");

    fireEvent.change(linkBox, { target: { value: "openai/agen" } });
    fireEvent.change(linkBox, { target: { value: "openai/agents-sdk" } });
    expect(mockStartScan).not.toHaveBeenCalled();

    fireEvent.keyDown(linkBox, { key: "Enter" });
    expect(mockStartScan).toHaveBeenCalledTimes(1);
    expect(mockStartScan.mock.calls[0][0].repository).toBe("openai/agents-sdk");

    fireEvent.change(branchBox, { target: { value: "rel" } });
    expect(mockStartScan).toHaveBeenCalledTimes(1);
    fireEvent.blur(branchBox);
    expect(mockStartScan).toHaveBeenCalledTimes(2);
    expect(mockStartScan.mock.calls[1][0].ref).toBe("rel");

    fireEvent.paste(linkBox);
    fireEvent.change(linkBox, { target: { value: "acme/one" } });
    expect(mockStartScan).toHaveBeenCalledTimes(3);
    expect(mockStartScan.mock.calls[2][0]).toEqual({ ...SCANNED, ref: "rel" });
  });

  it("says why the scan couldn't start and tries it again", () => {
    startAt({ mode: "link", link: "acme/one", stage: "pick" });
    act(() =>
      mockStartScan.mock.calls[0][1].onError({
        response: { data: { detail: "GitHub is limiting requests." } },
      }),
    );

    expect(screen.getByTestId("scan-start-error")).toHaveTextContent(
      "GitHub is limiting requests.",
    );
    expect(continueButton()).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
    expect(mockStartScan).toHaveBeenCalledTimes(2);
  });

  it("drops the read error once the link is cleared or changed", () => {
    startAt({ mode: "link", link: "acme/one", stage: "pick" });
    act(() =>
      mockStartScan.mock.calls[0][1].onError({
        response: { data: { detail: "GitHub is limiting requests." } },
      }),
    );
    expect(screen.getByTestId("scan-start-error")).toBeInTheDocument();

    const linkBox = screen.getByPlaceholderText(
      "https://github.com/owner/repo",
    );
    fireEvent.change(linkBox, { target: { value: "" } });
    expect(screen.queryByTestId("scan-start-error")).toBeNull();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();

    fireEvent.change(linkBox, { target: { value: "acme/two" } });
    expect(screen.queryByTestId("scan-start-error")).toBeNull();
    fireEvent.blur(linkBox);
    expect(mockStartScan).toHaveBeenCalledTimes(2);
    expect(mockStartScan.mock.calls[1][0].repository).toBe("acme/two");
  });

  it("opens a saved scan without scanning again", () => {
    scanState.data = TWO_AGENTS;
    startAt({
      mode: "link",
      link: "acme/one",
      stage: "agents",
      scanId: "scan-1",
      scanSource: SCANNED,
    });

    expect(mockStartScan).not.toHaveBeenCalled();
    expect(screen.getByTestId("found-agent-x")).toBeInTheDocument();
  });

  it("scans again when the link no longer matches the saved scan", () => {
    scanState.data = TWO_AGENTS;
    startAt({
      mode: "link",
      link: "acme/two",
      stage: "pick",
      scanId: "scan-1",
      scanSource: SCANNED,
    });

    expect(mockStartScan.mock.calls[0][0].repository).toBe("acme/two");
    expect(screen.queryByTestId("found-agent-x")).toBeNull();
  });

  it("installs the GitHub App in its own window, staying on this page", () => {
    renderWithRouter(<GitHubConnectFlow />);

    fireEvent.click(screen.getByRole("button", { name: "Install GitHub App" }));

    expect(installWindow.open).toHaveBeenCalledTimes(1);
  });

  it("says when the GitHub window is open, blocked or closed early", () => {
    installWindow.status = "waiting";
    const { unmount } = renderWithRouter(<GitHubConnectFlow />);
    expect(screen.getByText(/Finish in the GitHub window/)).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Install GitHub App" }),
    ).toBeDisabled();
    unmount();

    installWindow.status = "blocked";
    const blocked = renderWithRouter(<GitHubConnectFlow />);
    expect(screen.getByText(/blocked the GitHub window/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(installWindow.open).toHaveBeenCalledTimes(1);
    blocked.unmount();

    installWindow.status = "checking";
    const checking = renderWithRouter(<GitHubConnectFlow />);
    expect(
      screen.getByText("Checking the GitHub connection…"),
    ).toBeInTheDocument();
    checking.unmount();

    installWindow.status = "closed";
    renderWithRouter(<GitHubConnectFlow />);
    expect(screen.getByText(/isn't connected yet/)).toBeInTheDocument();
    expect(screen.queryByText(/Nothing changed/)).toBeNull();
    expect(
      screen.getByRole("button", { name: "Try again" }),
    ).toBeInTheDocument();
  });

  it("says GitHub is connected when the window closed after the install finished", () => {
    const view = renderWithRouter(<GitHubConnectFlow />);
    fireEvent.click(screen.getByRole("button", { name: "Install GitHub App" }));

    githubState.data = { id: "conn-1", status: "active", display_name: "acme" };
    installWindow.status = "closed";
    view.rerender(<GitHubConnectFlow />);

    expect(
      screen.getByText(GITHUB_INSTALL_OUTCOMES.connected.text),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Try again" })).toBeNull();
  });

  it("says added repositories show when the window closes on a connected account", () => {
    githubState.data = { id: "conn-1", status: "active", display_name: "acme" };
    const view = renderWithRouter(<GitHubConnectFlow />);
    fireEvent.click(
      screen.getByText("Missing a repository or an account? Add it on GitHub"),
    );

    installWindow.status = "closed";
    view.rerender(<GitHubConnectFlow />);

    expect(
      screen.getByText(/Repositories you added there show in the list/),
    ).toBeInTheDocument();
  });

  it("shows why the install failed", () => {
    installWindow.status = "error";
    installWindow.error =
      "This GitHub installation was started by another user.";
    renderWithRouter(<GitHubConnectFlow />);

    expect(
      screen.getByText("This GitHub installation was started by another user."),
    ).toBeInTheDocument();
  });

  it("offers to check the GitHub connection again when it couldn't", () => {
    githubState.isError = true;
    renderWithRouter(<GitHubConnectFlow />);

    fireEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(githubState.refetch).toHaveBeenCalledTimes(1);
  });

  it("connects the repository that was scanned", () => {
    scanState.data = TWO_AGENTS;
    startAt({
      mode: "link",
      link: "acme/one",
      stage: "agents",
      scanId: "scan-1",
      scanSource: SCANNED,
    });

    pick("x");
    next();

    expect(screen.getByText("acme/one")).toBeInTheDocument();
    expect(connectBody()).toMatchObject({
      repository: "acme/one",
      entry: "x.py",
    });
  });

  it("sends one connect for two clicks until the first settles", () => {
    scanState.data = TWO_AGENTS;
    startAt({
      mode: "link",
      link: "acme/one",
      stage: "agents",
      scanId: "scan-1",
      scanSource: SCANNED,
    });
    pick("x");
    next();
    const button = screen.getByRole("button", { name: /^Connect agent/ });

    fireEvent.click(button);
    fireEvent.click(button);
    expect(mockConnect).toHaveBeenCalledTimes(1);

    act(() => mockConnect.mock.calls[0][1].onSettled());
    fireEvent.click(button);
    expect(mockConnect).toHaveBeenCalledTimes(2);
  });

  it("connects only after preflight passes, checking the values typed", () => {
    scanState.data = TWO_AGENTS;
    startAt({
      mode: "link",
      link: "acme/one",
      stage: "agents",
      scanId: "scan-1",
      scanSource: SCANNED,
    });
    checkState.ready = false;
    pick("x");
    next();
    fireEvent.change(screen.getByTestId("env-value-X_KEY"), {
      target: { value: "secret-x" },
    });

    expect(
      screen.getByRole("button", { name: /^Connect agent/ }),
    ).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Run preflight" }));
    expect(checkState.run).toHaveBeenCalledWith(
      expect.objectContaining({
        kind: "repo",
        value: "acme/one",
        entry: "x.py",
        envValues: { X_KEY: "secret-x" },
      }),
    );
  });

  it("keeps the values and name of one agent away from another", () => {
    scanState.data = TWO_AGENTS;
    startAt({
      mode: "link",
      link: "acme/one",
      stage: "agents",
      scanId: "scan-1",
      scanSource: SCANNED,
    });

    pick("x");
    next();
    expect(screen.getByPlaceholderText("Support agent")).toHaveValue("x");
    fireEvent.change(screen.getByTestId("env-value-X_KEY"), {
      target: { value: "secret-x" },
    });
    fireEvent.change(screen.getByTestId("env-name-draft"), {
      target: { value: "SHARED" },
    });
    fireEvent.click(screen.getByRole("button", { name: /Add a value/ }));
    fireEvent.change(screen.getByTestId("env-value-SHARED"), {
      target: { value: "secret-shared" },
    });
    back();
    pick("y");
    next();

    expect(screen.queryByTestId("env-value-X_KEY")).toBeNull();
    expect(screen.queryByTestId("env-value-SHARED")).toBeNull();
    expect(screen.getByPlaceholderText("Support agent")).toHaveValue("y");
    fireEvent.change(screen.getByTestId("env-value-Y_KEY"), {
      target: { value: "secret-y" },
    });
    const body = connectBody();
    expect(body.env_values).toEqual({ Y_KEY: "secret-y" });
    expect(body).toMatchObject({
      name: "y",
      entry: "y.py",
      reserve_project: true,
    });
  });

  it("prefills an existing tracing project from Flow D ?projectId and handles 409 move vs active_poller block", () => {
    mockProjects.current = [
      { id: "p-flow-d", name: "existing-prod", linked_agent: null },
    ];
    scanState.data = TWO_AGENTS;
    startAt(
      {
        mode: "link",
        link: "acme/one",
        stage: "agents",
        scanId: "scan-1",
        scanSource: SCANNED,
      },
      { prefillProjectId: "p-flow-d", prefillProjectName: "existing-prod" },
    );

    pick("x");
    next();

    expect(
      screen.getByTestId("connect-tracing-project-line"),
    ).toHaveTextContent("existing-prod");
    const body = connectBody();
    expect(body).toMatchObject({
      production_project_id: "p-flow-d",
    });
    expect(body.reserve_project).toBeUndefined();

    // 409 with active_poller=false shows move warning and retries with confirm_move: true
    act(() => {
      mockConnect.mock.calls[0][1].onError({
        statusCode: 409,
        code: "project_already_linked",
        linked_agent: { id: "a-old", name: "Old agent" },
        active_poller: false,
      });
    });
    act(() => mockConnect.mock.calls[0][1].onSettled());

    const moveBanner = screen.getByTestId("connect-project-conflict-move");
    expect(moveBanner).toHaveTextContent("Old agent");
    expect(moveBanner).toHaveTextContent(
      "Taking one moves it here, and that agent needs a new one.",
    );
    fireEvent.click(
      within(moveBanner).getByRole("button", { name: "Move project here" }),
    );
    expect(mockConnect).toHaveBeenCalledTimes(2);
    expect(mockConnect.mock.calls[1][0]).toMatchObject({
      production_project_id: "p-flow-d",
      confirm_move: true,
    });

    // 409 with active_poller=true shows hard block without a move button
    act(() => {
      mockConnect.mock.calls[1][1].onError({
        statusCode: 409,
        code: "project_already_linked",
        linked_agent: { id: "a-vapi", name: "Vapi line" },
        active_poller: true,
        message: "Vapi line is actively polling into this project.",
      });
    });
    const hardBlock = screen.getByTestId(
      "connect-project-conflict-active-poller",
    );
    expect(hardBlock).toHaveTextContent(
      "Vapi line is actively polling into this project.",
    );
    expect(
      within(hardBlock).queryByRole("button", { name: "Move project here" }),
    ).toBeNull();
  });

  it("keeps single-org repository picking clean without an organization switcher", () => {
    githubState.connections = [
      {
        id: "conn-1",
        status: "active",
        display_name: "acme",
        external_project_name: "42",
      },
    ];
    renderWithRouter(<GitHubConnectFlow />);

    expect(screen.getByText("· from GitHub (acme)")).toBeInTheDocument();
    expect(screen.queryByLabelText("GitHub organization")).toBeNull();
    expect(mockSourceRepositories).toHaveBeenCalledWith("conn-1", "");
  });

  it("shows an organization switcher for multiple GitHub orgs and scopes repos and suspended warnings per org", () => {
    githubState.connections = [
      {
        id: "conn-suspended",
        status: "paused",
        display_name: "paused-org",
        external_project_name: "11",
      },
      {
        id: "conn-acme",
        status: "active",
        display_name: "acme",
        external_project_name: "42",
      },
      {
        id: "conn-beta",
        status: "active",
        display_name: "beta",
        external_project_name: "99",
      },
    ];
    mockSourceRepositories.mockImplementation((connId) => ({
      data:
        connId === "conn-beta"
          ? [
              {
                id: 901,
                full_name: "beta/helper",
                default_branch: "main",
                private: true,
              },
            ]
          : [],
      isFetching: false,
    }));

    renderWithRouter(<GitHubConnectFlow />);

    // Auto-selects the first active org (acme), not the paused one.
    expect(screen.queryByText(/from GitHub/)).toBeNull();
    const orgSelect = screen.getByRole("combobox", {
      name: "GitHub organization",
    });
    expect(orgSelect).toHaveTextContent("acme");
    expect(mockSourceRepositories).toHaveBeenCalledWith("conn-acme", "");

    // Switch to beta and pick a private repo — scan receives beta's installation_id.
    fireEvent.mouseDown(orgSelect);
    fireEvent.click(screen.getByRole("option", { name: /beta/ }));
    expect(mockSourceRepositories).toHaveBeenCalledWith("conn-beta", "");

    const repoInput = screen.getByRole("combobox", { name: "Repository" });
    fireEvent.mouseDown(repoInput);
    fireEvent.click(screen.getByRole("option", { name: /beta\/helper/ }));
    expect(mockStartScan).toHaveBeenCalledWith(
      expect.objectContaining({
        repository: "beta/helper",
        installation_id: "99",
        visibility: "private",
      }),
      expect.anything(),
    );

    // Switch to the suspended org — shows per-org suspended alert without blocking switching back.
    fireEvent.mouseDown(orgSelect);
    fireEvent.click(screen.getByRole("option", { name: /paused-org/ }));
    expect(
      screen.getByText(/The GitHub App is suspended for paused-org/),
    ).toBeInTheDocument();

    // Selecting "Add GitHub organization" in the dropdown opens the install popup.
    fireEvent.mouseDown(orgSelect);
    fireEvent.click(
      screen.getByRole("option", { name: /Add GitHub organization/ }),
    );
    expect(installWindow.open).toHaveBeenCalledTimes(1);
  });
});
