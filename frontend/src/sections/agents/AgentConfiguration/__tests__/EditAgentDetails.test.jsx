import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { useForm } from "react-hook-form";
import axios from "src/utils/axios";
import EditAgentDetails from "../EditAgentDetails";

// The form's inputs aren't under test: only whether the sync button is offered.
vi.mock("src/components/FormTextField/FormTextFieldV2", async () => {
  const { default: Types } = await import("prop-types");
  const FormTextFieldMock = ({ fieldName, onChange }) => (
    <input aria-label={fieldName} onChange={onChange} />
  );
  FormTextFieldMock.propTypes = {
    fieldName: Types.string,
    onChange: Types.func,
  };
  return { default: FormTextFieldMock };
});
vi.mock("src/components/FromSearchSelectField", () => ({
  FormSearchSelectFieldControl: () => null,
}));
vi.mock("src/components/FormCheckboxField", () => ({
  FormCheckboxField: () => null,
}));
vi.mock("src/components/image", () => ({ default: () => null }));
vi.mock("src/components/Switch/SwitchField", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock(
  "src/components/custom-model-dropdown/CustomModelDropdownControl",
  () => ({
    default: () => null,
  }),
);
vi.mock("../../CreateNewAgent/AgentBasicInfoStep/LanguageMultiSelect", () => ({
  default: () => null,
}));
vi.mock("../ProviderConnectionHealth.jsx", () => ({ default: () => null }));
vi.mock("src/api/knowledge-base/files", () => ({
  useKnowledgeBaseList: () => ({ data: [] }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ orgLimit: {} }),
}));
vi.mock("react-router", () => ({
  useParams: () => ({ agentDefinitionId: "agent-1" }),
}));
// The capabilities the component reads from the deployment. The real hook asks
// the server (and the axios mock below has no `get`), so each test sets its own.
const capabilities = vi.hoisted(() => ({ current: null, read: null }));
vi.mock("src/hooks/useCapabilities", () => ({
  useCapabilities: (...args) => capabilities.read(...args),
}));
vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn() },
  endpoints: { agentDefinitions: { fetchAssistantFromProvider: "/fetch" } },
}));

function Harness({ provider, agentKind = "source", inbound = true }) {
  const form = useForm({
    defaultValues: {
      agentType: "voice",
      provider,
      inbound,
      apiKey: "key-1",
      assistantId: "asst-1",
      agentName: "Agent",
      languages: [],
    },
  });
  return (
    <EditAgentDetails
      control={form.control}
      errors={{}}
      trigger={form.trigger}
      setValue={form.setValue}
      getValues={form.getValues}
      clearErrors={form.clearErrors}
      agentKind={agentKind}
    />
  );
}

Harness.propTypes = {
  provider: PropTypes.string,
  agentKind: PropTypes.string,
  inbound: PropTypes.bool,
};

const renderWith = (provider, agentKind, inbound) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <Harness provider={provider} agentKind={agentKind} inbound={inbound} />
    </QueryClientProvider>,
  );

const importEnabled = {
  data: { voice_provider_import_enabled: true },
  isLoading: false,
  isError: false,
};

beforeEach(() => {
  capabilities.read = vi.fn(() => importEnabled);
});

describe("EditAgentDetails provider-import observability", () => {
  // A provider-synced agent can only be observed where the deployment pulls
  // provider calls in; what the capabilities say decides the explanation.
  it("reads the deployment's capabilities", () => {
    renderWith("vapi", "existing");
    expect(capabilities.read).toHaveBeenCalled();
    expect(
      screen.getByText("Enable if you want to monitor this agent"),
    ).toBeInTheDocument();
  });

  it("explains an unavailable deployment", () => {
    capabilities.read = vi.fn(() => ({
      data: { voice_provider_import_enabled: false },
      isLoading: false,
      isError: false,
    }));
    renderWith("vapi", "existing");
    expect(
      screen.getByText(/Provider-import observability is unavailable/),
    ).toBeInTheDocument();
  });

  it("says so when the capabilities could not be read", () => {
    capabilities.read = vi.fn(() => ({
      data: undefined,
      isLoading: false,
      isError: true,
    }));
    renderWith("vapi", "existing");
    expect(
      screen.getByText(/Unable to verify whether provider-import/),
    ).toBeInTheDocument();
  });
});

describe("EditAgentDetails sync with provider", () => {
  // The form seeds an empty string for an agent with no provider; the API gives
  // null; a blank-only string is no provider either.
  it.each([null, undefined, "", "   "])(
    "is not offered to a voice agent whose provider is %j",
    (provider) => {
      renderWith(provider);
      expect(screen.queryByText("Sync with provider")).not.toBeInTheDocument();
      // Only the button is gated; the Assistant ID field stays.
      expect(screen.getByLabelText("assistantId")).toBeInTheDocument();
    },
  );

  it("is offered to a voice Vapi agent", () => {
    renderWith("vapi");
    expect(screen.getByText("Sync with provider")).toBeInTheDocument();
  });

  it("is not offered to a LiveKit agent", () => {
    renderWith("livekit");
    expect(screen.queryByText("Sync with provider")).not.toBeInTheDocument();
  });

  it("renders after the API key input when keys are mandatory", () => {
    renderWith("vapi", "existing", false);
    const apiKeyInput = screen.getByLabelText("apiKey");
    const syncButton = screen.getByRole("button", {
      name: "Sync with provider",
    });
    expect(
      apiKeyInput.compareDocumentPosition(syncButton) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });
});

describe("EditAgentDetails auto-sync with provider", () => {
  // Typing a new Assistant ID or key syncs on its own after a short pause, but
  // only for an agent that has a provider: the same test as the button's.
  const typeInto = (label, value) =>
    fireEvent.change(screen.getByLabelText(label), { target: { value } });

  it.each(["assistantId", "apiKey"])(
    "syncs when %s is typed into an agent with a provider",
    async (label) => {
      axios.post.mockClear();
      renderWith("vapi");
      typeInto(label, "changed");
      await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1), {
        timeout: 3000,
      });
    },
  );

  it.each(["assistantId", "apiKey"])(
    "does not sync when %s is typed into an agent whose provider is blank",
    async (label) => {
      axios.post.mockClear();
      renderWith("   ");
      typeInto(label, "changed");
      // Longer than the pause before a sync starts.
      await new Promise((resolve) => setTimeout(resolve, 900));
      expect(axios.post).not.toHaveBeenCalled();
    },
  );
});
