import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import ConnectTracingProjectLine, {
  HostedObservabilityRow,
} from "../ConnectTracingProjectLine";
import PlatformConnectFlow from "../PlatformConnectFlow";
import { tracingProjectRequestFields } from "../../connected/detail/autoTracerCatalog";

const mockPost = vi.fn();
const mockPut = vi.fn();
const mockGet = vi.fn();
const mockNavigate = vi.fn();
const mockProjects = vi.hoisted(() => ({ current: [] as unknown[] }));

vi.mock("react-router-dom", async (importOriginal) => {
  const actual = await importOriginal<typeof import("react-router-dom")>();
  return { ...actual, useNavigate: () => mockNavigate };
});

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal<typeof import("src/utils/axios")>();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (...args: unknown[]) => mockGet(...args),
      post: (...args: unknown[]) => mockPost(...args),
      put: (...args: unknown[]) => mockPut(...args),
    },
  };
});

vi.mock("src/api/project/observe-project-list", () => ({
  fetchAllObserveProjects: () => Promise.resolve(mockProjects.current),
}));

vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "Owner" }),
}));

vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useCapabilities: () => ({ data: { voice_provider_import_enabled: true } }),
}));

const enqueueSnackbar = vi.fn();
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args: unknown[]) => enqueueSnackbar(...args),
  useSnackbar: () => ({ enqueueSnackbar }),
}));

const withQuery = (node: React.ReactNode) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>{node}</QueryClientProvider>,
  );
};

beforeEach(() => {
  mockPost.mockReset();
  mockPut.mockReset();
  mockGet.mockReset();
  mockNavigate.mockReset();
  enqueueSnackbar.mockReset();
  mockProjects.current = [
    { id: "p-free", name: "existing-free", linked_agent: null },
    {
      id: "p-other",
      name: "taken-proj",
      linked_agent: { id: "a-other", name: "Billing bot" },
    },
  ];
});

