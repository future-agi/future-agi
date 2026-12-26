import React from "react";
import PropTypes from "prop-types";
import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  act,
  render,
  screen,
  fireEvent,
  waitFor,
  within,
} from "@testing-library/react";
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
  useAuthContext: () => ({ orgLimit: {} }),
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

vi.mock("../AgentConfiguration/ProviderConnectionHealth.jsx", () => ({
  default: () => null,
}));

const { default: EditAgentDetails } = await import(
  "../AgentConfiguration/EditAgentDetails"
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

function EditAgentHarness({
  agentKind = "hosted",
  apiKey = "synthetic-vapi-key",
  assistantId = "asst_123",
  observabilityEnabled = false,
  onForm,
}) {
  const methods = useForm({
    defaultValues: {
      agentType: "voice",
      agentName: "Support Voice Agent",
      description: "Answers support calls",
      provider: "vapi",
      authenticationMethod: "api_key",
      apiKey,
      assistantId,
      inbound: true,
      observabilityEnabled,
      languages: ["en"],
      headers: [],
    },
  });
  onForm?.(methods);
  return (
    <FormProvider {...methods}>
      <EditAgentDetails
        control={methods.control}
        errors={methods.formState.errors}
        trigger={methods.trigger}
        setValue={methods.setValue}
        getValues={methods.getValues}
        clearErrors={methods.clearErrors}
        agentKind={agentKind}
      />
      <output data-testid="observability-value">
        {String(methods.watch("observabilityEnabled"))}
      </output>
    </FormProvider>
  );
}
EditAgentHarness.propTypes = {
  agentKind: PropTypes.string,
  apiKey: PropTypes.string,
  assistantId: PropTypes.string,
  observabilityEnabled: PropTypes.bool,
  onForm: PropTypes.func,
};

function getObservabilityCheckbox() {
  const label = screen.getByText(/Enable Observability/i).closest("label");
  if (!label) {
    throw new Error("Expected Enable Observability label wrapper");
  }
  return within(label).getByRole("checkbox");
}

describe("EditAgentDetails observability capability gate", () => {
  beforeEach(() => {
    mockCapabilities.value = {
      data: { voice_provider_import_enabled: false },
      isLoading: false,
      isError: false,
    };
  });

  it("disables observability and shows an honest unavailable note for hosted voice agents when capability is OFF", () => {
    render(
      <Providers>
        <EditAgentHarness
          agentKind="hosted"
          apiKey="synthetic-vapi-key"
          assistantId="asst_123"
          observabilityEnabled={false}
        />
      </Providers>,
    );

    expect(
      screen.getByText(
        "Enable Observability (Unavailable on this deployment)",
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

    const checkbox = getObservabilityCheckbox();
    expect(checkbox).toBeDisabled();
    expect(checkbox).not.toBeChecked();

    fireEvent.click(checkbox);
    expect(checkbox).not.toBeChecked();
    expect(screen.getByTestId("observability-value")).toHaveTextContent(
      "false",
    );
  });

  it("keeps saved observability ON for hosted voice agents when capability is OFF, so a save does not stop import", async () => {
    render(
      <Providers>
        <EditAgentHarness
          agentKind="hosted"
          apiKey="synthetic-vapi-key"
          assistantId="asst_123"
          observabilityEnabled={true}
        />
      </Providers>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("observability-value")).toHaveTextContent(
        "true",
      );
    });
    const checkbox = getObservabilityCheckbox();
    expect(checkbox).toBeDisabled();
    expect(checkbox).toBeChecked();
  });

  it("still forces saved observability OFF when capability is OFF and the assistant id is cleared", async () => {
    render(
      <Providers>
        <EditAgentHarness
          agentKind="hosted"
          apiKey="synthetic-vapi-key"
          assistantId=""
          observabilityEnabled={true}
        />
      </Providers>,
    );

    await waitFor(() => {
      expect(screen.getByTestId("observability-value")).toHaveTextContent(
        "false",
      );
    });
    const checkbox = getObservabilityCheckbox();
    expect(checkbox).toBeDisabled();
    expect(checkbox).not.toBeChecked();
  });

  it.each([
    ["apiKey", "rotated-vapi-key"],
    ["assistantId", "asst_456"],
  ])(
    "turns saved observability back ON when %s is emptied and entered again while capability is OFF",
    async (field, value) => {
      let form;
      render(
        <Providers>
          <EditAgentHarness
            observabilityEnabled={true}
            onForm={(methods) => {
              form = methods;
            }}
          />
        </Providers>,
      );
      const saved = screen.getByTestId("observability-value");
      expect(saved).toHaveTextContent("true");

      act(() => form.setValue(field, ""));
      await waitFor(() => expect(saved).toHaveTextContent("false"));

      act(() => form.setValue(field, value));
      await waitFor(() => expect(saved).toHaveTextContent("true"));
      expect(getObservabilityCheckbox()).toBeChecked();
    },
  );

  it("leaves observability OFF after the server refused it, so the rest of the form can be saved", async () => {
    let form;
    render(
      <Providers>
        <EditAgentHarness
          observabilityEnabled={true}
          onForm={(methods) => {
            form = methods;
          }}
        />
      </Providers>,
    );
    const saved = screen.getByTestId("observability-value");
    expect(saved).toHaveTextContent("true");

    // useAgentSubmit does this on an observability_prerequisite_missing refusal.
    act(() => form.setValue("observabilityEnabled", false));
    await waitFor(() => expect(saved).toHaveTextContent("false"));
    act(() => form.setValue("apiKey", "rotated-vapi-key"));
    expect(saved).toHaveTextContent("false");
  });

  it("fails closed when capabilities cannot be loaded", () => {
    mockCapabilities.value = {
      data: undefined,
      isLoading: false,
      isError: true,
    };

    render(
      <Providers>
        <EditAgentHarness
          agentKind="hosted"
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
    const checkbox = getObservabilityCheckbox();
    expect(checkbox).toBeDisabled();
    expect(checkbox).not.toBeChecked();
  });

  it("keeps checkbox disabled while capabilities are loading without clobbering existing enabled state", () => {
    mockCapabilities.value = {
      data: undefined,
      isLoading: true,
      isError: false,
    };

    render(
      <Providers>
        <EditAgentHarness
          agentKind="hosted"
          apiKey="synthetic-vapi-key"
          assistantId="asst_123"
          observabilityEnabled={true}
        />
      </Providers>,
    );

    const checkbox = getObservabilityCheckbox();
    expect(checkbox).toBeDisabled();
    expect(checkbox).toBeChecked();
    expect(screen.getByTestId("observability-value")).toHaveTextContent("true");
  });

  it("allows toggling observability for hosted voice agents when capability is ON and credentials exist", () => {
    mockCapabilities.value = {
      data: { voice_provider_import_enabled: true },
      isLoading: false,
      isError: false,
    };

    render(
      <Providers>
        <EditAgentHarness
          agentKind="hosted"
          apiKey="synthetic-vapi-key"
          assistantId="asst_123"
          observabilityEnabled={false}
        />
      </Providers>,
    );

    expect(screen.getByText("Enable Observability")).toBeInTheDocument();
    expect(
      screen.getByText("Enable if you want to monitor this agent"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(
        /Provider-import observability is unavailable on this deployment/i,
      ),
    ).not.toBeInTheDocument();

    const checkbox = getObservabilityCheckbox();
    expect(checkbox).not.toBeDisabled();
    expect(checkbox).not.toBeChecked();

    fireEvent.click(checkbox);
    expect(checkbox).toBeChecked();
    expect(screen.getByTestId("observability-value")).toHaveTextContent("true");

    fireEvent.click(checkbox);
    expect(checkbox).not.toBeChecked();
    expect(screen.getByTestId("observability-value")).toHaveTextContent(
      "false",
    );
  });

  it("still requires API key and Assistant ID for hosted voice agents when capability is ON", () => {
    mockCapabilities.value = {
      data: { voice_provider_import_enabled: true },
      isLoading: false,
      isError: false,
    };

    render(
      <Providers>
        <EditAgentHarness
          agentKind="hosted"
          apiKey="synthetic-vapi-key"
          assistantId=""
          observabilityEnabled={false}
        />
      </Providers>,
    );

    const checkbox = getObservabilityCheckbox();
    expect(checkbox).toBeDisabled();
    expect(checkbox).not.toBeChecked();
  });

  it("keeps observability enabled for source/code agents even when provider-import capability is OFF", () => {
    mockCapabilities.value = {
      data: { voice_provider_import_enabled: false },
      isLoading: false,
      isError: false,
    };

    render(
      <Providers>
        <EditAgentHarness
          agentKind="source"
          apiKey=""
          assistantId=""
          observabilityEnabled={false}
        />
      </Providers>,
    );

    expect(screen.getByText("Enable Observability")).toBeInTheDocument();
    expect(
      screen.queryByText(
        /Provider-import observability is unavailable on this deployment/i,
      ),
    ).not.toBeInTheDocument();

    const checkbox = getObservabilityCheckbox();
    expect(checkbox).not.toBeDisabled();
    expect(checkbox).not.toBeChecked();

    fireEvent.click(checkbox);
    expect(checkbox).toBeChecked();
    expect(screen.getByTestId("observability-value")).toHaveTextContent("true");
  });
});
