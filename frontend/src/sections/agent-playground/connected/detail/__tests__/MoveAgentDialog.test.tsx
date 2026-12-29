import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import MoveAgentDialog from "../MoveAgentDialog";
import { ConnectionAgent } from "../agentConnections";

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn() },
  endpoints: {
    agentDefinitions: {
      changeVersion: (id: string) =>
        `/simulate/agent-definitions/${id}/versions/change/`,
    },
  },
}));

const enqueueSnackbar = vi.fn();
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal<typeof import("notistack")>()),
  useSnackbar: () => ({ enqueueSnackbar }),
}));

const VAPI_AGENT: ConnectionAgent = {
  id: "agent-vapi-1",
  name: "Customer Support Line",
  agentType: "voice",
  provider: "vapi",
  source: "vapi",
  assistantId: "asst_v1c2f3",
  apiKey: "sk-v...1234",
};

const renderDialog = (
  agent: ConnectionAgent = VAPI_AGENT,
  onClose = vi.fn(),
) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return {
    onClose,
    ...render(
      <QueryClientProvider client={client}>
        <MoveAgentDialog open onClose={onClose} agent={agent} />
      </QueryClientProvider>,
    ),
  };
};

beforeEach(() => {
  vi.clearAllMocks();
});

describe("MoveAgentDialog", () => {
  it("moves to a new assistant ID on the same platform (D2-D4) and rejects the current ID", async () => {
    (axios.post as ReturnType<typeof vi.fn>).mockResolvedValue({
      data: { created: true, version: { version_name_display: "v3" } },
    });
    const { onClose } = renderDialog();

    const submit = screen.getByTestId("move-agent-submit");
    expect(submit).toHaveTextContent("Use the new ID");
    expect(submit).toBeDisabled();

    // Entering the current ID displays an inline error and keeps submit off.
    const idInput = screen.getByTestId("move-target-id-input");
    fireEvent.change(idInput, { target: { value: "asst_v1c2f3" } });
    expect(
      screen.getByText("That's already this agent's ID."),
    ).toBeInTheDocument();
    expect(submit).toBeDisabled();

    // New ID requires re-entering key when a stored key exists (voice_binding).
    fireEvent.change(idInput, { target: { value: "asst_v2n9k4" } });
    expect(submit).toBeDisabled();

    fireEvent.change(screen.getByTestId("move-api-key-input"), {
      target: { value: "vapi-fresh-key" },
    });
    expect(submit).toBeEnabled();

    fireEvent.click(submit);

    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        "/simulate/agent-definitions/agent-vapi-1/versions/change/",
        {
          kind: "move",
          provider: "vapi",
          assistant_id: "asst_v2n9k4",
          secret_values: { VAPI_API_KEY: "vapi-fresh-key" },
        },
      ),
    );
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      expect.stringContaining("now points at its new ID"),
      { variant: "success" },
    );
    expect(onClose).toHaveBeenCalled();
  });

  it("moves to another platform (D5: Vapi -> Retell AI) with required platform key", async () => {
    (axios.post as ReturnType<typeof vi.fn>).mockResolvedValue({
      data: { created: true, version: { version_name_display: "v3" } },
    });
    const { onClose } = renderDialog();

    fireEvent.click(screen.getByTestId("move-platform-retell"));
    const submit = screen.getByTestId("move-agent-submit");
    expect(submit).toHaveTextContent("Move to Retell AI");
    expect(submit).toBeDisabled();

    fireEvent.change(screen.getByTestId("move-target-id-input"), {
      target: { value: "agent_retell_42" },
    });
    expect(submit).toBeDisabled();

    fireEvent.change(screen.getByTestId("move-api-key-input"), {
      target: { value: "retell-secret-key" },
    });
    expect(submit).toBeEnabled();

    fireEvent.click(submit);

    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        "/simulate/agent-definitions/agent-vapi-1/versions/change/",
        {
          kind: "move",
          provider: "retell",
          assistant_id: "agent_retell_42",
          secret_values: { RETELL_API_KEY: "retell-secret-key" },
        },
      ),
    );
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      expect.stringContaining("moved to Retell AI"),
      { variant: "success" },
    );
    expect(onClose).toHaveBeenCalled();
  });

  it.each([
    ["another platform", "move-platform-retell", "Retell AI"],
    ["a new ID", "move-platform-vapi", "its new ID"],
  ])(
    "says the key is being checked while a move to %s waits",
    async (_case, platformChip, destination) => {
      (axios.post as ReturnType<typeof vi.fn>).mockResolvedValue({
        data: {
          created: true,
          version: { version_name_display: "v3", status: "draft" },
        },
      });
      const { onClose } = renderDialog();

      fireEvent.click(screen.getByTestId(platformChip));
      fireEvent.change(screen.getByTestId("move-target-id-input"), {
        target: { value: "agent_42" },
      });
      fireEvent.change(screen.getByTestId("move-api-key-input"), {
        target: { value: "fresh-key" },
      });
      fireEvent.click(screen.getByTestId("move-agent-submit"));

      await waitFor(() => expect(onClose).toHaveBeenCalled());
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        `The new key is being checked. Customer Support Line moves to ${destination} once the key passes.`,
        { variant: "info" },
      );
    },
  );

  it("requires LiveKit URL, API key, and API secret when moving to LiveKit", async () => {
    (axios.post as ReturnType<typeof vi.fn>).mockResolvedValue({
      data: { created: true, version: { version_name_display: "v3" } },
    });
    renderDialog();

    fireEvent.click(screen.getByTestId("move-platform-livekit"));
    const submit = screen.getByTestId("move-agent-submit");
    expect(submit).toHaveTextContent("Move to LiveKit");

    fireEvent.change(screen.getByTestId("move-target-id-input"), {
      target: { value: "dispatch-worker" },
    });
    fireEvent.change(screen.getByTestId("move-api-key-input"), {
      target: { value: "lk-key" },
    });
    expect(submit).toBeDisabled();

    fireEvent.change(screen.getByTestId("move-livekit-url-input"), {
      target: { value: "wss://voice.example.livekit.cloud" },
    });
    fireEvent.change(screen.getByTestId("move-api-secret-input"), {
      target: { value: "lk-secret" },
    });
    expect(submit).toBeEnabled();

    fireEvent.click(submit);
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        "/simulate/agent-definitions/agent-vapi-1/versions/change/",
        {
          kind: "move",
          provider: "livekit_bridge",
          assistant_id: "dispatch-worker",
          secret_values: {
            LIVEKIT_URL: "wss://voice.example.livekit.cloud",
            LIVEKIT_API_KEY: "lk-key",
            LIVEKIT_API_SECRET: "lk-secret",
          },
        },
      ),
    );
  });

  it("allows same-platform move without key on a keyless hosted agent", async () => {
    (axios.post as ReturnType<typeof vi.fn>).mockResolvedValue({
      data: { created: true, version: { version_name_display: "v2" } },
    });
    renderDialog({ ...VAPI_AGENT, apiKey: null });

    fireEvent.change(screen.getByTestId("move-target-id-input"), {
      target: { value: "asst_new_keyless" },
    });
    const submit = screen.getByTestId("move-agent-submit");
    expect(submit).toBeEnabled();

    fireEvent.click(submit);
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        "/simulate/agent-definitions/agent-vapi-1/versions/change/",
        {
          kind: "move",
          provider: "vapi",
          assistant_id: "asst_new_keyless",
        },
      ),
    );
  });

  it("restricts chat hosted agents to chat platforms only", () => {
    renderDialog({
      ...VAPI_AGENT,
      agentType: "text",
      provider: "retell_chat",
      source: "retell_chat",
      assistantId: "chat_1",
    });

    expect(screen.getByTestId("move-platform-retell_chat")).toBeInTheDocument();
    expect(screen.queryByTestId("move-platform-vapi")).toBeNull();
    expect(screen.queryByTestId("move-platform-livekit")).toBeNull();
  });

  it("shows API error alert inside dialog without closing on refusal", async () => {
    (axios.post as ReturnType<typeof vi.fn>).mockRejectedValue({
      response: {
        data: {
          message:
            "Enter the API key again to change the provider or assistant.",
        },
      },
    });
    const { onClose } = renderDialog({ ...VAPI_AGENT, apiKey: null });

    fireEvent.change(screen.getByTestId("move-target-id-input"), {
      target: { value: "asst_v2" },
    });
    fireEvent.click(screen.getByTestId("move-agent-submit"));

    expect(
      await screen.findByText(
        "Enter the API key again to change the provider or assistant.",
      ),
    ).toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();
  });

  it("clears entered target ID and credentials when switching platforms so keys never leak across slots", () => {
    renderDialog();

    const targetInput = screen.getByTestId(
      "move-target-id-input",
    ) as HTMLInputElement;
    const keyInput = screen.getByTestId(
      "move-api-key-input",
    ) as HTMLInputElement;

    fireEvent.change(targetInput, { target: { value: "asst_vapi_new" } });
    fireEvent.change(keyInput, { target: { value: "vapi-secret-must-clear" } });
    expect(screen.getByTestId("move-agent-submit")).toBeEnabled();

    fireEvent.click(screen.getByTestId("move-platform-retell"));
    expect(targetInput.value).toBe("");
    expect(keyInput.value).toBe("");
    expect(screen.getByTestId("move-agent-submit")).toBeDisabled();

    // Switching to LiveKit and back to current platform clears LiveKit secret/URL too.
    fireEvent.click(screen.getByTestId("move-platform-livekit"));
    const lkUrlInput = screen.getByTestId(
      "move-livekit-url-input",
    ) as HTMLInputElement;
    const lkSecretInput = screen.getByTestId(
      "move-api-secret-input",
    ) as HTMLInputElement;
    fireEvent.change(lkUrlInput, { target: { value: "wss://other.lk" } });
    fireEvent.change(lkSecretInput, { target: { value: "lk-secret-clear" } });

    fireEvent.click(screen.getByTestId("move-platform-vapi"));
    expect(keyInput.value).toBe("");
    expect(targetInput.value).toBe("");
  });
});