describe("ConnectTracingProjectLine", () => {
  it("defaults to creating a tracing project named after the agent slug and switches between create and existing", async () => {
    const onChange = vi.fn();
    withQuery(
      <ConnectTracingProjectLine
        agentName="Support Bot"
        value={{ mode: "create", projectName: "" }}
        onChange={onChange}
      />,
    );

    const line = screen.getByTestId("connect-tracing-project-line");
    expect(line).toHaveTextContent("Tracing project");
    expect(line).toHaveTextContent("support-bot");
    expect(line).toHaveTextContent("new project");

    fireEvent.click(within(line).getByRole("button", { name: "Change" }));
    fireEvent.click(
      screen.getByRole("radio", { name: /Use an existing project/i }),
    );
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ mode: "existing" }),
    );
  });

  it("offers no tracing project and sends no project fields for it", () => {
    const onChange = vi.fn();
    const view = withQuery(
      <ConnectTracingProjectLine
        agentName="Support Bot"
        value={{ mode: "create", projectName: "" }}
        onChange={onChange}
      />,
    );

    const line = screen.getByTestId("connect-tracing-project-line");
    fireEvent.click(within(line).getByRole("button", { name: "Change" }));
    fireEvent.click(screen.getByRole("radio", { name: /No tracing project/ }));
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ mode: "none" }),
    );

    view.rerender(
      <QueryClientProvider client={new QueryClient()}>
        <ConnectTracingProjectLine
          agentName="Support Bot"
          value={{ mode: "none" }}
          onChange={onChange}
        />
      </QueryClientProvider>,
    );
    expect(
      screen.getByTestId("connect-tracing-project-line"),
    ).toHaveTextContent("None. You can link one later from the agent's page.");
    expect(screen.queryByLabelText("New tracing project name")).toBeNull();
    expect(tracingProjectRequestFields({ mode: "none" })).toEqual({});
  });

  it("uses prefillProjectId prefill from Flow D ?projectId=", () => {
    const onChange = vi.fn();
    withQuery(
      <ConnectTracingProjectLine
        agentName="Support Bot"
        value={{
          mode: "existing",
          projectId: "p-free",
          existingName: "existing-free",
        }}
        prefillProjectId="p-free"
        prefillProjectName="existing-free"
        onChange={onChange}
      />,
    );

    const line = screen.getByTestId("connect-tracing-project-line");
    expect(line).toHaveTextContent("existing-free");
    expect(line).toHaveTextContent("pre-selected for this connection");
  });

  it("explains tracing accurately when code already uses traceAI or OpenTelemetry", () => {
    const onChange = vi.fn();
    const view = withQuery(
      <ConnectTracingProjectLine
        agentName="Recruiting Screener"
        agentKind="code"
        instrumentation="traceai"
        value={{ mode: "create", projectName: "" }}
        onChange={onChange}
      />,
    );

    const line = screen.getByTestId("connect-tracing-project-line");
    expect(line).toHaveTextContent(
      "Its code already uses traceAI. Pick the project it sends to, or create a new one, recruiting-screener.",
    );
    expect(line).not.toHaveTextContent("Traces go to a new project");
    expect(line).not.toHaveTextContent("Its code doesn't send traces yet");

    view.rerender(
      <QueryClientProvider client={new QueryClient()}>
        <ConnectTracingProjectLine
          agentName="Recruiting Screener"
          agentKind="code"
          instrumentation="opentelemetry"
          value={{ mode: "create", projectName: "" }}
          onChange={onChange}
        />
      </QueryClientProvider>,
    );
    expect(line).toHaveTextContent(
      "Its code uses OpenTelemetry. To see its traces here, send them to recruiting-screener, or pick an existing project.",
    );
    expect(line).not.toHaveTextContent("Traces go to a new project");
    expect(line).not.toHaveTextContent("Its code doesn't send traces yet");

    view.rerender(
      <QueryClientProvider client={new QueryClient()}>
        <ConnectTracingProjectLine
          agentName=""
          agentKind="code"
          instrumentation="traceai"
          value={{ mode: "create", projectName: "" }}
          onChange={onChange}
        />
      </QueryClientProvider>,
    );
    expect(line).toHaveTextContent(
      "Its code already uses traceAI. Pick the project it sends to, or create a new project named after the agent.",
    );

    view.rerender(
      <QueryClientProvider client={new QueryClient()}>
        <ConnectTracingProjectLine
          agentName=""
          agentKind="code"
          instrumentation="opentelemetry"
          value={{ mode: "create", projectName: "" }}
          onChange={onChange}
        />
      </QueryClientProvider>,
    );
    expect(line).toHaveTextContent(
      "Its code uses OpenTelemetry. To see its traces here, send them to a new project named after the agent, or pick an existing project.",
    );

    view.rerender(
      <QueryClientProvider client={new QueryClient()}>
        <ConnectTracingProjectLine
          agentName="Recruiting Screener"
          agentKind="livekit"
          instrumentation="traceai"
          value={{ mode: "create", projectName: "" }}
          onChange={onChange}
        />
      </QueryClientProvider>,
    );
    expect(line).toHaveTextContent(
      "Traces go to a new project, recruiting-screener, or pick an existing project.",
    );

    view.rerender(
      <QueryClientProvider client={new QueryClient()}>
        <ConnectTracingProjectLine
          agentName="Recruiting Screener"
          agentKind="code"
          instrumentation="none"
          value={{ mode: "create", projectName: "" }}
          onChange={onChange}
        />
      </QueryClientProvider>,
    );
    expect(line).toHaveTextContent("Its code doesn't send traces yet");
  });
});

