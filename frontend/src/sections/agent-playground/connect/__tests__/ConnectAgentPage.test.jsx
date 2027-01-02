import { beforeEach, describe, expect, it, vi } from "vitest";
import { Route, Routes } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import {
  CONNECTING_AGENT,
  saveReturnToTopic,
} from "src/sections/simulate/environments/workspace/returnToTopic";
import ConnectAgentPage from "../ConnectAgentPage";
import {
  CATALOG_ITEMS,
  FRAMEWORK_ITEMS,
} from "src/sections/simulate/environments/buildDrawer/buildDrawerCatalog";
import {
  AGENT_CONNECT_ITEMS,
  COMING_SOON_FRAMEWORKS,
  LIVE_FRAMEWORKS,
  LIVE_FRAMEWORK_IDS,
  PAGE_CATALOG_ITEMS,
} from "../connectSources";
import { ALK_TOGGLE_LABEL } from "src/sections/simulate/environments/buildDrawer/forms/shared/runWithAlk.constants";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";

const mockNavigate = vi.fn();
const mockAvailability = vi.fn();
const mockGitHubConnection = vi.fn();
const mockRepositories = vi.fn();
const mockBranches = vi.fn();
const mockStartScan = vi.fn();
const mockStartInstall = vi.fn();

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => mockNavigate };
});

vi.mock("src/api/integrations", () => ({
  integrationKeys: { all: ["integrations"] },
  useStartGitHubInstall: () => ({ mutate: mockStartInstall }),
  useGitHubConnection: (...args) => mockGitHubConnection(...args),
  useGitHubInstallRequest: () => ({ data: null }),
  useSourceRepositories: (...args) => mockRepositories(...args),
  useSourceBranches: (...args) => mockBranches(...args),
}));

vi.mock("src/api/agents/agentConnect", async (importOriginal) => ({
  scanOpen: (await importOriginal()).scanOpen,
  useConnectAvailability: () => mockAvailability(),
  useStartScan: () => ({ mutate: mockStartScan, isPending: false }),
  useAgentScan: () => ({ data: null, isLoading: false, isError: false }),
  useConnectAgent: () => ({ mutate: vi.fn(), isPending: false }),
  useStopReplacedScan: () => vi.fn(),
  useStopScan: () => vi.fn(),
}));

const mockCopy = vi.hoisted(() => vi.fn());
vi.mock("src/utils/utils", async (importOriginal) => ({
  ...(await importOriginal()),
  copyToClipboard: (...args) => mockCopy(...args),
}));

const mockUpload = vi.hoisted(() => vi.fn());
vi.mock("src/pages/dashboard/harness/sourceUpload", async (importOriginal) => ({
  ...(await importOriginal()),
  uploadSourceFolder: (...args) => mockUpload(...args),
}));

vi.mock("src/hooks/use-debounce", () => ({ useDebounce: (value) => value }));

vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useCapabilities: () => ({ data: { voice_provider_import_enabled: true } }),
}));

vi.mock("../useConnectPreflight", () => ({
  default: () => ({
    ready: true,
    status: "idle",
    result: undefined,
    error: null,
    run: vi.fn(),
    reset: vi.fn(),
  }),
}));

const auth = vi.hoisted(() => ({ role: "Member" }));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: auth.role }),
}));

const CONNECTION = {
  id: "connection-1",
  status: "active",
  display_name: "acme",
  external_project_name: "4242",
};
const REPOSITORY = {
  id: 7,
  full_name: "acme/support-agent",
  default_branch: "trunk",
  private: true,
};

const renderPage = (route = "/dashboard/agents/connect") =>
  renderWithRouter(
    <QueryClientProvider client={new QueryClient()}>
      <HelmetProvider>
        <Routes>
          <Route
            path="/dashboard/agents/connect"
            element={<ConnectAgentPage />}
          />
        </Routes>
      </HelmetProvider>
    </QueryClientProvider>,
    { route },
  );

const row = (name) => screen.getByRole("button", { name: `Connect ${name}` });

