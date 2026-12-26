import React from "react";
import PropTypes from "prop-types";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent } from "@testing-library/react";
import { FormProvider, useForm } from "react-hook-form";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

// When syncing an assistant from the provider fails, the Assistant ID field
// shows the backend's reason (timeout, rejected key, unknown ID) instead of
// always asking the user to recheck the ID.

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { get: vi.fn(), post: vi.fn() } };
});

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({}),
}));

vi.mock("react-router", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, useParams: () => ({ agentDefinitionId: "agent-1" }) };
});

vi.mock("src/api/knowledge-base/files", () => ({
  useKnowledgeBaseList: () => ({ data: [] }),
}));

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: vi.fn(),
    useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
  };
});

vi.mock("src/utils/Mixpanel", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, trackEvent: vi.fn(), handleOnDocsClicked: vi.fn() };
});

vi.mock(
  "src/components/custom-model-dropdown/CustomModelDropdownControl",
  () => ({ default: () => null }),
);

const { default: axios, endpoints } = await import("src/utils/axios");
const { default: AgentVoiceForm } = await import(
  "../CreateNewAgent/AgentConfigurationStep/AgentVoiceForm"
);

const SYNC_URL = endpoints.agentDefinitions.fetchAssistantFromProvider;
// The sync request is debounced by 500 ms after typing.
const WAIT = { timeout: 3000 };

const testTheme = createTheme({
  palette: palette("light"),
  spacing: (factor) => `${0.25 * factor}rem`,
});

function Providers({ children }) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return (
    <QueryClientProvider client={client}>
      <ThemeProvider theme={testTheme}>{children}</ThemeProvider>
    </QueryClientProvider>
  );
}
Providers.propTypes = { children: PropTypes.node };

function CreateVapiForm() {
  const methods = useForm({
    defaultValues: {
      agentType: "voice",
      agentName: "Test agent",
      provider: "vapi",
      authenticationMethod: "api_key",
      apiKey: "synthetic-key",
      assistantId: "",
      inbound: false,
      observabilityEnabled: false,
      headers: [],
    },
  });
  return (
    <FormProvider {...methods}>
      <AgentVoiceForm />
    </FormProvider>
  );
}

async function typeAssistantId(value) {
  render(
    <Providers>
      <CreateVapiForm />
    </Providers>,
  );
  fireEvent.change(await screen.findByLabelText(/^Assistant ID/), {
    target: { value },
  });
}

beforeEach(() => {
  vi.clearAllMocks();
  axios.get.mockResolvedValue({ data: {} });
});

// Shape the shared axios instance rejects with: the backend error envelope
// (build_error_envelope) spread out, plus the HTTP status.
const envelope = (statusCode, message, code) => ({
  status: false,
  code,
  message,
  detail: message,
  error: message,
  result: message,
  statusCode,
});

const SYNC_FAILED_CODE = "assistant_sync_provider_failed";

describe("assistant sync error on the create-agent voice step", () => {
  it.each([
    [
      400,
      "invalid",
      "The provider rejected this API key. Please check the key and try again.",
    ],
    [
      400,
      "invalid",
      "No assistant with this ID was found for this API key. Please check the assistant ID.",
    ],
    [
      504,
      SYNC_FAILED_CODE,
      "The provider did not respond in time. Please try again in a moment.",
    ],
    [
      502,
      SYNC_FAILED_CODE,
      "Could not reach the provider. Please try again in a moment.",
    ],
    [
      502,
      SYNC_FAILED_CODE,
      "The provider is temporarily unavailable. Please try again in a moment.",
    ],
  ])("shows the backend reason (%i %s): %s", async (statusCode, code, message) => {
    axios.post.mockRejectedValue(envelope(statusCode, message, code));

    await typeAssistantId("asst_1");

    expect(await screen.findByText(message, {}, WAIT)).toBeInTheDocument();
    expect(axios.post).toHaveBeenCalledWith(SYNC_URL, {
      api_key: "synthetic-key",
      assistant_id: "asst_1",
      provider: "vapi",
    });
    expect(screen.queryByText(/Recheck the ID/)).toBeNull();
  });

  it.each([
    // A 500 envelope whose message carries internal text.
    [500, "server_error", "Failed to fetch: internal-db-host-7 refused the query"],
    // A 502/504 without the typed code: a proxy or another layer wrote it.
    [502, "error", "upstream connect error from internal-proxy-3"],
    [504, "timeout", "gateway timeout at internal-lb-9"],
  ])(
    "hides an untrusted %i body (%s) behind the generic message",
    async (statusCode, code, internalText) => {
      axios.post.mockRejectedValue(envelope(statusCode, internalText, code));

      await typeAssistantId("asst_1");

      expect(
        await screen.findByText(
          /Syncing with vapi failed, Recheck the ID/,
          {},
          WAIT,
        ),
      ).toBeInTheDocument();
      expect(screen.queryByText(internalText)).toBeNull();
      expect(screen.queryByText(/internal-/)).toBeNull();
    },
  );

  it("falls back to the generic message when the error has none", async () => {
    axios.post.mockRejectedValue({ statusCode: 504 });

    await typeAssistantId("asst_1");

    expect(
      await screen.findByText(
        /Syncing with vapi failed, Recheck the ID/,
        {},
        WAIT,
      ),
    ).toBeInTheDocument();
  });
});