describe("HostedObservabilityRow & PlatformConnectFlow", () => {
  it("defaults Vapi Enable observability ON and still reserves a tracing project when switched OFF", async () => {
    mockPost.mockResolvedValue({ data: { agent: { id: "a-vapi" } } });
    withQuery(<PlatformConnectFlow platform="vapi" />);

    const obsRow = screen.getByTestId("hosted-observability-row");
    const toggle = within(obsRow).getByRole("checkbox");
    expect(toggle).toBeChecked();

    // Fill required Vapi fields and toggle observability OFF.
    fireEvent.change(screen.getByRole("textbox", { name: "Agent name" }), {
      target: { value: "Returns line" },
    });
    fireEvent.change(screen.getByRole("textbox", { name: "Assistant ID" }), {
      target: { value: "asst_99" },
    });
    fireEvent.change(screen.getByLabelText("Vapi API key"), {
      target: { value: "sk-vapi" },
    });
    fireEvent.click(toggle);
    expect(toggle).not.toBeChecked();
    expect(obsRow).toHaveTextContent("Off");
    expect(obsRow).toHaveTextContent("returns-line");

    fireEvent.click(screen.getByRole("button", { name: "Connect agent" }));
    await waitFor(() => expect(mockPost).toHaveBeenCalledTimes(1));
    const [, body] = mockPost.mock.calls[0];
    expect(body).toMatchObject({
      provider: "vapi",
      observability_enabled: false,
      reserve_project: true,
    });
  });

  it("prefills ?projectId on PlatformConnectFlow and handles 409 move retry with confirm_move: true", async () => {
    mockPost
      .mockRejectedValueOnce({
        statusCode: 409,
        code: "project_already_linked",
        linked_agent: { id: "a-other", name: "Billing bot" },
        active_poller: false,
      })
      .mockResolvedValueOnce({ data: { agent: { id: "a-new" } } });

    withQuery(
      <PlatformConnectFlow
        platform="vapi"
        prefillProjectId="p-other"
        prefillProjectName="taken-proj"
      />,
    );

    expect(screen.getByTestId("hosted-observability-row")).toHaveTextContent(
      "taken-proj",
    );
    fireEvent.change(screen.getByRole("textbox", { name: "Agent name" }), {
      target: { value: "Returns line" },
    });
    fireEvent.change(screen.getByRole("textbox", { name: "Assistant ID" }), {
      target: { value: "asst_99" },
    });
    fireEvent.change(screen.getByLabelText("Vapi API key"), {
      target: { value: "sk-vapi" },
    });

    fireEvent.click(screen.getByRole("button", { name: "Connect agent" }));
    const moveBanner = await screen.findByTestId(
      "connect-project-conflict-move",
    );
    expect(moveBanner).toHaveTextContent("Billing bot");

    fireEvent.click(
      within(moveBanner).getByRole("button", { name: "Move project here" }),
    );
    await waitFor(() => expect(mockPost).toHaveBeenCalledTimes(2));
    expect(mockPost.mock.calls[1][1]).toMatchObject({
      production_project_id: "p-other",
      confirm_move: true,
    });
  });

  it("offers no tracing project on a hosted agent only while observability is off", () => {
    const onProjectChange = vi.fn();
    const onObsChange = vi.fn();
    const row = (enabled: boolean, mode: "create" | "none") => (
      <QueryClientProvider client={new QueryClient()}>
        <HostedObservabilityRow
          agentName="Claims Desk"
          observabilityEnabled={enabled}
          onObservabilityChange={onObsChange}
          value={{ mode, projectName: "" }}
          onChange={onProjectChange}
        />
      </QueryClientProvider>
    );
    const view = render(row(true, "create"));
    fireEvent.click(screen.getByRole("button", { name: "Change project" }));
    expect(
      screen.queryByRole("radio", { name: /No tracing project/ }),
    ).toBeNull();

    view.rerender(row(false, "none"));
    expect(screen.getByTestId("hosted-observability-row")).toHaveTextContent(
      "Off. No tracing project is linked.",
    );
    expect(
      screen.getByRole("radio", { name: /No tracing project/ }),
    ).toBeChecked();

    fireEvent.click(screen.getByRole("checkbox"));
    expect(onProjectChange).toHaveBeenCalledWith({
      mode: "create",
      projectName: "",
    });
    expect(onObsChange).toHaveBeenCalledWith(true);
  });

  it("renders HostedObservabilityRow inline Change editor", () => {
    const onProjectChange = vi.fn();
    const onObsChange = vi.fn();
    withQuery(
      <HostedObservabilityRow
        agentName="Claims Desk"
        observabilityEnabled={false}
        onObservabilityChange={onObsChange}
        value={{ mode: "create", projectName: "" }}
        onChange={onProjectChange}
      />,
    );

    const row = screen.getByTestId("hosted-observability-row");
    expect(row).toHaveTextContent("claims-desk");
    fireEvent.click(
      within(row).getByRole("button", { name: "Change project" }),
    );
    expect(screen.getByText("Create a new project")).toBeInTheDocument();
  });
});
