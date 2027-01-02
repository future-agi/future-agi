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
import { keyGate } from "src/sections/common/agents/keyGate";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import GitHubConnectFlow from "../GitHubConnectFlow";

const mockConnect = vi.fn();
const mockStartScan = vi.fn();
const mockUploadSecretFile = vi.fn();
const mockStopScan = vi.fn();
const installWindow = vi.hoisted(() => ({
  status: "idle",
  error: null,
  open: () => {},
  focus: () => {},
  dismiss: () => {},
}));
const githubState = vi.hoisted(() => ({
  data: null,
  isLoading: false,
  isError: false,
  refetch: () => {},
}));
const installRequest = vi.hoisted(() => ({ data: null }));
const availabilityState = vi.hoisted(() => ({
  data: { readingEnabled: true, githubAppConfigured: true },
  isPending: false,
  isError: false,
}));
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
  useGitHubInstallRequest: () => ({ ...installRequest }),
  useSourceRepositories: () => ({ data: [], isFetching: false }),
  useSourceBranches: () => ({ data: [], isFetching: false }),
}));

vi.mock("src/api/agents/agentConnect", () => ({
  useStartScan: () => ({ mutate: mockStartScan, isPending: false }),
  useAgentScan: () => ({ ...scanState }),
  useConnectAgent: () => ({ mutate: mockConnect, isPending: false }),
  useConnectAvailability: () => ({ ...availabilityState }),
  useStopReplacedScan: () => mockStopScan,
}));

vi.mock("src/api/simulate-environments/environments", () => ({
  useUploadSecretFile: () => ({
    mutate: mockUploadSecretFile,
    isPending: false,
    error: null,
  }),
}));

const checkState = vi.hoisted(() => ({
  ready: true,
  keys: null,
  status: "idle",
  result: undefined,
  error: null,
  run: vi.fn(),
  reset: vi.fn(),
}));

vi.mock("../useConnectPreflight", () => ({ default: () => checkState }));

