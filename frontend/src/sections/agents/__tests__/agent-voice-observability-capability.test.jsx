import React from "react";
import PropTypes from "prop-types";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { FormProvider, useForm } from "react-hook-form";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

const mockCapabilities = vi.hoisted(() => ({
  value: {
    data: { voice_provider_import_enabled: false },
    isLoading: false,
    isError: false,
  },
}));

vi.mock("src/hooks/useCapabilities", () => ({
  useCapabilities: () => mockCapabilities.value,
}));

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

const { default: AgentVoiceForm } = await import(
  "../CreateNewAgent/AgentConfigurationStep/AgentVoiceForm"
);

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

function VoiceAgentFormHarness({
  apiKey = "synthetic-vapi-key",
  assistantId = "asst_123",
  observabilityEnabled = false,
}) {
  const methods = useForm({
    defaultValues: {
      agentType: "voice",
      agentName: "Support Voice Agent",
      provider: "vapi",
      authenticationMethod: "api_key",
      apiKey,
      assistantId,
      inbound: true,
      observabilityEnabled,
      headers: [],
    },
  });
  return (
    <FormProvider {...methods}>
      <AgentVoiceForm />
      <output data-testid="observability-value">
        {String(methods.watch("observabilityEnabled"))}
      </output>
    </FormProvider>
  );
}
VoiceAgentFormHarness.propTypes = {
  apiKey: PropTypes.string,
  assistantId: PropTypes.string,
  observabilityEnabled: PropTypes.bool,
};

function getObservabilitySwitch() {
  const heading = screen.getByText(/Enable observability/i);
  const card = heading.closest("div")?.parentElement;
  const switches = card ? card.querySelectorAll("input[type=\"checkbox\"]") : [];
  if (switches.length !== 1) {
    throw new Error(
      `Expected exactly 1 observability switch inside card, found ${switches.length}`,
    );
  }
  return switches[0];
}

describe("AgentVoiceForm observability capability gate", () => {
  beforeEach(() => {
    mockCapabilities.value = {
      data: { voice_provider_import_enabled: false },
      isLoading: false,
      isError: false,
    };
  });

  it("disables observability and shows an honest unavailable note when provider-import capability is OFF", () => {
    render(
      <Providers>
        <VoiceAgentFormHarness
          apiKey="synthetic-vapi-key"
          assistantId="asst_123"
          observabilityEnabled={false}
        />
      </Providers>,
    );

    expect(
      screen.getByText(
        "Enable observability (Unavailable on this deployment)",
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        /Provider-import observability is unavailable on this deployment/i,
      ),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/COLLECTOR_SERVICE_GRANTS_ENABLED=true/i),
    ).toBeInTheDocument();

    const toggle = getObservabilitySwitch();
    expect(toggle).toBeDisabled();
    expect(toggle).not.toBeChecked();

    fireEvent.click(toggle);
    expect(toggle).not.toBeChecked();
    expect(screen.getByTestId("observability-value")).toHaveTextContent(
      "false",
    );
  });

  it("forces observability OFF when capability is OFF even if initially set true", async () => {
    render(
      <Providers>
        <VoiceAgentFormHarness
          apiKey="synthetic-vapi-key"
          assistantId="asst_123"
          observabilityEnabled={true}
        />
      </Providers>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("observability-value")).toHaveTextContent(
        "false",
      );
    });
    const toggle = getObservabilitySwitch();
    expect(toggle).toBeDisabled();
    expect(toggle).not.toBeChecked();
  });

  it("fails closed when capabilities cannot be loaded", () => {
    mockCapabilities.value = {
      data: undefined,
      isLoading: false,
      isError: true,
    };

    render(
      <Providers>
        <VoiceAgentFormHarness
          apiKey="synthetic-vapi-key"
          assistantId="asst_123"
          observabilityEnabled={false}
        />
      </Providers>,
    );

    expect(
      screen.getByText(
        /Unable to verify whether provider-import observability is enabled on this deployment/i,
      ),
    ).toBeInTheDocument();
    const toggle = getObservabilitySwitch();
    expect(toggle).toBeDisabled();
    expect(toggle).not.toBeChecked();
  });

  it("allows toggling observability when capability is ON and API key + Assistant ID are present", () => {
    mockCapabilities.value = {
      data: { voice_provider_import_enabled: true },
      isLoading: false,
      isError: false,
    };

    render(
      <Providers>
        <VoiceAgentFormHarness
          apiKey="synthetic-vapi-key"
          assistantId="asst_123"
          observabilityEnabled={false}
        />
      </Providers>,
    );

    expect(
      screen.getByText("Enable observability (Requires API key)"),
    ).toBeInTheDocument();
    expect(
      screen.getByText(
        /Turn on observability to track calls, monitor logs, and debug agent behaviour/i,
      ),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(
        /Provider-import observability is unavailable on this deployment/i,
      ),
    ).not.toBeInTheDocument();

    const toggle = getObservabilitySwitch();
    expect(toggle).not.toBeDisabled();
    expect(toggle).not.toBeChecked();

    fireEvent.click(toggle);
    expect(toggle).toBeChecked();
    expect(screen.getByTestId("observability-value")).toHaveTextContent("true");

    fireEvent.click(toggle);
    expect(toggle).not.toBeChecked();
    expect(screen.getByTestId("observability-value")).toHaveTextContent(
      "false",
    );
  });

  it("still requires API key and Assistant ID when capability is ON", () => {
    mockCapabilities.value = {
      data: { voice_provider_import_enabled: true },
      isLoading: false,
      isError: false,
    };

    render(
      <Providers>
        <VoiceAgentFormHarness
          apiKey="synthetic-vapi-key"
          assistantId=""
          observabilityEnabled={false}
        />
      </Providers>,
    );

    const toggle = getObservabilitySwitch();
    expect(toggle).toBeDisabled();
    expect(toggle).not.toBeChecked();
  });

  it("keeps observabilityEnabled true while capabilities are loading, then flips false if unavailable", async () => {
    mockCapabilities.value = {
      data: undefined,
      isLoading: true,
      isError: false,
    };

    const { rerender } = render(
      <Providers>
        <VoiceAgentFormHarness
          apiKey="synthetic-vapi-key"
          assistantId="asst_123"
          observabilityEnabled={true}
        />
      </Providers>,
    );

    expect(screen.getByTestId("observability-value")).toHaveTextContent("true");

    mockCapabilities.value = {
      data: { voice_provider_import_enabled: false },
      isLoading: false,
      isError: false,
    };

    rerender(
      <Providers>
        <VoiceAgentFormHarness
          apiKey="synthetic-vapi-key"
          assistantId="asst_123"
          observabilityEnabled={true}
        />
      </Providers>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("observability-value")).toHaveTextContent(
        "false",
      );
    });
  });
});
