import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import axios from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import {
  AGENT_ENVIRONMENTS,
  CODE_AGENT_DETAIL,
  CODE_VERSION_DETAIL,
  HOSTED_AGENT_DETAIL,
  HOSTED_VERSION_DETAIL,
} from "src/api/agents/_fixtures/agentDetail";
import AgentConnectionsTab from "../AgentConnectionsTab";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn(), put: vi.fn(), delete: vi.fn() },
  endpoints: {
    agentDefinitions: {
      detail: (id: string) => `/simulate/agent-definitions/${id}/`,
      versionDetail: (id: string, v: string) =>
        `/simulate/agent-definitions/${id}/versions/${v}/`,
      changeVersion: (id: string) =>
        `/simulate/agent-definitions/${id}/versions/change/`,
      edit: (id: string) => `/simulate/agent-definitions/${id}/edit/`,
      versions: (id: string) => `/simulate/agent-definitions/${id}/versions/`,
      deleteOne: (id: string) => `/simulate/agent-definitions/${id}/delete/`,
    },
    project: {
      list: "/tracer/project/list/",
      getCodeBlockTracer: "/tracer/code-block/",
    },
    harnessEnvironments: {
      list: "/simulate/api/harness-environments/",
    },
  },
}));

vi.mock("src/api/simulate-environments/harnessEnvironments", () => ({
  listHarnessEnvironments: vi.fn(),
}));

import { listHarnessEnvironments } from "src/api/simulate-environments/harnessEnvironments";

const auth = { role: "Owner" };
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => auth }));

const enqueueSnackbar = vi.fn();
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal<typeof import("notistack")>()),
  enqueueSnackbar: (...args: unknown[]) => enqueueSnackbar(...args),
  useSnackbar: () => ({ enqueueSnackbar }),
}));

