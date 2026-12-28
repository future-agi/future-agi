import React from "react";
import { MutationCache, QueryClient } from "@tanstack/react-query";
import userEvent from "@testing-library/user-event";
import { fireEvent, screen, waitFor } from "@testing-library/react";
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
const { drawn } = vi.hoisted(() => ({ drawn: { form: 0 } }));
vi.mock("../AgentConfiguration/EditAgentDetails", async (importOriginal) => {
  const { default: EditAgentDetails } = await importOriginal();
  return {
    default: (props) => {
      drawn.form += 1;
      return <EditAgentDetails {...props} />;
    },
  };
});

const { default: axios } = await import("src/utils/axios");
const { default: useSimulationAccess } = await import(
  "src/sections/simulate/environments/hooks/useSimulationAccess"
);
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

const FIRST_VERSION = version("v1", "Answers support questions");
const mountForm = (options) => {
  const onVersionChange = vi.fn();
  const form = (details) => (
    <AgentConfigurationView
      agentDetails={details}
      onVersionChange={onVersionChange}
    />
  );
  const { rerender, unmount } = render(form(FIRST_VERSION), options);
  return {
    onVersionChange,
    unmount,
    showVersion: (details) => rerender(form(details)),
  };
};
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
});

describe("editing an agent version", () => {
  it("keeps unsaved edits, and the Save button, when the version is read again", async () => {
    const { showVersion } = mountForm();
    type(description(), "My unsaved prompt");
    await screen.findByRole("button", { name: "Save" });

    showVersion(version("v1", "Changed by someone else"));

    expect(description()).toHaveValue("My unsaved prompt");
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("shows Save on the first edit without drawing the form again", async () => {
    mountForm();
    expect(screen.queryByRole("button", { name: "Save" })).toBeNull();
    drawn.form = 0;

    type(description(), "My unsaved prompt");

    await screen.findByRole("button", { name: "Save" });
    expect(drawn.form).toBe(0);
  });

  it("keeps a switch from Web to Phone when the version is read again", async () => {
    const voice = { agent_type: "voice", provider: "others" };
    const { showVersion } = mountForm();
    showVersion(version("v2", "Takes calls", voice));
    await userEvent.click(await screen.findByRole("button", { name: "Phone" }));

    showVersion(version("v2", "Changed by someone else", voice));

    expect(screen.getByRole("button", { name: "Phone" })).toHaveAttribute(
      "aria-pressed",
      "true",
    );
    expect(description()).toHaveValue("Takes calls");
    expect(screen.getByRole("button", { name: "Save" })).toBeEnabled();
  });

  it("loads what changed in the meantime once the edits are cancelled", async () => {
    const { showVersion } = mountForm();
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
    const { showVersion } = mountForm();

    showVersion(version("v1", "Changed by someone else"));

    await waitFor(() =>
      expect(description()).toHaveValue("Changed by someone else"),
    );
  });

  it("loads another version's values over unsaved edits", async () => {
    const { showVersion } = mountForm();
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
    mountForm({ queryClient: appQueryClient() });
    type(description(), "My unsaved prompt");

    await userEvent.click(await screen.findByRole("button", { name: "Save" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "An environment manages this agent; change it from there",
    );
    expect(enqueueSnackbar).not.toHaveBeenCalled();
    expect(description()).toHaveValue("My unsaved prompt");
  });

  it("opens the version it saved", async () => {
    axios.post.mockResolvedValue({ data: { version: { id: "v2" } } });
    const { onVersionChange } = mountForm();
    type(description(), "My new prompt");

    await userEvent.click(await screen.findByRole("button", { name: "Save" }));

    await waitFor(() => expect(onVersionChange).toHaveBeenCalledWith("v2"));
    expect(onVersionChange).toHaveBeenCalledTimes(1);
  });

  describe("when the form is left before the save ends", () => {
    const leaveWhileSaving = async () => {
      let settle;
      axios.post.mockImplementation(
        () =>
          new Promise((resolve, reject) => {
            settle = { resolve, reject };
          }),
      );
      const form = mountForm({ queryClient: appQueryClient() });
      type(description(), "My new prompt");
      await userEvent.click(
        await screen.findByRole("button", { name: "Save" }),
      );
      await waitFor(() => expect(settle).toBeDefined());
      form.unmount();
      return { ...form, settle };
    };

    it("announces the saved version and names it to the page, which is still open on another tab", async () => {
      const { onVersionChange, settle } = await leaveWhileSaving();

      settle.resolve({ data: { version: { id: "v2" } } });

      await waitFor(() =>
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          "Version updated successfully!",
          { variant: "success" },
        ),
      );
      expect(onVersionChange).toHaveBeenCalledWith("v2");
      expect(onVersionChange).toHaveBeenCalledTimes(1);
    });

    it("says once that the save failed", async () => {
      const { settle } = await leaveWhileSaving();

      settle.reject({ error: "This agent was deleted", statusCode: 404 });

      await waitFor(() =>
        expect(enqueueSnackbar).toHaveBeenCalledWith("This agent was deleted", {
          variant: "error",
        }),
      );
      expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    });
  });

  it("keeps a viewer from saving", async () => {
    useSimulationAccess.mockReturnValue({ canEdit: false });
    try {
      mountForm();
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

  it("saves once when Enter is pressed twice", async () => {
    axios.post.mockImplementation((url) =>
      /verify/.test(url)
        ? Promise.resolve({ data: {} })
        : new Promise(() => {}),
    );
    render(
      <UpdateKeysDialog
        open
        onClose={vi.fn()}
        onComplete={vi.fn()}
        agentDetails={hosted}
        agentDefinitionId="agent-1"
      />,
    );

    await userEvent.type(
      screen.getByLabelText(/API Key/),
      "-changed{Enter}{Enter}",
    );

    const saves = () =>
      axios.post.mock.calls.filter(([url]) => !/verify/.test(url));
    await waitFor(() => expect(saves()).toHaveLength(1));
    await userEvent.keyboard("{Enter}");
    expect(saves()).toHaveLength(1);
    expect(saves()[0][1].api_key).toBe("synthetic-key-changed");
  });
});
