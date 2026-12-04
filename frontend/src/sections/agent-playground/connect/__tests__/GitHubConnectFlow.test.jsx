import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  renderWithRouter,
  screen,
  within,
} from "src/utils/test-utils";
import GitHubConnectFlow from "../GitHubConnectFlow";

const mockConnect = vi.fn();
const mockStartScan = vi.fn();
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
  useGitHubConnection: () => ({ data: null, isLoading: false, isError: false }),
  useSourceRepositories: () => ({ data: [], isFetching: false }),
  useSourceBranches: () => ({ data: [], isFetching: false }),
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
  fireEvent.click(screen.getByRole("button", { name: /^Next/ }));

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
});

describe("GitHubConnectFlow", () => {
  it("drops a scan of a repository that was changed while it ran", () => {
    startAt({ mode: "link", link: "acme/one", stage: "source" });
    fireEvent.click(screen.getByRole("button", { name: "Find agents" }));
    const [scanned, callbacks] = mockStartScan.mock.calls[0];
    expect(scanned.repository).toBe("acme/one");

    fireEvent.change(
      screen.getByPlaceholderText("https://github.com/owner/repo"),
      { target: { value: "acme/two" } },
    );
    act(() => callbacks.onSuccess({ id: "scan-1" }));

    expect(screen.getByRole("button", { name: "Find agents" })).toBeEnabled();
    expect(screen.queryByRole("button", { name: /^Next/ })).toBeNull();
  });

  it("connects the repository that was scanned, not the one typed since", () => {
    scanState.data = TWO_AGENTS;
    startAt({
      mode: "link",
      link: "acme/two",
      stage: "agents",
      scanId: "scan-1",
      scanSource: SCANNED,
    });

    expect(screen.getByText("acme/one")).toBeInTheDocument();
    pick("x");
    next();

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
});