const resetClears = { on: false };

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
const ONE_AGENT = {
  status: "found",
  commitSha: null,
  agents: [{ name: "x", subfolder: "", entry: "x.py", envNames: ["X_KEY"] }],
};
const WITH_FOLDER = {
  status: "found",
  commitSha: null,
  agents: [
    ...TWO_AGENTS.agents,
    {
      name: "support_bot",
      subfolder: "agents/support",
      entry: "agents/support/main.py",
      envNames: ["SUPPORT_KEY"],
    },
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
  vi.mocked(useSimulationAccess).mockReturnValue({
    canCreate: true,
    canEdit: true,
    canRun: true,
  });
  sessionStorage.clear();
  checkState.ready = true;
  checkState.keys = null;
  checkState.status = "idle";
  checkState.result = undefined;
  checkState.run.mockReset();
  resetClears.on = false;
  checkState.reset = vi.fn(() => {
    if (resetClears.on) checkState.result = undefined;
  });
  mockConnect.mockReset();
  mockStartScan.mockReset();
  mockUploadSecretFile.mockReset();
  mockStopScan.mockReset();
  mockProjects.current = [];
  scanState.data = null;
  installWindow.status = "idle";
  installWindow.error = null;
  installWindow.open = vi.fn();
  installWindow.focus = vi.fn();
  githubState.data = null;
  githubState.isError = false;
  githubState.refetch = vi.fn();
  installRequest.data = null;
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

  it("lists the agents found as one radio group named by each agent", () => {
    scanState.data = TWO_AGENTS;
    startAt({
      mode: "link",
      link: "acme/one",
      stage: "pick",
      scanId: "scan-1",
      scanSource: SCANNED,
    });

    const group = screen.getByRole("radiogroup", { name: "Agents found" });
    const radios = within(group).getAllByRole("radio");
    expect(radios).toHaveLength(2);
    radios.forEach((radio) =>
      expect(radio).toHaveAttribute("name", "found-agent"),
    );
    expect(within(group).getByRole("radio", { name: "y" })).not.toBeChecked();
  });

  it("picks the only agent a finished scan found", () => {
    startAt({ mode: "link", link: "acme/one", stage: "pick" });
    scanState.data = ONE_AGENT;
    act(() => mockStartScan.mock.calls[0][1].onSuccess({ id: "scan-1" }));

    expect(screen.getByRole("radio", { name: "x" })).toBeChecked();
    expect(continueButton()).toBeEnabled();
  });

  it("leaves the choice to the user when the scan found several agents", () => {
    startAt({ mode: "link", link: "acme/one", stage: "pick" });
    scanState.data = TWO_AGENTS;
    act(() => mockStartScan.mock.calls[0][1].onSuccess({ id: "scan-1" }));

    expect(screen.getByRole("radio", { name: "x" })).not.toBeChecked();
    expect(continueButton()).toBeDisabled();
  });

  const SUPPORT_AND_BILLING = {
    status: "found",
    commitSha: null,
    agents: [
      {
        name: "support",
        subfolder: "agents/support",
        entry: "agents/support/agent.py",
        envNames: ["SUPPORT_API_KEY", "SUPPORT_DB_URL"],
        requiredEnvNames: ["SUPPORT_API_KEY"],
      },
      {
        name: "billing",
        subfolder: "agents/billing",
        entry: "agents/billing/agent.py",
        envNames: ["BILLING_API_KEY", "BILLING_DB_URL"],
        requiredEnvNames: ["BILLING_API_KEY"],
      },
    ],
  };

  const scanTwoAgents = () => {
    startAt({ mode: "link", link: "acme/one", stage: "pick" });
    scanState.data = SUPPORT_AND_BILLING;
    act(() => mockStartScan.mock.calls[0][1].onSuccess({ id: "scan-1" }));
  };

  it("lists both agents a repository folder holds, picks neither and keeps Continue off", () => {
    scanTwoAgents();

    expect(screen.getByTestId("found-agent-support")).toBeInTheDocument();
    expect(screen.getByTestId("found-agent-billing")).toBeInTheDocument();
    expect(screen.getByRole("radio", { name: "support" })).not.toBeChecked();
    expect(screen.getByRole("radio", { name: "billing" })).not.toBeChecked();
    expect(continueButton()).toBeDisabled();
    expect(screen.getByText("Pick the agent to connect")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Run preflight" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Connect agent/ })).toBeNull();
  });

  it("preflights and connects the second of two agents once picked, with its own required keys", () => {
    scanTwoAgents();

    pick("billing");
    expect(screen.getByRole("radio", { name: "support" })).not.toBeChecked();
    next();

    expect(
      within(screen.getByTestId("env-row-BILLING_API_KEY")).getByTestId(
        "required-mark",
      ),
    ).toHaveTextContent("*");
    expect(
      within(screen.getByTestId("env-row-BILLING_DB_URL")).queryByTestId(
        "required-mark",
      ),
    ).toBeNull();
    expect(screen.queryByTestId("env-row-SUPPORT_API_KEY")).toBeNull();
    expect(screen.queryByTestId("env-row-SUPPORT_DB_URL")).toBeNull();

    fireEvent.change(screen.getByTestId("env-value-BILLING_API_KEY"), {
      target: { value: "sk-billing" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Run preflight" }));
    expect(checkState.run).toHaveBeenCalledTimes(1);
    expect(checkState.run.mock.calls[0][0]).toMatchObject({
      kind: "repo",
      value: "acme/one",
      subfolder: "agents/billing",
      entry: "agents/billing/agent.py",
      envValues: { BILLING_API_KEY: "sk-billing" },
    });

    expect(connectBody()).toMatchObject({
      repository: "acme/one",
      subfolder: "agents/billing",
      entry: "agents/billing/agent.py",
      env_values: { BILLING_API_KEY: "sk-billing" },
    });
    expect(connectBody().required_env_names).toEqual(["BILLING_API_KEY"]);
  });

  it("sends no required names when the scan lists none", () => {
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

    expect(connectBody()).not.toHaveProperty("required_env_names");
  });

  it("says leaving the link field also finds its agents", () => {
    startAt({ mode: "link", link: "", stage: "pick" });

    expect(
      screen.getByText(
        "Public repositories only. Private ones need the GitHub App. Paste the link, press Enter or leave the field to find its agents.",
      ),
    ).toBeInTheDocument();
  });

  it("names a typed folder after its last segment and asks for the values the scan found there", () => {
    scanState.data = WITH_FOLDER;
    startAt({
      mode: "link",
      link: "acme/one",
      stage: "pick",
      scanId: "scan-1",
      scanSource: SCANNED,
    });

    fireEvent.click(screen.getByText("Not in the list? Name its folder"));
    fireEvent.change(
      screen.getByPlaceholderText(
        "agents/support (empty for the repository root)",
      ),
      { target: { value: "agents/support/" } },
    );
    next();

    expect(screen.getByPlaceholderText("Support agent")).toHaveValue("support");
    expect(screen.getByTestId("env-value-SUPPORT_KEY")).toBeInTheDocument();
    expect(screen.queryByTestId("env-value-X_KEY")).toBeNull();
  });

  it("asks for the values preflight names when the scan found nothing in a typed folder", () => {
    scanState.data = TWO_AGENTS;
    startAt({
      mode: "link",
      link: "acme/one",
      stage: "pick",
      scanId: "scan-1",
      scanSource: SCANNED,
    });
    fireEvent.click(screen.getByText("Not in the list? Name its folder"));
    fireEvent.change(
      screen.getByPlaceholderText(
        "agents/support (empty for the repository root)",
      ),
      { target: { value: "bots/billing" } },
    );
    next();

    expect(screen.getByPlaceholderText("Support agent")).toHaveValue("billing");
    expect(screen.queryByTestId("env-value-BILLING_KEY")).toBeNull();

    checkState.status = "done";
    checkState.ready = false;
    checkState.result = {
      ready_to_submit: false,
      checks: [],
      credentials: {
        requirements: [
          {
            environment_name: "BILLING_KEY",
            purpose: "API key the agent's code reads",
            required: true,
            status: "missing",
          },
          {
            environment_name: "SA_JSON",
            purpose: "Agent service-account credential file",
            required: true,
            status: "missing",
            kind: "file",
          },
        ],
      },
    };
    fireEvent.change(screen.getByPlaceholderText("Support agent"), {
      target: { value: "Billing" },
    });

    expect(screen.getByTestId("env-value-BILLING_KEY")).toBeInTheDocument();
    expect(screen.queryByTestId("env-value-SA_JSON")).toBeNull();
  });

  const keyReport = (probe, checks = [], requirements = []) => ({
    ready_to_submit: false,
    checks: [{ id: "source", status: "passed" }, ...checks],
    credentials: { requirements, probe, credential_choices: [] },
  });
  const xKeyProbe = (flags) => ({
    provider: "openai",
    label: "OpenAI",
    aliases: ["X_KEY"],
    ok: false,
    ...flags,
  });
  const toDetailsWith = (keys) => {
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
    checkState.ready = false;
    checkState.status = "done";
    checkState.keys = keys;
    fireEvent.change(screen.getByPlaceholderText("Support agent"), {
      target: { value: "x agent" },
    });
  };
  const connectButton = () =>
    screen.getByRole("button", { name: /^Connect agent/ });

  it("connects with a warning when a key could not be checked", () => {
    toDetailsWith(
      keyGate(
        keyReport(
          [xKeyProbe({ retryable: true })],
          [{ id: "credentials_valid", status: "failed", missing: [] }],
        ),
      ),
    );

    expect(screen.getByTestId("keys-not-checked")).toHaveTextContent(
      "Keys not checked: X_KEY. We couldn't verify them with the provider. You can still continue.",
    );
    expect(connectButton()).toBeEnabled();
    expect(connectBody()).toMatchObject({ entry: "x.py", name: "x agent" });
  });

  it("keeps Connect off and names the key the provider rejected", () => {
    toDetailsWith(
      keyGate(
        keyReport(
          [xKeyProbe({ rejected: true })],
          [{ id: "credentials_valid", status: "failed", missing: ["X_KEY"] }],
        ),
      ),
    );

    expect(connectButton()).toBeDisabled();
    expect(
      screen.getByText("OpenAI rejected X_KEY. Paste a new value."),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("keys-not-checked")).toBeNull();
  });

  it("keeps Connect off and names the required key that is missing", () => {
    toDetailsWith(
      keyGate(
        keyReport(
          [],
          [
            {
              id: "credentials_present",
              status: "failed",
              missing: ["X_KEY"],
            },
          ],
          [{ environment_name: "X_KEY", required: true, status: "missing" }],
        ),
      ),
    );

    expect(connectButton()).toBeDisabled();
    expect(
      screen.getByText("Add the required keys to connect and build: X_KEY"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("keys-not-checked")).toBeNull();
  });

  it("connects with no tracing project when None is chosen", () => {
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
    const line = screen.getByTestId("connect-tracing-project-line");
    fireEvent.click(within(line).getByRole("button", { name: "Change" }));
    fireEvent.click(
      within(line).getByRole("radio", { name: /No tracing project/ }),
    );

    expect(line).toHaveTextContent("None. You can link one later");
    const body = connectBody();
    expect(body.reserve_project).toBeUndefined();
    expect(body.production_project_id).toBeUndefined();
    expect(body.production_project_name).toBeUndefined();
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

  it("stops a scan that comes back after the repository changed", () => {
    startAt({ mode: "link", link: "acme/one", stage: "pick" });
    const [, first] = mockStartScan.mock.calls[0];

    const linkBox = screen.getByPlaceholderText(
      "https://github.com/owner/repo",
    );
    fireEvent.change(linkBox, { target: { value: "acme/two" } });
    fireEvent.blur(linkBox);
    act(() => first.onSuccess({ id: "scan-1" }));

    expect(mockStopScan).toHaveBeenCalledWith("scan-1");

    act(() => mockStartScan.mock.calls[1][1].onSuccess({ id: "scan-2" }));
    expect(mockStopScan).not.toHaveBeenCalledWith("scan-2");
  });

  it("keeps the scan of the repository still shown", () => {
    startAt({ mode: "link", link: "acme/one", stage: "pick" });

    scanState.data = TWO_AGENTS;
    act(() => mockStartScan.mock.calls[0][1].onSuccess({ id: "scan-1" }));

    expect(mockStopScan).not.toHaveBeenCalled();
    expect(screen.getByTestId("found-agent-x")).toBeInTheDocument();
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

  it("keeps Install off while the organization's request waits for an owner", () => {
    installRequest.data = {
      requested: true,
      requested_at: new Date().toISOString(),
    };
    renderWithRouter(<GitHubConnectFlow />);

    expect(screen.getByText("Connection requested")).toBeInTheDocument();
    expect(
      screen.getByText(/Waiting for a GitHub organization owner to approve/),
    ).toBeInTheDocument();
    const install = screen.getByRole("button", { name: "Install GitHub App" });
    expect(install).toBeDisabled();
    fireEvent.click(install);
    expect(installWindow.open).not.toHaveBeenCalled();
    expect(
      screen.getByText(/Paste the repository link instead/),
    ).toBeInTheDocument();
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

    expect(screen.getByText("acme/one · x.py")).toBeInTheDocument();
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

  it("drops one agent's preflight-required values once another is picked", () => {
    scanState.data = TWO_AGENTS;
    checkState.result = {
      ready_to_submit: false,
      credentials: {
        requirements: [
          { environment_name: "ONLY_FOR_X", required: true, status: "missing" },
        ],
        probe: [],
      },
    };
    startAt({
      mode: "link",
      link: "acme/one",
      stage: "details",
      scanId: "scan-1",
      scanSource: SCANNED,
      picked: TWO_AGENTS.agents[0],
      name: "x",
      named: JSON.stringify([SCANNED, "scan-1", "", "x.py", false]),
    });
    expect(screen.getByTestId("env-row-ONLY_FOR_X")).toBeInTheDocument();
    resetClears.on = true;

    fireEvent.click(screen.getAllByText("Change")[0]);
    expect(checkState.reset).toHaveBeenCalled();
    pick("y");
    next();

    expect(screen.getByTestId("env-row-Y_KEY")).toBeInTheDocument();
    expect(screen.queryByTestId("env-row-ONLY_FOR_X")).toBeNull();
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

  it("normalizes a manual subfolder for connect and blocks invalid paths", () => {
    const invalidMessage =
      "Enter a path inside the repository, like agents/support.";
    scanState.data = TWO_AGENTS;
    startAt({
      mode: "link",
      link: "acme/one",
      stage: "agents",
      scanId: "scan-1",
      scanSource: SCANNED,
    });

    fireEvent.click(screen.getByText("Not in the list? Name its folder"));
    const folderInput = screen.getByPlaceholderText(
      "agents/support (empty for the repository root)",
    );

    fireEvent.change(folderInput, { target: { value: "../secret" } });
    expect(folderInput).toHaveAttribute("aria-invalid", "true");
    expect(folderInput).toHaveAccessibleDescription(invalidMessage);
    expect(screen.getAllByText(invalidMessage)).toHaveLength(2);
    expect(continueButton()).toBeDisabled();

    fireEvent.change(folderInput, { target: { value: " ./agents/support/ " } });
    expect(folderInput).toHaveAttribute("aria-invalid", "false");
    expect(screen.queryByText(invalidMessage)).toBeNull();
    expect(continueButton()).toBeEnabled();
    next();

    const body = connectBody();
    expect(body.subfolder).toBe("agents/support");
  });

  it("hides the manual subfolder error when editing the link hides the field", () => {
    const invalidMessage =
      "Enter a path inside the repository, like agents/support.";
    scanState.data = TWO_AGENTS;
    startAt({
      mode: "link",
      link: "acme/one",
      stage: "agents",
      scanId: "scan-1",
      scanSource: SCANNED,
    });

    fireEvent.click(screen.getByText("Not in the list? Name its folder"));
    const folderInput = screen.getByPlaceholderText(
      "agents/support (empty for the repository root)",
    );

    fireEvent.change(folderInput, { target: { value: "../secret" } });
    expect(screen.getAllByText(invalidMessage)).toHaveLength(2);

    const linkBox = screen.getByPlaceholderText(
      "https://github.com/owner/repo",
    );
    fireEvent.change(linkBox, { target: { value: "acme/two" } });

    expect(
      screen.queryByPlaceholderText(
        "agents/support (empty for the repository root)",
      ),
    ).toBeNull();
    expect(screen.queryByText(invalidMessage)).toBeNull();
    expect(screen.getByText("Pick the agent to connect")).toBeInTheDocument();
    expect(continueButton()).toBeDisabled();
  });

  it("marks scanned and preflight-required env values with * and submits them on connect", () => {
    scanState.data = {
      status: "found",
      commitSha: null,
      agents: [
        {
          name: "resilient",
          subfolder: "",
          entry: "agent.py",
          envNames: ["LOG_LEVEL", "ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
          requiredEnvNames: ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"],
        },
      ],
    };
    checkState.result = {
      ready_to_submit: true,
      credentials: {
        requirements: [
          {
            environment_name: "DEEPGRAM_API_KEY",
            required: true,
            status: "missing",
          },
          {
            environment_name: "GOOGLE_APPLICATION_CREDENTIALS_JSON",
            kind: "file",
            required: true,
            status: "missing",
          },
        ],
      },
    };
    startAt({
      mode: "link",
      link: "acme/one",
      stage: "details",
      scanId: "scan-req",
      scanSource: SCANNED,
      picked: scanState.data.agents[0],
      name: "resilient",
      named: JSON.stringify([SCANNED, "scan-req", "", "agent.py", false]),
    });

    expect(
      within(screen.getByTestId("env-row-ANTHROPIC_API_KEY")).getByTestId(
        "required-mark",
      ),
    ).toHaveTextContent("*");
    expect(
      within(screen.getByTestId("env-row-OPENAI_API_KEY")).getByTestId(
        "required-mark",
      ),
    ).toHaveTextContent("*");
    expect(
      within(screen.getByTestId("env-row-DEEPGRAM_API_KEY")).getByTestId(
        "required-mark",
      ),
    ).toHaveTextContent("*");
    expect(
      within(screen.getByTestId("env-row-LOG_LEVEL")).queryByTestId(
        "required-mark",
      ),
    ).toBeNull();
    expect(
      screen.queryByTestId("env-row-GOOGLE_APPLICATION_CREDENTIALS_JSON"),
    ).toBeNull();
    expect(screen.getByTestId("env-error-DEEPGRAM_API_KEY")).toHaveTextContent(
      "Missing required value. Add it before continuing.",
    );
    expect(screen.getByTestId("env-missing-summary")).toHaveTextContent(
      "Missing required: ANTHROPIC_API_KEY, OPENAI_API_KEY, DEEPGRAM_API_KEY",
    );

    // Typing clears preflight in real usage; the remembered preflight-required row stays and submits.
    fireEvent.change(screen.getByTestId("env-value-DEEPGRAM_API_KEY"), {
      target: { value: "dg-123" },
    });
    expect(screen.queryByTestId("env-error-DEEPGRAM_API_KEY")).toBeNull();
    expect(screen.getByTestId("env-missing-summary")).toHaveTextContent(
      "Missing required: ANTHROPIC_API_KEY, OPENAI_API_KEY",
    );
    fireEvent.change(screen.getByTestId("env-value-ANTHROPIC_API_KEY"), {
      target: { value: "sk-ant-1" },
    });

    expect(connectBody().env_values).toEqual({
      DEEPGRAM_API_KEY: "dg-123",
      ANTHROPIC_API_KEY: "sk-ant-1",
    });
  });

  it("highlights a provider-rejected env key and clears the error once edited", () => {
    scanState.data = {
      status: "found",
      commitSha: null,
      agents: [
        {
          name: "resilient",
          subfolder: "",
          entry: "agent.py",
          envNames: ["OPENAI_API_KEY"],
          requiredEnvNames: ["OPENAI_API_KEY"],
        },
      ],
    };
    checkState.result = {
      ready_to_submit: false,
      rejected: ["OPENAI_API_KEY"],
      credentials: {
        requirements: [
          {
            environment_name: "OPENAI_API_KEY",
            required: true,
            status: "configured",
          },
        ],
        probe: [
          {
            provider: "openai",
            label: "OpenAI",
            aliases: ["OPENAI_API_KEY"],
            ok: false,
            rejected: true,
            retryable: false,
            message: "Invalid API key",
          },
        ],
      },
    };
    startAt({
      mode: "link",
      link: "acme/one",
      stage: "details",
      scanId: "scan-rej",
      scanSource: SCANNED,
      picked: scanState.data.agents[0],
      name: "resilient",
      named: JSON.stringify([SCANNED, "scan-rej", "", "agent.py", false]),
    });

    expect(screen.getByTestId("env-error-OPENAI_API_KEY")).toHaveTextContent(
      "The provider rejected this value. Paste a new one.",
    );

    checkState.result = null;
    fireEvent.change(screen.getByTestId("env-value-OPENAI_API_KEY"), {
      target: { value: "sk-new-valid-key" },
    });
    expect(screen.queryByTestId("env-error-OPENAI_API_KEY")).toBeNull();
  });

  it("uploads a credential file, passes it to preflight, and submits files on connect", () => {
    const ref = {
      manager: "platform-vault",
      key: "harness-google-adc-abc",
      version: "1",
      purpose: "target_provider",
    };
    scanState.data = {
      status: "found",
      commitSha: null,
      agents: [
        {
          name: "vertex-agent",
          subfolder: "",
          entry: "agent.py",
          envNames: ["GEMINI_API_KEY"],
          requiredEnvNames: ["GEMINI_API_KEY"],
        },
      ],
    };
    checkState.result = {
      ready_to_submit: false,
      credentials: {
        requirements: [
          {
            environment_name: "GOOGLE_APPLICATION_CREDENTIALS_JSON",
            kind: "file",
            required: true,
            status: "missing",
          },
        ],
      },
    };
    mockUploadSecretFile.mockImplementation((_arg, { onSuccess }) =>
      onSuccess({
        name: "service-account.json",
        size: 128,
        environment_name: "GOOGLE_APPLICATION_CREDENTIALS_JSON",
        secret_ref: ref,
      }),
    );

    startAt({
      mode: "link",
      link: "acme/one",
      stage: "details",
      scanId: "scan-vertex",
      scanSource: SCANNED,
      picked: scanState.data.agents[0],
      name: "vertex-agent",
      named: JSON.stringify([SCANNED, "scan-vertex", "", "agent.py", false]),
    });

    expect(screen.getByTestId("credential-file-error")).toHaveTextContent(
      "Missing required credential file",
    );

    const file = new File(
      ['{"type":"service_account"}'],
      "service-account.json",
      {
        type: "application/json",
      },
    );
    fireEvent.change(screen.getByTestId("credential-file-input"), {
      target: { files: [file] },
    });

    expect(screen.queryByTestId("credential-file-error")).toBeNull();
    expect(screen.getByTestId("credential-file-row")).toHaveTextContent(
      "service-account.json",
    );

    fireEvent.click(screen.getByRole("button", { name: /^Run preflight/ }));
    expect(checkState.run).toHaveBeenCalledWith(
      expect.objectContaining({
        secretFiles: [
          {
            name: "service-account.json",
            size: 128,
            environment_name: "GOOGLE_APPLICATION_CREDENTIALS_JSON",
            secret_ref: ref,
          },
        ],
      }),
    );

    expect(connectBody().files).toEqual([ref]);
  });

  it("keeps Connect agent in the bottom footer with preflight above it", () => {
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

    const footer = screen.getByTestId("form-footer");
    expect(footer).toContainElement(
      screen.getByRole("button", { name: /^Connect agent/ }),
    );
    expect(footer.parentElement.lastElementChild).toBe(footer);
    const preflight = screen.getByTestId("preflight-row");
    expect(footer).not.toContainElement(preflight);
    expect(
      Boolean(
        preflight.compareDocumentPosition(footer) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ),
    ).toBe(true);
    expect(screen.getByTestId("form-source-line")).toHaveTextContent(
      "acme/one · x.py · Change",
    );
  });

  it("renders LangGraph.js and passes scan instrumentation to the tracing line while keeping manual fallback uninstrumented", () => {
    scanState.data = {
      status: "found",
      commitSha: null,
      agents: [
        {
          name: "recruiting-screener-langchain",
          subfolder: "",
          entry: "src/main.ts",
          framework: { name: "langgraph", version: null, label: null },
          confidence: "high",
          estimates: { tools: 6, prompt_files: 0 },
          envNames: ["AGENTCC_MODEL", "AGENTCC_API_KEY", "AGENTCC_BASE_URL"],
          requiredEnvNames: ["AGENTCC_API_KEY"],
          instrumentation: "traceai",
        },
      ],
    };
    startAt({
      mode: "link",
      link: "acme/one",
      stage: "agents",
      scanId: "scan-1",
      scanSource: SCANNED,
    });

    const card = screen.getByTestId(
      "found-agent-recruiting-screener-langchain",
    );
    expect(card).toHaveTextContent("LangGraph.js");
    expect(card).toHaveTextContent(
      "about 6 tools · 0 prompt files · high confidence",
    );

    pick("recruiting-screener-langchain");
    next();

    const tracing = screen.getByTestId("connect-tracing-project-line");
    expect(tracing).toHaveTextContent(
      "Its code already uses traceAI. Pick the project it sends to, or create a new one, recruiting-screener-langchain.",
    );
    expect(tracing).not.toHaveTextContent("Traces go to a new project");
    expect(tracing).not.toHaveTextContent("Its code doesn't send traces yet");

    back();
    fireEvent.click(screen.getByText("Not in the list? Name its folder"));
    next();
    expect(
      screen.getByTestId("connect-tracing-project-line"),
    ).toHaveTextContent("Its code doesn't send traces yet");
  });

  it("connects another entry file the scan offered for the agent picked", () => {
    scanState.data = {
      status: "found",
      commitSha: null,
      agents: [
        {
          name: "support_bot",
          subfolder: "agents/support",
          entry: "agents/support/main.py",
          entryOptions: [
            { path: "agents/support/main.py", reason: "picked" },
            { path: "agents/support/server.py", reason: "start_command" },
          ],
          envNames: [],
        },
      ],
    };
    startAt({
      mode: "link",
      link: "acme/one",
      stage: "agents",
      scanId: "scan-1",
      scanSource: SCANNED,
    });
    pick("support_bot");
    next();

    const input = within(screen.getByTestId("entry-picker")).getByRole(
      "combobox",
    );
    expect(input).toHaveValue("agents/support/main.py");
    fireEvent.mouseDown(input);
    const option = screen.getByRole("option", {
      name: /agents\/support\/server\.py/,
    });
    expect(option).toHaveTextContent("Dockerfile start command");
    fireEvent.click(option);

    expect(screen.getByTestId("form-source-line")).toHaveTextContent(
      "agents/support/server.py · Change",
    );
    expect(connectBody()).toMatchObject({
      subfolder: "agents/support",
      entry: "agents/support/server.py",
    });
  });

  it("keeps the scan's entry when a path is typed instead of picked", () => {
    scanState.data = WITH_FOLDER;
    startAt({
      mode: "link",
      link: "acme/one",
      stage: "agents",
      scanId: "scan-1",
      scanSource: SCANNED,
    });
    pick("support_bot");
    next();

    const input = within(screen.getByTestId("entry-picker")).getByRole(
      "combobox",
    );
    fireEvent.change(input, { target: { value: "agents/billing/main.py" } });

    expect(
      screen.getByRole("button", { name: /^Connect agent/ }),
    ).toBeEnabled();
    expect(connectBody().entry).toBe("agents/support/main.py");
  });

  it("connects an entry file typed for a folder named by hand", () => {
    scanState.data = TWO_AGENTS;
    startAt({
      mode: "link",
      link: "acme/one",
      stage: "agents",
      scanId: "scan-1",
      scanSource: SCANNED,
    });

    fireEvent.click(screen.getByText("Not in the list? Name its folder"));
    fireEvent.change(
      screen.getByPlaceholderText(
        "agents/support (empty for the repository root)",
      ),
      { target: { value: "agents/support" } },
    );
    const entryInput = screen.getByPlaceholderText("agents/support/main.py");
    fireEvent.change(entryInput, { target: { value: "../server.py" } });
    expect(continueButton()).toBeDisabled();

    fireEvent.change(entryInput, {
      target: { value: "agents/support/server.py" },
    });
    expect(continueButton()).toBeEnabled();
    next();

    expect(connectBody()).toMatchObject({
      subfolder: "agents/support",
      entry: "agents/support/server.py",
    });
  });

  it("hides Connect GitHub and defaults to public link when no GitHub App is configured", () => {
    availabilityState.data = {
      readingEnabled: true,
      githubAppConfigured: false,
    };
    try {
      renderWithRouter(<GitHubConnectFlow />);

      expect(screen.queryByText("Connect GitHub")).not.toBeInTheDocument();
      expect(
        screen.queryByRole("button", { name: /Install GitHub App/i }),
      ).not.toBeInTheDocument();
      expect(
        screen.getByText(/This installation has no GitHub App configured/i),
      ).toBeInTheDocument();
      expect(screen.getByText(/GITHUB_APP_\*/i)).toBeInTheDocument();
      expect(
        screen.getByPlaceholderText("https://github.com/owner/repo"),
      ).toBeInTheDocument();
      expect(
        screen.queryByText("Pick from GitHub instead"),
      ).not.toBeInTheDocument();
    } finally {
      availabilityState.data = {
        readingEnabled: true,
        githubAppConfigured: true,
      };
    }
  });

  it("renders a widened branch picker with full branch name title in GitHub App mode", () => {
    const longBranch = "feat/connected-agent-branch-picker-full-name";
    githubState.data = { id: "conn-1", status: "active", display_name: "acme" };
    startAt({
      mode: "app",
      repository: {
        id: 1,
        full_name: "acme/support-agent",
        default_branch: longBranch,
      },
      branch: longBranch,
    });

    const branchPicker = screen.getByTestId("github-branch-picker");
    expect(branchPicker).toBeInTheDocument();
    const selected = within(branchPicker).getByText(longBranch);
    expect(selected).toHaveAttribute("title", longBranch);
  });

  it("renders the side-by-side branch field in paste-link mode", () => {
    const longBranch = "release/2026-12-connected-agent-patch";
    startAt({
      mode: "link",
      link: "acme/support-agent",
      linkBranch: longBranch,
    });

    const linkBranchPicker = screen.getByTestId("github-link-branch-picker");
    expect(linkBranchPicker).toBeInTheDocument();
    expect(
      within(linkBranchPicker).getByDisplayValue(longBranch),
    ).toBeInTheDocument();
  });

  it("locks Connect GitHub, Paste a repo link, Install GitHub App, and Continue for Viewers", async () => {
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: false,
      canEdit: false,
      canRun: false,
    });
    startAt({ mode: "app", stage: "pick" });

    expect(
      screen.getByRole("radio", { name: /Connect GitHub/ }),
    ).toBeDisabled();
    expect(
      screen.getByRole("radio", { name: /Paste a repo link/ }),
    ).toBeDisabled();
    const installButton = screen.getByRole("button", {
      name: "Install GitHub App",
    });
    expect(installButton).toBeDisabled();
    expect(continueButton()).toBeDisabled();

    fireEvent.mouseOver(continueButton().parentElement);
    expect(
      await screen.findByText("You don't have permission to connect agents."),
    ).toBeInTheDocument();
    expect(mockStartScan).not.toHaveBeenCalled();
  });
});