describe("ConnectAgentPage", () => {
  beforeEach(() => {
    auth.role = "Member";
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: true,
      canEdit: true,
      canRun: true,
    });
    mockNavigate.mockReset();
    mockStartScan.mockReset();
    mockStartInstall.mockReset();
    mockCopy.mockReset();
    mockCopy.mockResolvedValue(true);
    mockAvailability.mockReturnValue({
      data: { readingEnabled: true },
      isPending: false,
      isError: false,
    });
    mockGitHubConnection.mockReturnValue({
      data: null,
      isLoading: false,
      isError: false,
    });
    mockRepositories.mockReturnValue({
      data: [],
      isFetching: false,
      isError: false,
    });
    mockBranches.mockReturnValue({ data: [], isFetching: false });
  });

  it("names the project it is for and leads back to the topic that asked", () => {
    saveReturnToTopic({
      href: "/dashboard/insights/p1/topics/want/t1?period=7",
      name: "Refund status",
      environmentId: CONNECTING_AGENT,
      waits: true,
      filtered: false,
      units: "sessions",
    });
    renderPage(
      "/dashboard/agents/connect?projectId=p1&projectName=Support%20bot",
    );
    expect(
      screen.getByText(
        "Connect the one that sends Support bot's traces, from where it runs today.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByTestId("return-to-topic-banner")).toHaveTextContent(
      "Once your agent is connected, go back to “Refund status” to build its environment.",
    );
    fireEvent.click(screen.getByRole("button", { name: "Back to topic" }));
    expect(mockNavigate).toHaveBeenCalledWith(
      "/dashboard/insights/p1/topics/want/t1?period=7&action=simulate",
    );
  });

  it("opens on Code: GitHub, cloud SDK/CLI boilerplate, 9 supported + 10 coming-soon frameworks, and folder drop", () => {
    renderPage();

    expect(screen.getByRole("tab", { name: "Code 25" })).toBeInTheDocument();
    expect(
      screen.getByRole("tab", { name: "Hosted platforms 2" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("tab", { name: "Other ways 3" }),
    ).toBeInTheDocument();

    expect(screen.getByText("From a repository")).toBeInTheDocument();
    expect(row("GitHub")).toBeEnabled();
    expect(
      within(row("GitHub")).getByText(
        "Install the GitHub app, then pick the repository",
      ),
    ).toBeInTheDocument();
    for (const name of [
      "GitLab",
      "Bitbucket",
      "OpenAI, Anthropic or Gemini calls",
    ]) {
      expect(screen.queryByText(name)).toBeNull();
    }

    expect(
      screen.getByText(
        "Upload your agent folder with @future-agi/cli or the futureagi Python SDK, or connect any agent via GitHub or folder upload.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(/No repository access needed\./)).toBeNull();
    expect(screen.queryByText("Build from code")).toBeNull();

    const toggleGroup = screen.getByRole("group", { name: "SDK or CLI" });
    expect(
      within(toggleGroup).getByRole("button", { name: "CLI" }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(
      screen.getByText("npm install -g @future-agi/cli && fagi auth login"),
    ).toBeInTheDocument();
    expect(screen.getByText(/Node\.js 22\.15\+/)).toBeInTheDocument();
    expect(
      screen.getByText(
        "fagi sim env create --repo . --name my-environment --count 10 --yes --wait",
      ),
    ).toBeInTheDocument();
    expect(screen.getByText(/nothing runs locally\./)).toBeInTheDocument();
    expect(screen.getByText(/--dry-run/)).toBeInTheDocument();
    expect(screen.getByText(/My environments/)).toBeInTheDocument();
    expect(screen.getByText(/billed to your workspace/)).toBeInTheDocument();
    expect(screen.getByText(/Owner or Admin/)).toBeInTheDocument();
    expect(screen.getByText(/FI_BASE_URL/)).toBeInTheDocument();

    fireEvent.click(
      within(toggleGroup).getByRole("button", { name: "Python SDK" }),
    );
    expect(
      within(toggleGroup).getByRole("button", { name: "Python SDK" }),
    ).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByText(/from fi import Client/)).toBeInTheDocument();
    expect(screen.getByText(/pyproject\.toml/)).toBeInTheDocument();
    expect(
      screen.getByText(/built\["status"\]\["state"\] != "completed"/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/client\.simulation\.jobs\.upload_sources/),
    ).toBeInTheDocument();
    expect(screen.getByText(/charged to your workspace/)).toBeInTheDocument();
    expect(screen.getByText(/Build → Keys/)).toBeInTheDocument();
    expect(screen.getByText(/secret_refs/)).toBeInTheDocument();

    const supportedGroup = screen.getByRole("group", {
      name: "Supported now · connect via GitHub or folder upload",
    });
    const liveNames = [
      "LangGraph",
      "LangChain",
      "OpenAI Agents SDK",
      "CrewAI",
      "Claude Agent SDK",
      "LiveKit Agents",
      "Google ADK",
      "Pydantic AI",
      "Deep Agents",
    ];
    for (const name of liveNames) {
      const btn = within(supportedGroup).getByRole("button", {
        name: `Connect ${name}`,
      });
      expect(btn).toBeEnabled();
      expect(within(btn).queryByLabelText("Coming soon")).toBeNull();
    }
    expect(within(supportedGroup).queryByLabelText("Coming soon")).toBeNull();

    // Coming soon starts closed; open it to see the list.
    expect(screen.queryByRole("group", { name: "Coming soon" })).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /^Coming soon/ }));
    const soonGroup = screen.getByRole("group", { name: "Coming soon" });
    expect(
      within(soonGroup).getAllByLabelText("Coming soon", { selector: "span" }),
    ).toHaveLength(14);
    for (const name of ["Pipecat", "Mastra", "DSPy"]) {
      expect(
        within(soonGroup).getByRole("button", { name: new RegExp(`^${name}`) }),
      ).toBeDisabled();
    }

    expect(
      screen.getByText("Choose a folder or drag & drop it here"),
    ).toBeInTheDocument();
    expect(screen.queryByText(/No agent yet/)).toBeNull();
  });

  it("partitions frameworks into 9 live and 14 coming-soon in exact order with no em-dashes", () => {
    const liveIds = LIVE_FRAMEWORKS.map((item) => item.id);
    const soonIds = COMING_SOON_FRAMEWORKS.map((item) => item.id);

    expect(liveIds).toEqual([
      "fw-langgraph",
      "fw-langchain",
      "fw-openai-agents",
      "fw-crewai",
      "fw-claude-agent-sdk",
      "fw-livekit-agents",
      "fw-google-adk",
      "fw-pydantic-ai",
      "fw-deepagents",
    ]);
    expect(soonIds).toEqual([
      "fw-playwright",
      "fw-browser-use",
      "fw-claude-computer-use",
      "fw-openai-cua",
      "fw-pipecat",
      "fw-mastra",
      "fw-vercel-ai",
      "fw-strands",
      "fw-agno",
      "fw-haystack",
      "fw-llamaindex",
      "fw-smolagents",
      "fw-dspy",
      "fw-microsoft-agent-framework",
    ]);
    expect(soonIds.filter((id) => LIVE_FRAMEWORK_IDS.has(id))).toEqual([]);
    expect(new Set([...liveIds, ...soonIds])).toEqual(
      new Set(FRAMEWORK_ITEMS.map((item) => item.id)),
    );
    expect(
      AGENT_CONNECT_ITEMS.slice(0, PAGE_CATALOG_ITEMS.length).map(
        (item) => item.id,
      ),
    ).toEqual(
      CATALOG_ITEMS.map((item) => item.id).filter(
        (id) => !["cua_endpoint", "url_to_gym"].includes(id),
      ),
    );
    for (const item of AGENT_CONNECT_ITEMS) {
      expect(item.name).not.toContain("—");
      if (item.next) expect(item.next).not.toContain("—");
    }
  });

  it("copies snippets, handles clipboard failure cleanly, and resets Copied state across CLI/Python toggle", async () => {
    renderPage();

    fireEvent.click(
      screen.getByRole("button", { name: "Copy install and login command" }),
    );
    expect(
      await screen.findByRole("button", { name: "Copied" }),
    ).toBeInTheDocument();
    expect(mockCopy).toHaveBeenCalledWith(
      "npm install -g @future-agi/cli && fagi auth login",
    );

    fireEvent.click(screen.getByRole("button", { name: "Python SDK" }));
    expect(screen.queryByRole("button", { name: "Copied" })).toBeNull();
    expect(
      screen.getByRole("button", { name: "Copy Python SDK snippet" }),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "CLI" }));
    mockCopy.mockResolvedValueOnce(false);
    fireEvent.click(
      screen.getByRole("button", { name: "Copy install and login command" }),
    );
    await waitFor(() => expect(mockCopy).toHaveBeenCalledTimes(2));
    await act(async () => {});
    expect(screen.queryByRole("button", { name: "Copied" })).toBeNull();
    expect(
      screen.getByRole("button", { name: "Copy install and login command" }),
    ).toBeInTheDocument();
  });

  it("opens the GitHub drawer and preserves ?projectId and ?projectName when clicking a live framework", () => {
    renderPage("/dashboard/agents/connect?projectId=p-1&projectName=proj-1");

    fireEvent.click(row("LangGraph"));

    const params = new URLSearchParams(window.location.search);
    expect(params.get("source")).toBe("github");
    expect(params.get("projectId")).toBe("p-1");
    expect(params.get("projectName")).toBe("proj-1");
    expect(
      screen.getByRole("button", { name: "Install GitHub App" }),
    ).toBeInTheDocument();
  });

  it("differentiates live and coming-soon frameworks in search mode", () => {
    renderPage();
    const search = screen.getByRole("textbox", {
      name: "Search ways to connect",
    });

    fireEvent.change(search, { target: { value: "langchain" } });
    for (const name of ["LangChain", "LangGraph", "Deep Agents"]) {
      const btn = row(name);
      expect(btn).toBeEnabled();
      expect(within(btn).getByText("Connect via GitHub")).toBeInTheDocument();
    }

    fireEvent.change(search, { target: { value: "deepagents" } });
    expect(row("Deep Agents")).toBeEnabled();

    fireEvent.change(search, { target: { value: "Mastra" } });
    expect(screen.getByText("Mastra")).toBeInTheDocument();
    expect(screen.getByText("Coming soon")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Connect Mastra" })).toBeNull();

    fireEvent.change(search, { target: { value: "Pipecat" } });
    expect(screen.getByText("Pipecat")).toBeInTheDocument();
    expect(screen.getByText("Coming soon")).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Connect Pipecat" }),
    ).toBeNull();

    fireEvent.change(search, { target: { value: "langchain" } });
    fireEvent.click(row("LangChain"));
    expect(new URLSearchParams(window.location.search).get("source")).toBe(
      "github",
    );
    expect(
      screen.getByRole("button", { name: "Install GitHub App" }),
    ).toBeInTheDocument();
  });

  it("disables code connections in grid and search when agent reading is off while keeping snippets copyable", () => {
    mockAvailability.mockReturnValue({
      data: { readingEnabled: false },
      isPending: false,
      isError: false,
    });
    const { container } = renderPage();

    const offNote =
      "Code connections are unavailable because agent reading is turned off.";
    const gridNote = `${offNote} SDK and CLI builds above still work.`;
    expect(screen.getByRole("tab", { name: "Code 25" })).toBeInTheDocument();
    expect(screen.getByText(gridNote)).toBeInTheDocument();
    expect(row("GitHub")).toBeDisabled();
    expect(within(row("GitHub")).getByText(offNote)).toBeInTheDocument();
    expect(
      container.querySelector('input[type="file"][webkitdirectory]'),
    ).toBeNull();
    expect(
      container.querySelector('input[type="file"][accept*=".zip"]'),
    ).toBeNull();
    expect(
      screen.getByRole("button", { name: "Browse folder" }),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "Choose a ZIP" })).toBeDisabled();
    expect(
      within(screen.getByTestId("connect-upload-folder")).getByText(offNote),
    ).toBeInTheDocument();

    const supportedGroup = screen.getByRole("group", {
      name: "Supported now · connect via GitHub or folder upload",
    });
    const describedById = supportedGroup.getAttribute("aria-describedby");
    expect(describedById).toBeTruthy();
    expect(document.getElementById(describedById)).toHaveTextContent(gridNote);
    for (const item of LIVE_FRAMEWORKS) {
      expect(
        within(supportedGroup).getByRole("button", {
          name: `Connect ${item.name}`,
        }),
      ).toBeDisabled();
    }

    expect(
      screen.getByRole("button", { name: "Copy install and login command" }),
    ).toBeEnabled();
    fireEvent.click(screen.getByRole("button", { name: "Python SDK" }));
    expect(
      screen.getByRole("button", { name: "Copy Python SDK snippet" }),
    ).toBeEnabled();

    const search = screen.getByRole("textbox", {
      name: "Search ways to connect",
    });
    fireEvent.change(search, { target: { value: "GitHub" } });
    expect(row("GitHub")).toBeDisabled();
    expect(within(row("GitHub")).getByText(offNote)).toBeInTheDocument();

    fireEvent.change(search, { target: { value: "LangGraph" } });
    const searchBtn = row("LangGraph");
    expect(searchBtn).toBeDisabled();
    expect(within(searchBtn).getByText(offNote)).toBeInTheDocument();
    expect(within(searchBtn).queryByText("Coming soon")).toBeNull();

    fireEvent.click(searchBtn);
    expect(
      new URLSearchParams(window.location.search).get("source"),
    ).toBeNull();
  });

  it.each([
    [
      "pending",
      { data: undefined, isPending: true, isError: false },
      "Checking whether agent reading is available for code connections…",
    ],
    [
      "error",
      { data: undefined, isPending: false, isError: true },
      "Code connections are unavailable because agent reading could not be verified.",
    ],
  ])(
    "keeps Code 25 stable and disables code connections in grid and search while availability is %s",
    (_label, availabilityState, expectedNote) => {
      mockAvailability.mockReturnValue(availabilityState);
      const { container } = renderPage();

      const gridNote = `${expectedNote} SDK and CLI builds above still work.`;
      expect(screen.getByRole("tab", { name: "Code 25" })).toBeInTheDocument();
      expect(screen.getByText(gridNote)).toBeInTheDocument();
      expect(row("GitHub")).toBeDisabled();
      expect(
        container.querySelector('input[type="file"][webkitdirectory]'),
      ).toBeNull();
      expect(
        container.querySelector('input[type="file"][accept*=".zip"]'),
      ).toBeNull();
      expect(
        screen.getByRole("button", { name: "Browse folder" }),
      ).toBeDisabled();
      expect(
        screen.getByRole("button", { name: "Choose a ZIP" }),
      ).toBeDisabled();
      expect(
        within(screen.getByTestId("connect-upload-folder")).getByText(
          expectedNote,
        ),
      ).toBeInTheDocument();

      const supportedGroup = screen.getByRole("group", {
        name: "Supported now · connect via GitHub or folder upload",
      });
      const describedById = supportedGroup.getAttribute("aria-describedby");
      expect(describedById).toBeTruthy();
      expect(document.getElementById(describedById)).toHaveTextContent(
        gridNote,
      );
      for (const item of LIVE_FRAMEWORKS) {
        expect(
          within(supportedGroup).getByRole("button", {
            name: `Connect ${item.name}`,
          }),
        ).toBeDisabled();
      }

      const search = screen.getByRole("textbox", {
        name: "Search ways to connect",
      });
      fireEvent.change(search, { target: { value: "GitHub" } });
      expect(row("GitHub")).toBeDisabled();
      expect(within(row("GitHub")).getByText(expectedNote)).toBeInTheDocument();

      fireEvent.change(search, { target: { value: "LangGraph" } });
      const searchBtn = row("LangGraph");
      expect(searchBtn).toBeDisabled();
      expect(within(searchBtn).getByText(expectedNote)).toBeInTheDocument();
      expect(within(searchBtn).queryByText("Coming soon")).toBeNull();
    },
  );

  it("shows a viewer banner, disables connect/upload actions, and still lets a viewer toggle and copy snippets", async () => {
    auth.role = "Viewer";
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: false,
      canEdit: false,
      canRun: false,
    });
    renderPage();

    expect(screen.getByTestId("connect-agent-viewer-banner")).toHaveTextContent(
      /view-only access/i,
    );

    fireEvent.click(screen.getByRole("button", { name: "Python SDK" }));
    expect(screen.getByText(/from fi import Client/)).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Copy Python SDK snippet" }),
    );
    expect(
      await screen.findByRole("button", { name: "Copied" }),
    ).toBeInTheDocument();

    expect(row("GitHub")).toBeDisabled();
    expect(row("CrewAI")).toBeDisabled();
    expect(
      screen.getByRole("button", { name: "Browse folder" }),
    ).toBeDisabled();
    expect(screen.getByRole("button", { name: "Choose a ZIP" })).toBeDisabled();

    fireEvent.click(row("CrewAI"));
    expect(
      new URLSearchParams(window.location.search).get("source"),
    ).toBeNull();
  });

  it.each(["fw-langgraph", "fw-mastra"])(
    "leaves the drawer closed, UploadDropZone enabled, and GitHub draft untouched on direct ?source=%s deep links",
    (sourceId) => {
      sessionStorage.clear();
      const draft = { stage: "agents", repository: "acme/support-agent" };
      sessionStorage.setItem(
        "agents.connect.github.draft",
        JSON.stringify(draft),
      );

      const { container } = renderPage(
        `/dashboard/agents/connect?source=${sourceId}`,
      );

      expect(screen.queryByRole("button", { name: "Close" })).toBeNull();
      expect(
        screen.queryByRole("button", { name: "Install GitHub App" }),
      ).toBeNull();
      expect(
        container.querySelector('input[type="file"][webkitdirectory]'),
      ).not.toBeNull();
      expect(
        JSON.parse(sessionStorage.getItem("agents.connect.github.draft")),
      ).toEqual(draft);
    },
  );

  it("uploads a dropped folder on the page and opens on the agents in it", async () => {
    sessionStorage.clear();
    mockUpload.mockResolvedValue({ source_id: "src-1" });
    mockStartScan.mockImplementation((_source, { onSuccess }) =>
      onSuccess({ id: "scan-1" }),
    );
    const { container } = renderPage();
    const file = new File(["x"], "main.py");
    Object.defineProperty(file, "webkitRelativePath", {
      value: "agent/main.py",
    });

    fireEvent.change(
      container.querySelector('input[type="file"][webkitdirectory]'),
      {
        target: { files: [file] },
      },
    );

    expect(
      await screen.findByRole(
        "button",
        { name: /^Continue/ },
        { timeout: 5000 },
      ),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Find agents" })).toBeNull();
    await waitFor(() =>
      expect(
        document.querySelectorAll('input[type="file"][webkitdirectory]'),
      ).toHaveLength(1),
    );
    expect(mockStartScan).toHaveBeenCalledTimes(1);
    expect(screen.queryByText("Upload a ZIP")).toBeNull();
  });

  it("titles the drawer Upload a ZIP when a ZIP is dropped on the page", async () => {
    sessionStorage.clear();
    mockUpload.mockResolvedValue({ source_id: "src-zip", file_count: 3 });
    mockStartScan.mockImplementation((_source, { onSuccess }) =>
      onSuccess({ id: "scan-zip" }),
    );
    const { container } = renderPage();

    fireEvent.change(
      container.querySelector('input[type="file"][accept*=".zip"]'),
      {
        target: {
          files: [
            new File(["PK"], "support-desk.zip", { type: "application/zip" }),
          ],
        },
      },
    );

    expect(await screen.findByText("Upload a ZIP")).toBeInTheDocument();
    expect(screen.getByText("support-desk.zip")).toBeInTheDocument();
    expect(screen.getByText(/^ZIP · 3 files · /)).toBeInTheDocument();
  });

  it("titles the drawer Upload a ZIP for a restored ZIP draft that has no kind", async () => {
    sessionStorage.clear();
    sessionStorage.setItem(
      "agents.connect.upload.draft",
      JSON.stringify({
        stage: "pick",
        folder: { name: "data-analyst-agent.zip", sourceId: "src-zip" },
        scanId: "scan-zip",
      }),
    );
    renderPage("/dashboard/agents/connect?source=upload");

    expect(await screen.findByText("Upload a ZIP")).toBeInTheDocument();
    expect(screen.getByText("data-analyst-agent.zip")).toBeInTheDocument();
  });

  it("closes the upload drawer without asking, offers its draft back, and asks before discarding it", async () => {
    sessionStorage.clear();
    const key = "agents.connect.upload.draft";
    sessionStorage.setItem(
      key,
      JSON.stringify({
        stage: "pick",
        folder: { kind: "folder", name: "support-agent", sourceId: "src-1" },
        scanId: "scan-1",
      }),
    );
    renderPage("/dashboard/agents/connect?source=upload");

    fireEvent.click(await screen.findByRole("button", { name: "Close" }));
    const strip = await screen.findByTestId("draft-strip");
    expect(within(strip).getByText("support-agent")).toBeInTheDocument();
    expect(JSON.parse(sessionStorage.getItem(key)).scanId).toBe("scan-1");

    // The row's × asks first, with Cancel focused so Enter keeps the draft.
    fireEvent.click(
      within(strip).getByRole("button", { name: "Discard this folder" }),
    );
    const asked = await screen.findByRole("dialog", {
      name: /Discard changes/,
    });
    expect(within(asked).getByRole("button", { name: "Cancel" })).toHaveFocus();
    fireEvent.click(within(asked).getByRole("button", { name: "Cancel" }));
    expect(JSON.parse(sessionStorage.getItem(key)).scanId).toBe("scan-1");
    await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

    // From inside the drawer, Discard changes asks too, then closes it empty.
    fireEvent.click(within(strip).getByRole("button", { name: "Open" }));
    fireEvent.click(
      await screen.findByRole("button", { name: "Discard changes" }),
    );
    fireEvent.click(
      within(
        await screen.findByRole("dialog", { name: /Discard changes/ }),
      ).getByRole("button", { name: "Discard" }),
    );
    expect(sessionStorage.getItem(key)).toBeNull();
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Close" })).toBeNull(),
    );
    expect(screen.queryByTestId("draft-strip")).toBeNull();
  });

  it("holds the drawer and what is behind it while a folder uploads", async () => {
    sessionStorage.clear();
    mockUpload.mockReturnValue(new Promise(() => {}));
    renderPage("/dashboard/agents/connect?source=upload");
    const file = new File(["x"], "main.py");
    Object.defineProperty(file, "webkitRelativePath", {
      value: "agent/main.py",
    });

    fireEvent.change(
      document.querySelector('input[type="file"][webkitdirectory]'),
      { target: { files: [file] } },
    );

    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Close" })).toBeDisabled(),
    );
    expect(
      screen.getByRole("button", { name: "Back to agents" }),
    ).toBeDisabled();
    expect(row("GitHub")).toBeDisabled();
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(screen.getByRole("button", { name: "Close" })).toBeInTheDocument();
  });

  it("connects Vapi and Retell AI as hosted platforms, nothing coming soon", () => {
    renderPage();

    fireEvent.click(screen.getByRole("tab", { name: /Hosted platforms/ }));

    expect(row("Vapi")).toBeEnabled();
    expect(row("Retell AI")).toBeEnabled();
    expect(screen.queryByText("ElevenLabs")).toBeNull();
    expect(screen.queryByText("Coming soon")).toBeNull();
  });

  it("connects a LiveKit project or a phone number under other ways", () => {
    renderPage();

    fireEvent.click(screen.getByRole("tab", { name: /Other ways/ }));

    expect(row("LiveKit project")).toBeEnabled();
    expect(row("Phone number")).toBeEnabled();
    expect(screen.queryByText("Coming soon")).toBeNull();
  });

  it("opens the chat endpoint form from its link and leaves out the build-only ways", () => {
    renderPage("/dashboard/agents/connect?source=chat_endpoint");

    expect(
      screen.getByRole("textbox", { name: "Endpoint URL" }),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("tab", { name: /Other ways/ }));
    expect(row("Chat endpoint")).toBeEnabled();
    expect(
      screen.queryByRole("button", { name: "Connect Remote CUA endpoint" }),
    ).toBeNull();
    expect(
      screen.queryByRole("button", {
        name: "Connect Website URL (URL-to-Gym)",
      }),
    ).toBeNull();
  });

  it("opens a hosted platform's form in the drawer", () => {
    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /Hosted platforms/ }));

    fireEvent.click(row("Vapi"));

    expect(
      screen.getByRole("textbox", { name: "Assistant ID" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Connect agent" }),
    ).toBeDisabled();
  });

  it("keeps a GitHub draft when a platform drawer opens and closes", () => {
    sessionStorage.clear();
    const draft = { stage: "agents", repository: "acme/support-agent" };
    sessionStorage.setItem(
      "agents.connect.github.draft",
      JSON.stringify(draft),
    );
    renderPage();
    fireEvent.click(screen.getByRole("tab", { name: /Hosted platforms/ }));

    fireEvent.click(row("Vapi"));
    fireEvent.click(screen.getByRole("button", { name: "Close" }));

    expect(
      screen.queryByRole("textbox", { name: "Assistant ID" }),
    ).not.toBeInTheDocument();
    expect(
      JSON.parse(sessionStorage.getItem("agents.connect.github.draft")),
    ).toEqual(draft);
  });

  it("searches every way in and says when nothing matches", () => {
    renderPage();
    const search = screen.getByRole("textbox", {
      name: "Search ways to connect",
    });

    fireEvent.change(search, { target: { value: "voice" } });
    expect(row("Vapi")).toBeInTheDocument();
    expect(row("Phone number")).toBeInTheDocument();

    fireEvent.change(search, { target: { value: "zzz" } });
    expect(screen.getByText(/No way to connect matches/)).toBeInTheDocument();
  });

  it("installs the GitHub App in its own window and stays on this page", () => {
    const popup = { location: {}, closed: false, close: vi.fn() };
    const open = vi.spyOn(window, "open").mockReturnValue(popup);
    renderPage();
    fireEvent.click(row("GitHub"));

    fireEvent.click(screen.getByRole("button", { name: "Install GitHub App" }));
    act(() =>
      mockStartInstall.mock.lastCall[1].onSuccess({
        data: { result: { install_url: "https://github.com/apps/x/new" } },
      }),
    );

    expect(popup.location.href).toBe("https://github.com/apps/x/new");
    expect(mockNavigate).not.toHaveBeenCalled();
    expect(screen.getByText(/Finish in the GitHub window/)).toBeInTheDocument();
    open.mockRestore();
  });

  it("says so when the browser blocks the GitHub window", () => {
    const open = vi.spyOn(window, "open").mockReturnValue(null);
    renderPage();
    fireEvent.click(row("GitHub"));

    fireEvent.click(screen.getByRole("button", { name: "Install GitHub App" }));

    expect(screen.getByText(/blocked the GitHub window/)).toBeInTheDocument();
    expect(mockStartInstall).not.toHaveBeenCalled();
    open.mockRestore();
  });

  it("won't let a viewer connect GitHub or install the GitHub App even on direct ?source=github deep link", async () => {
    auth.role = "Viewer";
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: false,
      canEdit: false,
      canRun: false,
    });
    renderPage("/dashboard/agents/connect?source=github");

    expect(
      screen.getByTestId("connect-agent-viewer-banner"),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("radio", { name: /Connect GitHub/ }),
    ).toBeDisabled();
    expect(
      screen.getByRole("radio", { name: /Paste a repo link/ }),
    ).toBeDisabled();

    const install = screen.getByRole("button", { name: "Install GitHub App" });
    expect(install).toBeDisabled();
    fireEvent.mouseOver(install.parentElement);
    expect(
      await screen.findByText("You don't have permission to connect GitHub."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^Continue/ })).toBeDisabled();
    expect(mockNavigate).not.toHaveBeenCalled();
  });

  it("says why when the install waits for an organization owner", () => {
    renderPage("/dashboard/agents/connect?source=github&github=requested");

    expect(screen.getByText(/has to approve the install/)).toBeInTheDocument();
  });

  it("does not list repositories while the app is suspended", () => {
    mockGitHubConnection.mockReturnValue({
      data: { ...CONNECTION, status: "paused" },
      isLoading: false,
      isError: false,
    });

    renderPage("/dashboard/agents/connect?source=github");

    expect(screen.getByText(/suspended on GitHub/)).toBeInTheDocument();
    expect(mockRepositories).not.toHaveBeenCalled();
  });

  it("picks a repository on its default branch and finds the agents in it", () => {
    mockGitHubConnection.mockReturnValue({
      data: CONNECTION,
      isLoading: false,
      isError: false,
    });
    mockRepositories.mockReturnValue({
      data: [REPOSITORY],
      isFetching: false,
      isError: false,
    });
    mockBranches.mockReturnValue({
      data: [
        { name: "trunk", is_default: true },
        { name: "feature", is_default: false },
      ],
      isFetching: false,
    });
    renderPage("/dashboard/agents/connect?source=github");

    fireEvent.mouseDown(screen.getByPlaceholderText("Choose a repository"));
    fireEvent.click(screen.getByText("acme/support-agent"));

    expect(mockBranches).toHaveBeenLastCalledWith("connection-1", 7, {
      enabled: true,
    });
    expect(screen.getByText("trunk")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Find agents" })).toBeNull();

    expect(mockStartScan).toHaveBeenCalledWith(
      {
        kind: "github",
        repository: "acme/support-agent",
        ref: "trunk",
        visibility: "private",
        installation_id: "4242",
        repository_id: 7,
      },
      expect.any(Object),
    );

    // Branch selector is directly visible side-by-side without clicking Change.
    fireEvent.mouseDown(screen.getByRole("combobox", { name: "Branch" }));
    fireEvent.click(screen.getByRole("option", { name: "feature" }));
    expect(mockStartScan).toHaveBeenLastCalledWith(
      {
        kind: "github",
        repository: "acme/support-agent",
        ref: "feature",
        visibility: "private",
        installation_id: "4242",
        repository_id: 7,
      },
      expect.any(Object),
    );
  });

  it.each(["github", "upload"])(
    "offers to run the agent locally when connecting by %s, closed at first",
    (source) => {
      sessionStorage.clear();
      renderPage(`/dashboard/agents/connect?source=${source}`);

      expect(
        screen.getByRole("button", { name: ALK_TOGGLE_LABEL }),
      ).toHaveAttribute("aria-expanded", "false");
      expect(screen.queryByText("What leaves your machine")).toBeNull();
    },
  );

  it("uses the picked repository's name in the local run command", () => {
    sessionStorage.clear();
    mockGitHubConnection.mockReturnValue({
      data: CONNECTION,
      isLoading: false,
      isError: false,
    });
    mockRepositories.mockReturnValue({
      data: [REPOSITORY],
      isFetching: false,
      isError: false,
    });
    renderPage("/dashboard/agents/connect?source=github");

    fireEvent.click(screen.getByRole("button", { name: ALK_TOGGLE_LABEL }));
    const section = screen.getByTestId("run-with-alk");
    expect(section).toHaveTextContent("--path ./your-repo --count");

    fireEvent.mouseDown(screen.getByPlaceholderText("Choose a repository"));
    fireEvent.click(screen.getByText("acme/support-agent"));
    expect(section).toHaveTextContent("--path ./support-agent --count");
  });

  it("takes a public repository link instead of the app", () => {
    renderPage("/dashboard/agents/connect?source=github");

    fireEvent.click(screen.getByRole("radio", { name: /Paste a repo link/ }));
    fireEvent.change(
      screen.getByPlaceholderText("https://github.com/owner/repo"),
      {
        target: { value: "not a repo" },
      },
    );

    expect(
      screen.getByText("Enter a GitHub link or owner/repo."),
    ).toBeInTheDocument();
    expect(screen.getByText("Paste the repository link")).toBeInTheDocument();
  });

  it("preserves ?projectId and ?projectName from Flow D when picking a connect source", () => {
    renderPage(
      "/dashboard/agents/connect?projectId=p-from-d&projectName=flow-d-proj",
    );

    fireEvent.click(row("GitHub"));
    const params = new URLSearchParams(window.location.search);
    expect(params.get("source")).toBe("github");
    expect(params.get("projectId")).toBe("p-from-d");
    expect(params.get("projectName")).toBe("flow-d-proj");
  });

  it("constrains both framework grids and rows so long names truncate without overflowing at md widths", () => {
    renderPage();

    const supportedGroup = screen.getByRole("group", {
      name: "Supported now · connect via GitHub or folder upload",
    });
    fireEvent.click(screen.getByRole("button", { name: /^Coming soon/ }));
    const soonGroup = screen.getByRole("group", { name: "Coming soon" });
    const collectCss = (rules) =>
      Array.from(rules || [])
        .map((rule) =>
          rule.cssRules
            ? `${rule.cssText}\n${collectCss(rule.cssRules)}`
            : rule.cssText,
        )
        .join("\n");
    const renderedCss = [
      ...Array.from(document.styleSheets).map((sheet) =>
        collectCss(sheet.cssRules),
      ),
      ...Array.from(document.querySelectorAll("style")).map(
        (node) => node.textContent || "",
      ),
    ].join("\n");

    for (const group of [supportedGroup, soonGroup]) {
      const classes = Array.from(group.classList);
      const hasResponsiveMinmax = classes.some((cls) =>
        new RegExp(
          `\\.${cls}[^}]*grid-template-columns:\\s*repeat\\(3,\\s*minmax\\(0,\\s*1fr\\)\\)`,
        ).test(renderedCss),
      );
      expect(hasResponsiveMinmax).toBe(true);
      expect(getComputedStyle(group).gridTemplateColumns).toBe(
        "minmax(0, 1fr)",
      );
    }

    const longSoonRow = within(soonGroup).getByRole("button", {
      name: /^Microsoft Agent Framework/,
    });
    for (const btn of [row("LangGraph"), longSoonRow]) {
      expect(getComputedStyle(btn).minWidth).toMatch(/^0(px)?$/);
      expect(getComputedStyle(btn).maxWidth).toBe("100%");
      expect(getComputedStyle(btn).overflow).toBe("hidden");
    }
  });
});
