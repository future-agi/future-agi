import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { handleError } from "src/utils/queryErrorHandler";
import useSimulationAccess from "src/sections/simulate/environments/hooks/useSimulationAccess";
import PlatformConnectFlow from "../PlatformConnectFlow";

const mockNavigate = vi.fn();
const mockPost = vi.fn();

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return { ...actual, useNavigate: () => mockNavigate };
});

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, post: (...args) => mockPost(...args) },
  };
});

const enqueueSnackbar = vi.fn();
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => enqueueSnackbar(...args),
  useSnackbar: () => ({ enqueueSnackbar }),
}));

const auth = vi.hoisted(() => ({ role: "Member" }));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: auth.role }),
}));

const capabilities = vi.hoisted(() => ({ data: undefined }));
vi.mock("src/hooks/useCapabilities", async (importOriginal) => ({
  ...(await importOriginal()),
  useCapabilities: () => ({ data: capabilities.data }),
}));

const renderFlow = (platform) =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({
          mutationCache: new MutationCache({ onError: handleError }),
          defaultOptions: { mutations: { retry: false } },
        })
      }
    >
      <PlatformConnectFlow platform={platform} />
    </QueryClientProvider>,
  );

const type = (name, value) =>
  fireEvent.change(screen.getByRole("textbox", { name }), {
    target: { value },
  });
const typeSecret = (label, value) =>
  fireEvent.change(screen.getByLabelText(label), { target: { value } });
const connect = () => screen.getByRole("button", { name: "Connect agent" });
const fillVapi = () => {
  type("Agent name", "Returns line");
  type("Assistant ID", "asst_123");
  typeSecret("Vapi API key", "sk-test");
};