const renderTab = (agentId: string) => {
  const client = new QueryClient({
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter
        initialEntries={[`/dashboard/agents/connected/${agentId}/connections`]}
      >
        <Routes>
          <Route
            path="/dashboard/agents/connected/:agentId/connections"
            element={<AgentConnectionsTab />}
          />
          <Route
            path="/dashboard/agents/connected"
            element={<div data-testid="connected-list" />}
          />
          <Route
            path="/dashboard/agents/connected/:agentId/definition"
            element={<div data-testid="definition-tab" />}
          />
          <Route
            path="/dashboard/agents/connected/:agentId/versions"
            element={<div data-testid="versions-tab" />}
          />
          <Route
            path="/dashboard/simulate/environments/:envId"
            element={<div data-testid="env-detail" />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
};

const serveAgent = (
  detail: Record<string, unknown>,
  versionDetail: Record<string, unknown> | null = null,
  envsResponse: Record<string, unknown> = {
    count: 0,
    total_pages: 1,
    current_page: 1,
    results: [],
  },
  versionsList: Record<string, unknown>[] = [],
) => {
  (axios.get as ReturnType<typeof vi.fn>).mockImplementation((url: string) => {
    if (url.endsWith("/versions/")) {
      return Promise.resolve({
        data: { count: versionsList.length, next: null, results: versionsList },
      });
    }
    if (url.includes("/versions/")) {
      return Promise.resolve({ data: versionDetail ?? {} });
    }
    if (url.includes("/tracer/project/list/")) {
      return Promise.resolve({ data: { result: [] } });
    }
    return Promise.resolve({ data: detail });
  });
  (listHarnessEnvironments as ReturnType<typeof vi.fn>).mockResolvedValue(
    envsResponse,
  );
};

beforeEach(() => {
  vi.clearAllMocks();
  auth.role = "Owner";
});

describe("AgentConnectionsTab", () => {
  it("renders hosted Vapi agent reach, masked key, Replace key via versions/change, Sync now, and Move…", async () => {
    serveAgent(
      {
        ...HOSTED_AGENT_DETAIL,
        api_key: "sk-a...9f2c",
        observe_project: {
          id: "proj-1",
          name: "Northwind support",
          has_traces: true,
        },
        observability_enabled: true,
      },
      HOSTED_VERSION_DETAIL,
    );
    (axios.post as ReturnType<typeof vi.fn>).mockResolvedValue({
      data: {
        created: true,
        up_to_date: false,
        version: { version_name_display: "v3" },
      },
    });

    renderTab(HOSTED_AGENT_DETAIL.id);

    const reach = await screen.findByTestId("connections-reach-row");
    expect(reach).toHaveTextContent("Vapi API");
    expect(reach).toHaveTextContent(HOSTED_AGENT_DETAIL.assistant_id);

    const keyRow = screen.getByTestId("connections-key-row");
    expect(keyRow).toHaveTextContent("sk-a...9f2c");
    expect(keyRow).toHaveTextContent("never shown in full");
    expect(screen.getByTestId("connections-move-row")).toBeInTheDocument();

    // Linked tracing project (F4)
    const tracingRow = screen.getByTestId("connections-tracing-row");
    expect(tracingRow).toHaveTextContent("Northwind support");
    expect(tracingRow).toHaveTextContent("linked through its call logs");
    expect(
      within(tracingRow).getByRole("link", { name: "Open in Observe" }),
    ).toBeInTheDocument();
    expect(
      within(tracingRow).getByRole("link", { name: "View issues" }),
    ).toBeInTheDocument();

    // Replace key calls POST /versions/change/ kind=credentials
    fireEvent.click(screen.getByTestId("connections-replace-key-button"));
    const keyInput = await screen.findByTestId("replace-api-key-input");
    fireEvent.change(keyInput, {
      target: { value: "vapi-secret-replacement" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Replace key" }));

    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        `/simulate/agent-definitions/${HOSTED_AGENT_DETAIL.id}/versions/change/`,
        {
          kind: "credentials",
          secret_values: { VAPI_API_KEY: "vapi-secret-replacement" },
        },
      ),
    );
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      expect.stringContaining("Saved as v3"),
      { variant: "success" },
    );

    // Sync now calls POST /versions/change/ kind=sync
    fireEvent.click(screen.getByTestId("connections-sync-action"));
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        `/simulate/agent-definitions/${HOSTED_AGENT_DETAIL.id}/versions/change/`,
        { kind: "sync" },
      ),
    );
  });

  it("renders LiveKit hosted agent reach with server URL and LiveKit Move…", async () => {
    const lkDetail = {
      ...HOSTED_AGENT_DETAIL,
      id: "lk-agent-1",
      provider: "livekit_bridge",
      source: "livekit",
      assistant_id: "",
      livekit_url: "wss://voice.example.livekit.cloud",
      livekit_agent_name: "returns-line-agent",
      livekit_api_key: "APIa...9z2x",
    };
    serveAgent(lkDetail, {
      ...HOSTED_VERSION_DETAIL,
      configuration_snapshot: {
        provider: "livekit_bridge",
        livekit_url: "wss://voice.example.livekit.cloud",
        livekit_agent_name: "returns-line-agent",
        livekit_api_key: "APIa...9z2x",
      },
    });

    renderTab(lkDetail.id);

    const reach = await screen.findByTestId("connections-reach-row");
    expect(reach).toHaveTextContent("LiveKit");
    expect(reach).toHaveTextContent("returns-line-agent");
    expect(screen.getByTestId("connections-livekit-url-row")).toHaveTextContent(
      "wss://voice.example.livekit.cloud",
    );
    expect(screen.getByTestId("connections-masked-key")).toHaveTextContent(
      "APIa...9z2x",
    );
    expect(screen.getByTestId("connections-move-button")).toBeEnabled();
  });

  it("renders GitHub code agent with repo, separate branch, commit, Definition Environment values link, Project row, no Move…, and named delete blockers", async () => {
    serveAgent(
      {
        ...CODE_AGENT_DETAIL,
        environment_count: 2,
        tested_by_environment: true,
        source_check_interval_seconds: 300,
        source_checked_at: null,
      },
      CODE_VERSION_DETAIL,
      AGENT_ENVIRONMENTS,
    );

    renderTab(CODE_AGENT_DETAIL.id);

    const reach = await screen.findByTestId("connections-reach-row");
    expect(reach).toHaveTextContent("Hosted sandbox");
    const repoRow = await screen.findByTestId("connections-repo-row");
    expect(repoRow).toHaveTextContent("github.com/acme/uber-voice-agent");
    expect(repoRow).not.toHaveTextContent("main");
    expect(screen.getByTestId("connections-branch-row")).toHaveTextContent(
      "main",
    );
    expect(screen.getByTestId("connections-commit-row")).toHaveTextContent(
      CODE_VERSION_DETAIL.source.commit_sha,
    );
    const lastCheckedRow = screen.getByTestId("connections-last-checked-row");
    expect(lastCheckedRow).toHaveTextContent(/Synced /);
    expect(lastCheckedRow).not.toHaveTextContent("Not synced yet");

    const valuesRow = screen.getByTestId("connections-values-link-row");
    expect(valuesRow).toHaveTextContent(
      "Stored encrypted by name under Environment values on the Definition tab — never shown in full.",
    );
    expect(screen.queryByTestId("connections-move-row")).toBeNull();

    // Unlinked tracing project (F1) with non-duplicate Project row label
    const tracingRow = screen.getByTestId("connections-tracing-row");
    expect(tracingRow).toHaveTextContent("Project");
    expect(tracingRow).not.toHaveTextContent("Tracing project");
    expect(tracingRow).toHaveTextContent("Not linked");
    expect(screen.getByTestId("connections-tracing-link")).toBeInTheDocument();

    // Named delete blockers (E7, AC 16)
    const blockerText = await screen.findByTestId("delete-blocked-reason");
    expect(blockerText).toHaveTextContent(
      "Tested by ride-voice-agent and Refund edge cases. Delete those environments first.",
    );
    const links = screen.getByTestId("delete-blocker-links");
    expect(
      within(links).getByRole("link", { name: "ride-voice-agent" }),
    ).toHaveAttribute("href", "/dashboard/simulate/environments/e5391b8a");
    expect(screen.getByTestId("connections-delete-button")).toBeDisabled();

    fireEvent.click(
      within(valuesRow).getByRole("button", { name: "Manage values" }),
    );
    expect(await screen.findByTestId("definition-tab")).toBeInTheDocument();
  });

  it("shows Reading v1… and repo details from the reading version before an active version exists", async () => {
    serveAgent(
      {
        ...CODE_AGENT_DETAIL,
        active_version: null,
        source_check_interval_seconds: 300,
        source_checked_at: null,
      },
      null,
      undefined,
      [
        {
          ...CODE_VERSION_DETAIL,
          is_active: false,
          preflight_status: "pending",
          check_step: "reading",
        },
      ],
    );

    renderTab(CODE_AGENT_DETAIL.id);

    expect(
      await screen.findByTestId("connections-current-version"),
    ).toHaveTextContent("Reading v1…");
    expect(screen.getByTestId("connections-repo-row")).toHaveTextContent(
      "github.com/acme/uber-voice-agent",
    );
    expect(screen.getByTestId("connections-branch-row")).toHaveTextContent(
      "main",
    );
    expect(screen.getByTestId("connections-commit-row")).toHaveTextContent(
      CODE_VERSION_DETAIL.source.commit_sha,
    );
    expect(
      screen.getByTestId("connections-last-checked-row"),
    ).toHaveTextContent("Not synced yet");
  });

  it("renders Code upload agent with Upload new version action and no Sync or Move…", async () => {
    serveAgent(
      {
        ...CODE_AGENT_DETAIL,
        id: "upload-1",
        source: "archive",
        environment_count: 0,
        tested_by_environment: false,
      },
      {
        ...CODE_VERSION_DETAIL,
        source: { kind: "archive", archive_artifact_id: "arch_abcdef123456" },
      },
    );

    renderTab("upload-1");

    const reach = await screen.findByTestId("connections-reach-row");
    expect(reach).toHaveTextContent("Hosted sandbox");
    expect(
      screen.getByTestId("connections-upload-source-row"),
    ).toHaveTextContent("Code upload");
    expect(screen.queryByTestId("connections-move-row")).toBeNull();
    expect(screen.getByTestId("connections-sync-action")).toHaveTextContent(
      "Upload new version",
    );
  });

  it.each([
    ["voice", "Calls", "Inbound · Agent speaks first"],
    ["text", "Chat", "Inbound · Agent writes first"],
  ])("names a %s agent's direction row %s", async (agentType, label, value) => {
    serveAgent({
      ...HOSTED_AGENT_DETAIL,
      agent_type: agentType,
      inbound: true,
      target_speaks_first: true,
    });

    renderTab(HOSTED_AGENT_DETAIL.id);

    expect(await screen.findByText(value)).toBeInTheDocument();
    expect(screen.getByText(label, { exact: true })).toBeInTheDocument();
    expect(
      screen.queryByText(label === "Chat" ? "Calls" : "Chat", { exact: true }),
    ).toBeNull();
  });

  it("renders Phone agent reach with phone number and no Move…", async () => {
    serveAgent({
      ...HOSTED_AGENT_DETAIL,
      id: "phone-1",
      provider: "others",
      source: "phone",
      assistant_id: null,
      contact_number: "+14155550199",
    });

    renderTab("phone-1");

    const reach = await screen.findByTestId("connections-reach-row");
    expect(reach).toHaveTextContent("Phone call");
    expect(reach).toHaveTextContent("+14155550199");
    expect(screen.queryByTestId("connections-move-row")).toBeNull();
  });

  it("allows inline endpoint URL Edit via PUT /edit/ (D10) and validates scheme", async () => {
    const endpointAgent = {
      ...HOSTED_AGENT_DETAIL,
      id: "endpoint-1",
      agent_type: "text",
      agent_kind: "endpoint",
      provider: "others",
      source: null,
      assistant_id: null,
      contact_number: null,
      websocket_url: "https://orders.example.com/v1/chat",
    };
    serveAgent(endpointAgent);
    (axios.put as ReturnType<typeof vi.fn>).mockResolvedValue({ data: {} });

    renderTab(endpointAgent.id);

    const reach = await screen.findByTestId("connections-reach-row");
    expect(reach).toHaveTextContent("https://orders.example.com/v1/chat");
    expect(screen.queryByTestId("connections-move-row")).toBeNull();

    fireEvent.click(screen.getByTestId("connections-endpoint-edit"));
    const input = screen.getByTestId("connections-endpoint-input");

    // Reject invalid URL
    fireEvent.change(input, { target: { value: "not-a-url" } });
    fireEvent.click(screen.getByTestId("connections-endpoint-save"));
    expect(
      await screen.findByText(
        "Enter a valid http:// or https:// endpoint URL.",
      ),
    ).toBeInTheDocument();
    expect(axios.put).not.toHaveBeenCalled();

    // Save valid URL
    fireEvent.change(input, {
      target: { value: "https://orders.example.com/v2/chat" },
    });
    fireEvent.click(screen.getByTestId("connections-endpoint-save"));
    await waitFor(() =>
      expect(axios.put).toHaveBeenCalledWith(
        `/simulate/agent-definitions/${endpointAgent.id}/edit/`,
        { websocket_url: "https://orders.example.com/v2/chat" },
      ),
    );
  });

  it("requires re-entering the API key when changing host on an authenticated endpoint agent and saves both", async () => {
    const endpointAgent = {
      ...HOSTED_AGENT_DETAIL,
      id: "endpoint-keyed-1",
      agent_type: "text",
      agent_kind: "endpoint",
      provider: "others",
      source: null,
      assistant_id: null,
      contact_number: null,
      api_key: "sk-a...9f2c",
      websocket_url: "https://orders.example.com/v1/chat",
    };
    serveAgent(endpointAgent);
    (axios.put as ReturnType<typeof vi.fn>).mockResolvedValue({ data: {} });

    renderTab(endpointAgent.id);

    await screen.findByTestId("connections-reach-row");
    fireEvent.click(screen.getByTestId("connections-endpoint-edit"));
    const urlInput = screen.getByTestId("connections-endpoint-input");

    fireEvent.change(urlInput, {
      target: { value: "https://orders.example.com/v2/chat" },
    });
    expect(
      screen.queryByTestId("connections-endpoint-api-key-input"),
    ).toBeNull();

    fireEvent.change(urlInput, {
      target: { value: "https://api.example.com/v1/chat/completions" },
    });
    const apiKeyInput = screen.getByTestId(
      "connections-endpoint-api-key-input",
    );
    expect(apiKeyInput).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("connections-endpoint-save"));
    expect(
      await screen.findByText(
        'Enter the API key for this endpoint, or select "Continue without an API key".',
      ),
    ).toBeInTheDocument();
    expect(axios.put).not.toHaveBeenCalled();

    fireEvent.change(apiKeyInput, {
      target: { value: "sk-fresh-endpoint-key" },
    });
    fireEvent.click(screen.getByTestId("connections-endpoint-save"));

    await waitFor(() =>
      expect(axios.put).toHaveBeenCalledWith(
        `/simulate/agent-definitions/${endpointAgent.id}/edit/`,
        {
          websocket_url: "https://api.example.com/v1/chat/completions",
          api_key: "sk-fresh-endpoint-key",
        },
      ),
    );
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Endpoint URL and API key saved.",
      { variant: "success" },
    );
  });

  it("allows moving an authenticated endpoint agent to a new host without an API key", async () => {
    const endpointAgent = {
      ...HOSTED_AGENT_DETAIL,
      id: "endpoint-keyed-clear",
      agent_type: "text",
      agent_kind: "endpoint",
      provider: "others",
      source: null,
      assistant_id: null,
      contact_number: null,
      api_key: "sk-a...9f2c",
      websocket_url: "https://orders.example.com/v1/chat",
    };
    serveAgent(endpointAgent);
    (axios.put as ReturnType<typeof vi.fn>).mockResolvedValue({ data: {} });

    renderTab(endpointAgent.id);

    await screen.findByTestId("connections-reach-row");
    fireEvent.click(screen.getByTestId("connections-endpoint-edit"));
    fireEvent.change(screen.getByTestId("connections-endpoint-input"), {
      target: { value: "https://public.example.com/v1/chat" },
    });

    const apiKeyInput = screen.getByTestId(
      "connections-endpoint-api-key-input",
    );
    fireEvent.click(screen.getByTestId("connections-endpoint-clear-key"));
    expect(apiKeyInput).toBeDisabled();

    fireEvent.click(screen.getByTestId("connections-endpoint-save"));

    await waitFor(() =>
      expect(axios.put).toHaveBeenCalledWith(
        `/simulate/agent-definitions/${endpointAgent.id}/edit/`,
        {
          websocket_url: "https://public.example.com/v1/chat",
          api_key: "",
        },
      ),
    );
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Endpoint URL saved without an API key.",
      { variant: "success" },
    );
  });

  it("shows endpoint save errors inline without firing a duplicate global toast and recovers if backend requests key re-entry", async () => {
    const endpointAgent = {
      ...HOSTED_AGENT_DETAIL,
      id: "endpoint-fallback-key",
      agent_type: "text",
      agent_kind: "endpoint",
      provider: "others",
      source: null,
      assistant_id: null,
      contact_number: null,
      api_key: "",
      websocket_url: "https://orders.example.com/v1/chat",
    };
    serveAgent(endpointAgent);
    const reentryError = {
      statusCode: 400,
      message:
        "Enter the API key again to change where the endpoint URL connects.",
      result:
        "Enter the API key again to change where the endpoint URL connects.",
    };
    (axios.put as ReturnType<typeof vi.fn>)
      .mockRejectedValueOnce(reentryError)
      .mockResolvedValueOnce({ data: {} });

    renderTab(endpointAgent.id);

    await screen.findByTestId("connections-reach-row");
    fireEvent.click(screen.getByTestId("connections-endpoint-edit"));
    fireEvent.change(screen.getByTestId("connections-endpoint-input"), {
      target: { value: "https://api.example.com/v1/chat" },
    });
    expect(
      screen.queryByTestId("connections-endpoint-api-key-input"),
    ).toBeNull();

    fireEvent.click(screen.getByTestId("connections-endpoint-save"));

    expect(
      await screen.findByTestId("connections-endpoint-error"),
    ).toHaveTextContent(
      "Enter the API key again to change where the endpoint URL connects.",
    );
    expect(enqueueSnackbar).not.toHaveBeenCalled();

    const apiKeyInput = screen.getByTestId(
      "connections-endpoint-api-key-input",
    );
    fireEvent.change(apiKeyInput, {
      target: { value: "sk-recovered-key" },
    });
    fireEvent.click(screen.getByTestId("connections-endpoint-save"));

    await waitFor(() =>
      expect(axios.put).toHaveBeenLastCalledWith(
        `/simulate/agent-definitions/${endpointAgent.id}/edit/`,
        {
          websocket_url: "https://api.example.com/v1/chat",
          api_key: "sk-recovered-key",
        },
      ),
    );
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Endpoint URL and API key saved.",
      { variant: "success" },
    );
  });

  it("shows a chat endpoint's transport and masked key", async () => {
    const endpointAgent = {
      ...HOSTED_AGENT_DETAIL,
      id: "endpoint-key",
      agent_type: "text",
      agent_kind: "endpoint",
      provider: "others",
      source: "chat_endpoint",
      assistant_id: null,
      contact_number: null,
      api_key: "sk-a...9f2c",
      websocket_url: "wss://orders.example.com/v1/socket",
      active_version: { id: "endpoint-key-v1", version_number: 1 },
    };
    const version = {
      id: "endpoint-key-v1",
      version_number: 1,
      chat_transport: "websocket",
    };
    serveAgent(endpointAgent, version, undefined, [version]);

    renderTab(endpointAgent.id);

    expect(
      await screen.findByTestId("connections-transport-row"),
    ).toHaveTextContent("TransportWebSocket");
    expect(
      screen.getByTestId("connections-endpoint-key-row"),
    ).toHaveTextContent("API keysk-a...9f2c");
    expect(screen.queryByTestId("connections-key-row")).toBeNull();
  });

  it("resets inline endpoint editor draft and errors when cancelled and reopened", async () => {
    const endpointAgent = {
      ...HOSTED_AGENT_DETAIL,
      id: "endpoint-reset",
      agent_type: "text",
      agent_kind: "endpoint",
      provider: "others",
      source: null,
      assistant_id: null,
      contact_number: null,
      api_key: "sk-a...9f2c",
      websocket_url: "https://orders.example.com/v1/chat",
    };
    serveAgent(endpointAgent);

    renderTab(endpointAgent.id);

    await screen.findByTestId("connections-reach-row");
    fireEvent.click(screen.getByTestId("connections-endpoint-edit"));
    fireEvent.change(screen.getByTestId("connections-endpoint-input"), {
      target: { value: "not-a-url" },
    });
    fireEvent.click(screen.getByTestId("connections-endpoint-save"));
    expect(
      await screen.findByTestId("connections-endpoint-error"),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByTestId("connections-endpoint-edit"));

    expect(screen.getByTestId("connections-endpoint-input")).toHaveValue(
      "https://orders.example.com/v1/chat",
    );
    expect(screen.queryByTestId("connections-endpoint-error")).toBeNull();
    expect(
      screen.queryByTestId("connections-endpoint-api-key-input"),
    ).toBeNull();
  });

  it("keeps ws and wss for an agent connected over WebSocket and refuses http", async () => {
    const endpointAgent = {
      ...HOSTED_AGENT_DETAIL,
      id: "endpoint-socket",
      agent_type: "text",
      agent_kind: "endpoint",
      provider: "others",
      source: null,
      assistant_id: null,
      contact_number: null,
      api_key: "",
      websocket_url: "wss://orders.example.com/v1/socket",
    };
    serveAgent(endpointAgent);
    (axios.put as ReturnType<typeof vi.fn>).mockResolvedValue({ data: {} });

    renderTab(endpointAgent.id);

    await screen.findByTestId("connections-reach-row");
    fireEvent.click(screen.getByTestId("connections-endpoint-edit"));
    const input = screen.getByTestId("connections-endpoint-input");
    fireEvent.change(input, {
      target: { value: "https://orders.example.com/v2/socket" },
    });
    fireEvent.click(screen.getByTestId("connections-endpoint-save"));
    expect(
      await screen.findByText("Enter a valid ws:// or wss:// endpoint URL."),
    ).toBeInTheDocument();
    expect(axios.put).not.toHaveBeenCalled();

    fireEvent.change(input, {
      target: { value: "wss://orders.example.com/v2/socket" },
    });
    fireEvent.click(screen.getByTestId("connections-endpoint-save"));
    await waitFor(() =>
      expect(axios.put).toHaveBeenCalledWith(
        `/simulate/agent-definitions/${endpointAgent.id}/edit/`,
        { websocket_url: "wss://orders.example.com/v2/socket" },
      ),
    );
  });

  it("toasts a save that fails after the editor has closed", async () => {
    const endpointAgent = {
      ...HOSTED_AGENT_DETAIL,
      id: "endpoint-left",
      agent_type: "text",
      agent_kind: "endpoint",
      provider: "others",
      source: null,
      assistant_id: null,
      contact_number: null,
      api_key: "",
      websocket_url: "https://orders.example.com/v1/chat",
    };
    serveAgent(endpointAgent);
    let fail: (reason: unknown) => void = () => {};
    (axios.put as ReturnType<typeof vi.fn>).mockReturnValue(
      new Promise((_, reject) => {
        fail = reject;
      }),
    );

    const view = renderTab(endpointAgent.id);

    await screen.findByTestId("connections-reach-row");
    fireEvent.click(screen.getByTestId("connections-endpoint-edit"));
    fireEvent.change(screen.getByTestId("connections-endpoint-input"), {
      target: { value: "https://orders.example.com/v2/chat" },
    });
    fireEvent.click(screen.getByTestId("connections-endpoint-save"));
    await waitFor(() => expect(axios.put).toHaveBeenCalled());

    view.unmount();
    fail({
      statusCode: 400,
      message: "Endpoint refused.",
      result: "Endpoint refused.",
    });

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith("Endpoint refused.", {
        variant: "error",
      }),
    );
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
  });

  it("locks the endpoint URL edit for an endpoint agent an environment manages", async () => {
    const endpointAgent = {
      ...HOSTED_AGENT_DETAIL,
      id: "endpoint-managed",
      agent_type: "text",
      agent_kind: "endpoint",
      provider: "others",
      source: null,
      assistant_id: null,
      contact_number: null,
      websocket_url: "https://orders.example.com/v1/chat",
      managed_by_environment: true,
    };
    serveAgent(endpointAgent);

    renderTab(endpointAgent.id);

    const edit = await screen.findByTestId("connections-endpoint-edit");
    expect(edit).toBeDisabled();
    expect(
      screen.getByTestId("connections-managed-banner"),
    ).toBeInTheDocument();
    fireEvent.click(edit);
    expect(screen.queryByTestId("connections-endpoint-input")).toBeNull();
    expect(axios.put).not.toHaveBeenCalled();
  });

  it("allows deleting an unblocked agent after confirmation", async () => {
    serveAgent({
      ...HOSTED_AGENT_DETAIL,
      environment_count: 0,
      tested_by_environment: false,
    });
    (axios.delete as ReturnType<typeof vi.fn>).mockResolvedValue({
      data: { message: "ok" },
    });

    renderTab(HOSTED_AGENT_DETAIL.id);

    const deleteBtn = await screen.findByTestId("connections-delete-button");
    expect(deleteBtn).toBeEnabled();
    fireEvent.click(deleteBtn);

    const dialog = await screen.findByRole("dialog");
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));

    await waitFor(() =>
      expect(axios.delete).toHaveBeenCalledWith(
        `/simulate/agent-definitions/${HOSTED_AGENT_DETAIL.id}/delete/`,
      ),
    );
    expect(await screen.findByTestId("connected-list")).toBeInTheDocument();
  });

  it("locks mutating controls for workspace viewers", async () => {
    auth.role = "workspace_viewer";
    serveAgent(HOSTED_AGENT_DETAIL, HOSTED_VERSION_DETAIL);

    renderTab(HOSTED_AGENT_DETAIL.id);

    expect(
      await screen.findByTestId("connections-replace-key-button"),
    ).toBeDisabled();
    expect(screen.getByTestId("connections-move-button")).toBeDisabled();
    expect(screen.getByTestId("connections-sync-action")).toBeDisabled();
    expect(screen.getByTestId("connections-tracing-link")).toBeDisabled();
    expect(screen.getByTestId("connections-delete-button")).toBeDisabled();
  });

  it("locks observability toggle and tracing project link buttons for environment-managed agents", async () => {
    serveAgent(
      { ...HOSTED_AGENT_DETAIL, managed_by_environment: true },
      HOSTED_VERSION_DETAIL,
    );

    renderTab(HOSTED_AGENT_DETAIL.id);

    expect(
      await screen.findByTestId("connections-tracing-link"),
    ).toBeDisabled();
    expect(
      screen.getByRole("checkbox", { name: "Observability" }),
    ).toBeDisabled();
  });
});
