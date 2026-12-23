import React from "react";
import { MutationCache, QueryClient } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { act, fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import { handleError } from "src/utils/queryErrorHandler";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ orgLimit: {} }),
}));
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ agentDefinitionId: "agent-1" }),
}));
vi.mock("src/api/knowledge-base/files", () => ({
  useKnowledgeBaseList: () => ({ data: [] }),
}));
const { enqueueSnackbar } = vi.hoisted(() => ({ enqueueSnackbar: vi.fn() }));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar,
  useSnackbar: () => ({ enqueueSnackbar }),
}));
vi.mock(
  "src/components/custom-model-dropdown/CustomModelDropdownControl",
  () => ({ default: () => null }),
);

const { default: axios } = await import("src/utils/axios");
const { default: useSimulationAccess } = await import(
  "src/sections/simulate/environments/hooks/useSimulationAccess"
);
const { useAgentDetailsStore } = await import("../store/agentDetailsStore");
const { default: AgentConfigurationView } = await import(
  "../AgentConfiguration/AgentConfigurationView"
);
const { default: UpdateKeysDialog } = await import(
  "../AgentConfiguration/UpdateKeysDialog"
);

const version = (id, description, snapshot = {}) => ({
  id,
  agent_kind: "source",
  configuration_snapshot: {
    agent_name: "Support agent",
    agent_type: "text",
    provider: null,
    languages: ["en"],
    observability_enabled: false,
    description,
    inbound: true,
    contact_number: "",
    commit_message: "First version",
    ...snapshot,
  },
});

const showVersion = (details) =>
  act(() =>
    useAgentDetailsStore.setState({
      agentDetails: details,
      selectedVersion: details.id,
    }),
  );
const description = () => screen.getByLabelText(/Prompt\/Chains/);
const type = (field, value) => fireEvent.change(field, { target: { value } });

// The app's own mutation cache handler, which toasts what no form reports.
const appQueryClient = () =>
  new QueryClient({
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: { mutations: { retry: false } },
  });

beforeEach(() => {
  axios.post.mockReset();
  axios.get.mockResolvedValue({ data: {} });
  enqueueSnackbar.mockReset();
  showVersion(version("v1", "Answers support questions"));
});

describe("editing an agent version", () => {
  it("keeps unsaved edits, and the Save button, when the version is read again", async () => {
    render(<AgentConfigurationView />);
    type(description(), "My unsaved prompt");
    await screen.findByRole("button", { name: "Save" });

    showVersion(version("v1", "Changed by someone else"));

    expect(description()).toHaveValue("My unsaved prompt");
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("loads what changed in the meantime once the edits are cancelled", async () => {
    render(<AgentConfigurationView />);
    type(description(), "My unsaved prompt");
    showVersion(version("v1", "Changed by someone else"));

    await userEvent.click(
      await screen.findByRole("button", { name: "Cancel" }),
    );

    await waitFor(() =>
      expect(description()).toHaveValue("Changed by someone else"),
    );
  });

  it("follows a new read while nothing is edited", async () => {
    render(<AgentConfigurationView />);

    showVersion(version("v1", "Changed by someone else"));

    await waitFor(() =>
      expect(description()).toHaveValue("Changed by someone else"),
    );
  });

  it("loads another version's values over unsaved edits", async () => {
    render(<AgentConfigurationView />);
    type(description(), "My unsaved prompt");

    showVersion(version("v2", "The second version"));

    await waitFor(() =>
      expect(description()).toHaveValue("The second version"),
    );
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
  });

  it("says a failed save once, beside the form", async () => {
    axios.post.mockRejectedValue({
      error: "An environment manages this agent; change it from there",
      message: "An environment manages this agent; change it from there",
      statusCode: 409,
    });
    render(<AgentConfigurationView />, { queryClient: appQueryClient() });
    type(description(), "My unsaved prompt");

    await userEvent.click(await screen.findByRole("button", { name: "Save" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "An environment manages this agent; change it from there",
    );
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(description()).toHaveValue("My unsaved prompt");
  });

  it("keeps a viewer from saving", async () => {
    useSimulationAccess.mockReturnValue({ canEdit: false });
    try {
      render(<AgentConfigurationView />);
      type(description(), "My unsaved prompt");

      expect(
        await screen.findByRole("button", { name: "Save" }),
      ).toBeDisabled();
    } finally {
      useSimulationAccess.mockReturnValue({ canEdit: true });
    }
  });
});

describe("UpdateKeysDialog", () => {
  const hosted = {
    ...version("v1", "Answers", {
      agent_type: "voice",
      provider: "vapi",
      assistant_id: "asst_1",
      authentication_method: "api_key",
    }),
    agent_kind: "hosted",
    api_key: "synthetic-key",
  };

  it("shows why the keys were not saved, once, and stays open", async () => {
    const onComplete = vi.fn();
    // Checking the key and the assistant passes; saving them is refused.
    axios.post.mockImplementation(async (url) => {
      if (/verify/.test(url)) return { data: {} };
      throw { error: "The provider refused this key", statusCode: 400 };
    });
    render(
      <UpdateKeysDialog
        open
        onClose={vi.fn()}
        onComplete={onComplete}
        agentDetails={hosted}
        agentDefinitionId="agent-1"
      />,
      { queryClient: appQueryClient() },
    );
    type(screen.getByLabelText(/API Key/), "synthetic-new-key");

    await userEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "The provider refused this key",
    );
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(onComplete).not.toHaveBeenCalled();
    expect(screen.getByLabelText(/API Key/)).toHaveValue("synthetic-new-key");
  });
});