describe("PlatformConnectFlow", () => {
  beforeEach(() => {
    auth.role = "Member";
    capabilities.data = { voice_provider_import_enabled: true };
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: true,
      canEdit: true,
      canRun: true,
    });
    mockNavigate.mockReset();
    mockPost.mockReset();
    enqueueSnackbar.mockReset();
  });

  it.each([
    ["on where call import can be turned on", true, true],
    ["off where it can't, which the server would refuse", false, false],
    ["on while the deployment's answer is unknown", undefined, true],
  ])(
    "sends the untouched Vapi form with observability %s",
    async (_case, importEnabled, sent) => {
      capabilities.data =
        importEnabled === undefined
          ? undefined
          : { voice_provider_import_enabled: importEnabled };
      mockPost.mockResolvedValue({ data: { agent: { id: "agent-7" } } });
      renderFlow("vapi");

      const toggle = screen.getByRole("checkbox", {
        name: "Enable observability",
      });
      expect(toggle.checked).toBe(sent);
      expect(toggle.disabled).toBe(!sent);
      expect(
        screen.queryAllByText(/COLLECTOR_SERVICE_GRANTS_ENABLED=true/),
      ).toHaveLength(sent ? 0 : 1);

      fillVapi();
      fireEvent.click(connect());

      await waitFor(() => expect(mockPost).toHaveBeenCalled());
      expect(mockPost.mock.calls[0][1].observability_enabled).toBe(sent);
    },
  );

  it("saves a Vapi assistant to Agents and opens it", async () => {
    mockPost.mockResolvedValue({ data: { agent: { id: "agent-7" } } });
    renderFlow("vapi");

    expect(connect()).toBeDisabled();
    type("Agent name", "Returns line");
    type("Assistant ID", "asst_123");
    typeSecret("Vapi API key", "sk-test");
    expect(connect()).toBeEnabled();
    fireEvent.click(connect());

    await waitFor(() => expect(mockNavigate).toHaveBeenCalled());
    const [url, body] = mockPost.mock.calls[0];
    expect(url).toMatch(/agent-definitions\/create/);
    expect(body).toMatchObject({
      agent_type: "voice",
      agent_name: "Returns line",
      provider: "vapi",
      assistant_id: "asst_123",
      api_key: "sk-test",
      authentication_method: "api_key",
      inbound: true,
    });
    expect(body.contact_number).toBeUndefined();
    expect(mockNavigate).toHaveBeenCalledWith(
      expect.stringMatching(/agent-7\/overview$/),
    );
  });

  it("has every project read its agent again, once one is connected", async () => {
    mockPost.mockResolvedValue({ data: { agent: { id: "agent-7" } } });
    const client = new QueryClient();
    const kept = [
      ["project-detail", "project-1"],
      ["harness-environments-for-project", "project-1"],
      ["agents", "connected", {}],
    ];
    kept.forEach((key) => client.setQueryData(key, { linked_agent: null }));
    render(
      <QueryClientProvider client={client}>
        <PlatformConnectFlow platform="vapi" />
      </QueryClientProvider>,
    );
    fillVapi();
    fireEvent.click(connect());

    await waitFor(() => expect(mockNavigate).toHaveBeenCalled());
    kept.forEach((key) =>
      expect(client.getQueryState(key).isInvalidated).toBe(true),
    );
  });

  it("saves a Retell chat agent with no call details and hands it back", async () => {
    mockPost.mockResolvedValue({
      data: { agent: { id: "agent-9", agent_name: "Returns line" } },
    });
    const onConnected = vi.fn();
    render(
      <QueryClientProvider client={new QueryClient()}>
        <PlatformConnectFlow
          platform="retell"
          agentType="text"
          onConnected={onConnected}
        />
      </QueryClientProvider>,
    );

    expect(screen.queryByPlaceholderText(/Number to call/)).toBeNull();
    type("Agent name", "Returns line");
    type("Chat agent ID", "agent_123");
    typeSecret("Retell API key", "key_test");
    fireEvent.click(connect());

    await waitFor(() =>
      expect(onConnected).toHaveBeenCalledWith(
        expect.objectContaining({ id: "agent-9", name: "Returns line" }),
      ),
    );
    const body = mockPost.mock.calls[0][1];
    expect(body).toMatchObject({ agent_type: "text", provider: "retell" });
    expect(body.inbound).toBeUndefined();
    expect(body.contact_number).toBeUndefined();
    expect(mockNavigate).not.toHaveBeenCalled();
  });

  it("sends one request for two clicks in the same tick", async () => {
    mockPost.mockReturnValue(new Promise(() => {}));
    renderFlow("vapi");
    type("Agent name", "Returns line");
    type("Assistant ID", "asst_123");
    typeSecret("Vapi API key", "sk-test");
    const button = connect();

    act(() => {
      button.click();
      button.click();
    });

    await waitFor(() => expect(mockPost).toHaveBeenCalled());
    await act(async () => {});
    expect(mockPost).toHaveBeenCalledTimes(1);
  });

  it.each([
    [
      "provider_agent_not_found",
      "Assistant ID",
      "Vapi has no assistant with this ID; check the ID and try again",
    ],
    [
      "provider_key_rejected",
      "Vapi API key",
      "Vapi refused this API key; check the key and try again",
    ],
  ])(
    "shows a %s refusal on its field until that field is edited",
    async (code, label, message) => {
      mockPost.mockRejectedValue({ code, error: message, statusCode: 422 });
      renderFlow("vapi");
      fillVapi();
      fireEvent.click(connect());

      expect(await screen.findByText(message)).toBeInTheDocument();
      expect(screen.getByLabelText(label)).toHaveAttribute(
        "aria-invalid",
        "true",
      );
      expect(enqueueSnackbar).not.toHaveBeenCalled();

      type("Agent name", "Returns line 2");
      expect(screen.getByText(message)).toBeInTheDocument();

      fireEvent.change(screen.getByLabelText(label), {
        target: { value: "changed" },
      });
      expect(screen.queryByText(message)).toBeNull();
      expect(screen.getByLabelText(label)).toHaveAttribute(
        "aria-invalid",
        "false",
      );
    },
  );

  it("shows an unreachable provider above the footer until a retry", async () => {
    const message = "The provider could not be reached; try again";
    mockPost.mockRejectedValueOnce({
      code: "provider_unreachable",
      error: message,
      statusCode: 503,
    });
    renderFlow("vapi");
    fillVapi();
    fireEvent.click(connect());

    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(enqueueSnackbar).not.toHaveBeenCalled();

    mockPost.mockReturnValue(new Promise(() => {}));
    fireEvent.click(connect());
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  });

  it("shows a refusal once, on its field and nowhere else", async () => {
    const message =
      "Vapi has no assistant with this ID; check the ID and try again";
    mockPost.mockRejectedValue({
      code: "provider_agent_not_found",
      error: message,
      result: message,
      statusCode: 422,
    });
    renderFlow("vapi");
    fillVapi();
    fireEvent.click(connect());

    expect(await screen.findAllByText(message)).toHaveLength(1);
    await act(async () => {});
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("toasts any other refusal once", async () => {
    mockPost.mockRejectedValue({
      error: "Agent name already exists",
      result: "Agent name already exists",
      statusCode: 400,
    });
    renderFlow("vapi");
    fillVapi();
    fireEvent.click(connect());

    await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
    await act(async () => {});
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
  });

  it("shows a rate-limited provider above the footer", async () => {
    const message =
      "The provider is limiting requests right now; try again in a minute";
    mockPost.mockRejectedValueOnce({
      code: "provider_rate_limited",
      error: message,
      statusCode: 503,
    });
    renderFlow("vapi");
    fillVapi();
    fireEvent.click(connect());

    expect(await screen.findByRole("alert")).toHaveTextContent(message);
    expect(enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("keeps any other refusal as a toast", async () => {
    mockPost.mockRejectedValue({
      error: "Agent name already exists",
      statusCode: 400,
    });
    renderFlow("vapi");
    fillVapi();
    fireEvent.click(connect());

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Agent name already exists",
        { variant: "error" },
      ),
    );
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.getByLabelText("Assistant ID")).toHaveAttribute(
      "aria-invalid",
      "false",
    );
  });

  it("asks a LiveKit project for its URL, secret and system prompt", async () => {
    mockPost.mockResolvedValue({ data: { agent: { id: "agent-9" } } });
    renderFlow("livekit");

    expect(
      screen.getByText(
        "Enter it exactly as it appears in your LiveKit dashboard, including case.",
      ),
    ).toBeInTheDocument();
    expect(screen.getByLabelText("LiveKit API key")).toHaveAttribute(
      "placeholder",
      "APIxxxxxxxxxxxx",
    );
    type("Agent name", "Returns line");
    type("LiveKit agent name", "returns-agent");
    typeSecret("LiveKit API key", "key");
    expect(connect()).toBeDisabled();
    type("LiveKit URL", "wss://acme.livekit.cloud");
    typeSecret("LiveKit API secret", "secret");
    expect(connect()).toBeDisabled();
    type("System prompt", "You handle returns.");
    expect(connect()).toBeEnabled();
    fireEvent.click(connect());

    await waitFor(() => expect(mockPost).toHaveBeenCalled());
    const body = mockPost.mock.calls[0][1];
    expect(body).toMatchObject({
      livekit_agent_name: "returns-agent",
      system_prompt: "You handle returns.",
    });
    expect(body).not.toHaveProperty("description");
  });

  it.each(["livekit", "phone"])(
    "won't connect a %s agent whose prompt is blank or past the limit",
    (platform) => {
      renderFlow(platform);
      type("Agent name", "Returns line");
      if (platform === "livekit") {
        type("LiveKit agent name", "returns-agent");
        typeSecret("LiveKit API key", "key");
        type("LiveKit URL", "wss://acme.livekit.cloud");
        typeSecret("LiveKit API secret", "secret");
      } else {
        fireEvent.change(screen.getByPlaceholderText(/Number to call/), {
          target: { value: "4155551234" },
        });
      }

      type("System prompt", "   ");
      expect(connect()).toBeDisabled();
      expect(screen.getByText("Add the system prompt")).toBeInTheDocument();

      type("System prompt", "p".repeat(65537));
      expect(connect()).toBeDisabled();
      expect(
        screen.getAllByText("The prompt can be at most 65,536 characters")
          .length,
      ).toBeGreaterThan(0);

      type("System prompt", "p".repeat(65536));
      expect(connect()).toBeEnabled();
    },
  );

  it("counts the prompt in characters, as the server does", () => {
    // Each emoji is one character but two UTF-16 units.
    renderFlow("phone");
    type("Agent name", "Returns line");
    fireEvent.change(screen.getByPlaceholderText(/Number to call/), {
      target: { value: "4155551234" },
    });

    type("System prompt", "😀".repeat(65536));
    expect(connect()).toBeEnabled();
    expect(
      screen.queryByText("The prompt can be at most 65,536 characters"),
    ).toBeNull();

    type("System prompt", "😀".repeat(65537));
    expect(connect()).toBeDisabled();
  });

  it("needs a name, a number and the system prompt for a phone agent", async () => {
    mockPost.mockResolvedValue({ data: { agent: { id: "agent-8" } } });
    renderFlow("phone");

    expect(screen.queryByRole("textbox", { name: "Agent ID" })).toBeNull();
    type("Agent name", "Front desk");
    fireEvent.change(screen.getByPlaceholderText(/Number to call/), {
      target: { value: "4155551234" },
    });
    expect(connect()).toBeDisabled();
    expect(screen.getByText("Add the system prompt")).toBeInTheDocument();
    type("System prompt", "Book clinic visits.");
    expect(connect()).toBeEnabled();
    fireEvent.click(connect());

    await waitFor(() => expect(mockPost).toHaveBeenCalled());
    const body = mockPost.mock.calls[0][1];
    expect(body).toMatchObject({
      provider: "others",
      contact_number: "+14155551234",
      system_prompt: "Book clinic visits.",
    });
    expect(body).not.toHaveProperty("description");
  });

  it("says what a reconnect did with the prompt", async () => {
    mockPost.mockResolvedValue({
      data: {
        agent: { id: "agent-9" },
        exists: true,
        message:
          "This agent is already connected; its system prompt was left unchanged",
      },
    });
    renderFlow("livekit");

    type("Agent name", "Returns line");
    type("LiveKit agent name", "returns-agent");
    typeSecret("LiveKit API key", "key");
    type("LiveKit URL", "wss://acme.livekit.cloud");
    typeSecret("LiveKit API secret", "secret");
    type("System prompt", "You handle returns.");
    fireEvent.click(connect());

    await waitFor(() =>
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "This agent is already connected; its system prompt was left unchanged",
        { variant: "info" },
      ),
    );
  });

  it("asks a phone agent for no tracing project and reserves none", async () => {
    mockPost.mockResolvedValue({ data: { agent: { id: "agent-8" } } });
    renderFlow("phone");

    expect(screen.queryByTestId("connect-tracing-project-line")).toBeNull();
    expect(screen.queryByTestId("hosted-observability-row")).toBeNull();
    type("Agent name", "Front desk");
    type("System prompt", "You answer front desk calls.");
    fireEvent.change(screen.getByPlaceholderText(/Number to call/), {
      target: { value: "4155551234" },
    });
    fireEvent.click(connect());

    await waitFor(() => expect(mockPost).toHaveBeenCalled());
    const body = mockPost.mock.calls[0][1];
    expect(body).not.toHaveProperty("reserve_project");
    expect(body).not.toHaveProperty("production_project_id");
    expect(body).not.toHaveProperty("production_project_name");
    expect(body).not.toHaveProperty("observability_enabled");
  });

  it("still asks a LiveKit agent for its tracing project", () => {
    renderFlow("livekit");
    expect(
      screen.getByTestId("connect-tracing-project-line"),
    ).toBeInTheDocument();
  });

  it("uses the same E.164 phone error in the field and footer without contradictory 10–12 digit copy", () => {
    renderFlow("phone");

    type("Agent name", "Front desk");
    type("System prompt", "Help callers.");
    fireEvent.change(screen.getByPlaceholderText(/Number to call/), {
      target: { value: "4155551234" },
    });
    expect(connect()).toBeEnabled();

    fireEvent.change(screen.getByPlaceholderText(/Number to call/), {
      target: { value: "41555" },
    });
    expect(connect()).toBeDisabled();
    expect(
      screen.getAllByText(/Enter exactly 10 digits after \+1/).length,
    ).toBeGreaterThan(0);
    expect(
      screen.queryByText(/Use 10–12 digits with the country code/),
    ).not.toBeInTheDocument();
  });

  it("lets a standalone Retell AI connect choose Chat and submits agent_type text", async () => {
    mockPost.mockResolvedValue({
      data: {
        exists: false,
        agent: { id: "a-chat", agent_name: "Parcel Chat" },
      },
    });
    renderFlow("retell");

    fireEvent.click(screen.getByRole("tab", { name: "Chat" }));
    type("Agent name", "Parcel Chat");
    type("Chat agent ID", "agent_chat_1");
    typeSecret("Retell API key", "key_chat");
    fireEvent.click(connect());

    await waitFor(() => expect(mockPost).toHaveBeenCalled());
    const [, body] = mockPost.mock.calls[0];
    expect(body.provider).toBe("retell");
    expect(body.agent_type).toBe("text");
  });

  it("rejects insecure or malformed LiveKit URLs inline and accepts wss:// or https://", () => {
    renderFlow("livekit");

    type("Agent name", "LiveKit voice");
    type("LiveKit agent name", "my-agent");
    type("LiveKit URL", "http://insecure.example.invalid");
    typeSecret("LiveKit API key", "key");
    typeSecret("LiveKit API secret", "secret");
    type("System prompt", "Help callers.");

    expect(connect()).toBeDisabled();
    expect(
      screen.getAllByText(/LiveKit URL must start with wss:\/\/ or https:\/\//)
        .length,
    ).toBeGreaterThan(0);

    type("LiveKit URL", "https://acme.livekit.cloud");
    expect(connect()).toBeEnabled();
  });

  it("connects a self-hosted chat endpoint without requiring Retell or an API key", async () => {
    const onConnected = vi.fn();
    mockPost.mockResolvedValue({
      data: {
        exists: false,
        agent: {
          id: "chat-ep-1",
          agent_name: "Local Chat Bot",
          agent_type: "text",
        },
      },
    });
    render(
      <QueryClientProvider client={new QueryClient()}>
        <PlatformConnectFlow
          platform="chat_endpoint"
          modality="text"
          onConnected={onConnected}
        />
      </QueryClientProvider>,
    );

    type("Agent name", "Local Chat Bot");
    type("Endpoint URL", "ftp://invalid.local");
    type("System prompt", "You answer billing questions.");
    expect(connect()).toBeDisabled();
    expect(
      screen.getAllByText(/Use an http:\/\/ or https:\/\/ endpoint URL/).length,
    ).toBeGreaterThan(0);

    type("Endpoint URL", "http://127.0.0.1:8080/v1/chat/completions");
    type("Model name (optional)", "qwen-2.5");
    expect(connect()).toBeEnabled();
    fireEvent.click(connect());

    await waitFor(() => expect(mockPost).toHaveBeenCalled());
    const [, body] = mockPost.mock.calls[0];
    expect(body.agent_type).toBe("text");
    expect(body.provider).toBe("others");
    expect(body.websocket_url).toBe(
      "http://127.0.0.1:8080/v1/chat/completions",
    );
    expect(body.model).toBe("qwen-2.5");
    expect(body.description).toBe("You answer billing questions.");
    expect(body.api_key).toBeUndefined();
    expect(onConnected).toHaveBeenCalledWith(
      expect.objectContaining({ id: "chat-ep-1", modality: "text" }),
    );
  });

  it("won't let a viewer connect", async () => {
    auth.role = "Viewer";
    vi.mocked(useSimulationAccess).mockReturnValue({
      canCreate: false,
      canEdit: false,
      canRun: false,
    });
    renderFlow("retell");

    type("Agent name", "Returns line");
    type("Agent ID", "agent_1");
    typeSecret("Retell API key", "key");

    expect(connect()).toBeDisabled();
    expect(
      screen.getByText("You don't have permission to connect agents"),
    ).toBeInTheDocument();
    fireEvent.mouseOver(connect().parentElement);
    expect(
      await screen.findByText("You don't have permission to connect agents."),
    ).toBeInTheDocument();
  });
});
