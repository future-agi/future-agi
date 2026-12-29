import React from "react";
import PropTypes from "prop-types";
import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  act,
  render,
  screen,
  waitFor,
  within,
  fireEvent,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";

// Keep the real `endpoints` so the create-version URL is the one the page
// really posts to; only the axios instance is stubbed.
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

// The chat branch renders the model picker, which runs its own queries; this
// test is about the switch, not the picker.
vi.mock(
  "src/components/custom-model-dropdown/CustomModelDropdownControl",
  () => ({
    default: () => null,
  }),
);

const { default: axios, endpoints } = await import("src/utils/axios");
const { agentKeys } = await import("src/api/agents/agentKeys");
const { useAgentVersionDetail } = await import("src/api/agents/agentDetail");
const { default: AgentConfigurationView } = await import(
  "../AgentConfiguration/AgentConfigurationView"
);
const { default: AddNewVersionDrawer } = await import(
  "../VersionManagement/AddNewVersionDrawer"
);

const CREATE_URL = endpoints.agentDefinitions.createVersion("agent-1");

const testTheme = createTheme({
  palette: palette("light"),
  spacing: (factor) => `${0.25 * factor}rem`,
});

let client;
beforeEach(() => {
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, staleTime: Infinity },
      mutations: { retry: false },
    },
  });
});

const showVersion = (details) =>
  client.setQueryData(agentKeys.version("agent-1", "v1"), details);

function AgentPage() {
  const { data } = useAgentVersionDetail("agent-1", "v1");
  return <AgentConfigurationView agentDetails={data} />;
}

function Providers({ children }) {
  return (
    <QueryClientProvider client={client}>
      <ThemeProvider theme={testTheme}>{children}</ThemeProvider>
    </QueryClientProvider>
  );
}
Providers.propTypes = { children: PropTypes.node };

// The version-detail shape the page reads: agent_kind sits beside the snapshot.
function versionDetail({ kind, apiKey, ...snapshot }) {
  return {
    id: "v1",
    agent_kind: kind,
    ...(apiKey ? { api_key: apiKey } : {}),
    configuration_snapshot: {
      agent_name: "Support agent",
      languages: ["en"],
      assistant_id: null,
      observability_enabled: false,
      description: "Answers support questions",
      inbound: true,
      contact_number: "",
      commit_message: "",
      ...snapshot,
    },
  };
}

const CHAT = { agent_type: "text", provider: null };
const VOICE_LIVEKIT = { agent_type: "voice", provider: "livekit" };
const VOICE_LIVEKIT_OUTBOUND = { ...VOICE_LIVEKIT, inbound: false };

const VAPI = {
  agent_type: "voice",
  provider: "vapi",
  authentication_method: "api_key",
};
const SOURCE_VAPI = versionDetail({ kind: "source", ...VAPI });
// A code agent that already holds a key and an assistant id, so the form is valid before anything is cleared.
const SOURCE_VAPI_OUTBOUND_WITH_KEY = versionDetail({
  kind: "source",
  apiKey: "sk-test",
  ...VAPI,
  assistant_id: "asst_1",
  inbound: false,
});
const HOSTED_VAPI = versionDetail({
  kind: "hosted",
  apiKey: "sk-test",
  ...VAPI,
  assistant_id: "asst_1",
});
const HOSTED_VAPI_ON = versionDetail({
  kind: "hosted",
  apiKey: "sk-test",
  ...VAPI,
  assistant_id: "asst_1",
  observability_enabled: true,
});

const MOUNTS = [
  {
    name: "the agent page",
    mount: () =>
      render(
        <Providers>
          <AgentPage />
        </Providers>,
      ),
    save: async () =>
      fireEvent.click(await screen.findByRole("button", { name: "Save" })),
  },
  {
    name: "the new-version drawer",
    mount: () =>
      render(
        <Providers>
          <AddNewVersionDrawer
            open
            onClose={vi.fn()}
            latestVersion={1}
            versionId="v1"
          />
        </Providers>,
      ),
    save: async () => {
      const button = await screen.findByRole("button", {
        name: "Create version v2",
      });
      await waitFor(() => expect(button).toBeEnabled());
      fireEvent.click(button);
    },
  },
];

const switchBox = () =>
  within(screen.getByText("Enable Observability").closest("label")).getByRole(
    "checkbox",
  );

// Dirties the form with an unrelated field and fills the required message.
function editDescriptionAndCommit() {
  fireEvent.change(screen.getByLabelText(/Prompt\/Chains/), {
    target: { value: "A new prompt" },
  });
  fireEvent.change(
    screen.getByLabelText(/Commit Message|What's changing in this version/),
    { target: { value: "Change the prompt" } },
  );
}

const createBody = () => {
  const call = axios.post.mock.calls.find(([url]) => url === CREATE_URL);
  return call ? call[1] : undefined;
};

beforeEach(() => {
  vi.clearAllMocks();
  axios.get.mockImplementation(async (url) =>
    String(url).includes("/api/capabilities/")
      ? { data: { voice_provider_import_enabled: true } }
      : { data: {} },
  );
  axios.post.mockImplementation(async (url) =>
    url === CREATE_URL
      ? { data: { message: "saved", version: { id: "v2" } } }
      : { data: {} },
  );
});

describe.each(MOUNTS)("observability switch on $name", ({ mount, save }) => {
  describe.each([
    ["a chat code agent", CHAT],
    ["a voice code agent", VOICE_LIVEKIT],
    ["an outbound voice code agent", VOICE_LIVEKIT_OUTBOUND],
  ])("for %s", (_label, snapshot) => {
    const seed = (extra = {}) =>
      showVersion(versionDetail({ kind: "source", ...snapshot, ...extra }));

    it("renders the switch enabled with no key and no agent id", async () => {
      seed();
      mount();

      await screen.findByText("Enable Observability");
      expect(switchBox()).toBeEnabled();
      expect(switchBox()).not.toBeChecked();
    });

    it("sends observability_enabled true when it is ticked and saved", async () => {
      seed();
      mount();
      await screen.findByText("Enable Observability");

      await userEvent.click(switchBox());
      editDescriptionAndCommit();
      await save();

      await waitFor(() => expect(createBody()).toBeDefined());
      expect(createBody().observability_enabled).toBe(true);
    });

    it("keeps it on when an unrelated field is saved", async () => {
      seed({ observability_enabled: true });
      mount();
      await screen.findByText("Enable Observability");

      // Nothing in the form may untick it for want of a key or an agent id.
      expect(switchBox()).toBeChecked();

      editDescriptionAndCommit();
      await save();

      await waitFor(() => expect(createBody()).toBeDefined());
      expect(createBody().observability_enabled).toBe(true);
      expect(switchBox()).toBeChecked();
    });
  });

  it("shows no switch for a hosted chat agent", async () => {
    showVersion(versionDetail({ kind: "hosted", ...CHAT }));
    mount();

    await screen.findByLabelText(/Prompt\/Chains/);
    expect(screen.queryByText("Enable Observability")).toBeNull();
  });

  it("keeps the switch of a hosted vapi agent disabled without a key", async () => {
    showVersion(
      versionDetail({
        kind: "hosted",
        agent_type: "voice",
        provider: "vapi",
        authentication_method: "api_key",
      }),
    );
    mount();

    await screen.findByText("Enable Observability");
    expect(switchBox()).toBeDisabled();
  });
});

// Only the commit message is filled: these cases need the description to stay empty.
function dirtyWithCommitOnly() {
  fireEvent.change(
    screen.getByLabelText(/Commit Message|What's changing in this version/),
    { target: { value: "Turn observability on" } },
  );
}

describe.each(MOUNTS)("empty description on $name", ({ mount, save }) => {
  describe.each([
    ["a chat code agent", CHAT],
    ["a voice code agent", VOICE_LIVEKIT],
  ])("for %s", (_label, snapshot) => {
    it("saves with the switch on when the stored Agent holds the instructions", async () => {
      showVersion(
        versionDetail({
          kind: "source",
          ...snapshot,
          description: "",
        }),
      );
      mount();
      await screen.findByText("Enable Observability");

      await userEvent.click(switchBox());
      dirtyWithCommitOnly();
      await save();

      await waitFor(() => expect(createBody()).toBeDefined());
      expect(createBody().observability_enabled).toBe(true);
    });
  });

  it("still refuses an empty description for a hosted agent", async () => {
    showVersion(
      versionDetail({
        kind: "hosted",
        ...CHAT,
        description: "",
      }),
    );
    mount();
    await screen.findByLabelText(/Prompt\/Chains/);

    dirtyWithCommitOnly();
    await save();
    expect(
      await screen.findByText("Description is required"),
    ).toBeInTheDocument();
    expect(createBody()).toBeUndefined();
  });
});

describe.each(MOUNTS)("required marks on $name", ({ mount }) => {
  it("does not mark the assistant id and the API key required for a code agent whose switch is on", async () => {
    showVersion(SOURCE_VAPI);
    mount();
    await screen.findByText("Enable Observability");

    await userEvent.click(switchBox());
    expect(switchBox()).toBeChecked();

    expect(screen.getByLabelText(/Assistant ID/)).not.toBeRequired();
    expect(screen.getByLabelText(/Provider API Key/)).not.toBeRequired();
  });

  it("does not mark the authentication method required for a code agent whose switch is on", async () => {
    showVersion(SOURCE_VAPI);
    mount();
    await screen.findByText("Enable Observability");

    await userEvent.click(switchBox());
    expect(switchBox()).toBeChecked();

    expect(screen.getByLabelText(/Authentication Method/)).not.toBeRequired();
  });

  it("marks them required for a hosted agent whose switch is on, and not when it is off", async () => {
    showVersion(HOSTED_VAPI);
    mount();
    await screen.findByText("Enable Observability");

    expect(screen.getByLabelText(/Assistant ID/)).not.toBeRequired();
    expect(screen.getByLabelText(/Provider API Key/)).not.toBeRequired();
    expect(screen.getByLabelText(/Authentication Method/)).not.toBeRequired();

    await userEvent.click(switchBox());
    expect(switchBox()).toBeChecked();

    expect(screen.getByLabelText(/Assistant ID/)).toBeRequired();
    expect(screen.getByLabelText(/Provider API Key/)).toBeRequired();
    expect(screen.getByLabelText(/Authentication Method/)).toBeRequired();
  });
});

const verifyPosts = () =>
  axios.post.mock.calls.filter(
    ([url]) =>
      url === endpoints.agentDefinitions.verifyApiKey ||
      url === endpoints.agentDefinitions.verifyAssistantId,
  );

describe.each(MOUNTS)(
  "voice rule for a code agent on $name",
  ({ mount, save }) => {
    it("saves a code vapi agent with the switch on and no key or assistant id", async () => {
      showVersion(SOURCE_VAPI);
      mount();
      await screen.findByText("Enable Observability");

      await userEvent.click(switchBox());
      editDescriptionAndCommit();
      await save();

      await waitFor(() => expect(createBody()).toBeDefined());
      expect(createBody().observability_enabled).toBe(true);
      expect(verifyPosts()).toEqual([]);
    });

    it("still blocks an outbound code vapi agent that has lost its API key", async () => {
      showVersion(SOURCE_VAPI_OUTBOUND_WITH_KEY);
      mount();
      await screen.findByText("Enable Observability");

      await userEvent.click(switchBox());
      editDescriptionAndCommit();

      fireEvent.change(screen.getByLabelText(/Provider API Key/), {
        target: { value: "" },
      });

      expect(await screen.findByText("API key is required")).toBeVisible();
      await save();
      // Let the form rule finish before reading the calls.
      await act(async () => {
        await new Promise((resolve) => setTimeout(resolve, 50));
      });
      expect(createBody()).toBeUndefined();
    });
  },
);

describe.each(MOUNTS)(
  "version read after mount on $name",
  ({ mount, save }) => {
    it("renders the switch enabled and sends observability_enabled true", async () => {
      // The version detail arrives after the form is on screen.
      showVersion({});
      mount();
      act(() => {
        showVersion(SOURCE_VAPI);
      });

      await screen.findByText("Enable Observability");
      expect(switchBox()).toBeEnabled();

      await userEvent.click(switchBox());
      editDescriptionAndCommit();
      await save();

      await waitFor(() => expect(createBody()).toBeDefined());
      expect(createBody().observability_enabled).toBe(true);
    });
  },
);

describe.each(MOUNTS)("hosted agents on $name", ({ mount, save }) => {
  it("sends no observability_enabled for a hosted chat agent", async () => {
    showVersion(
      versionDetail({
        kind: "hosted",
        ...CHAT,
        observability_enabled: true,
      }),
    );
    mount();
    await screen.findByLabelText(/Prompt\/Chains/);

    editDescriptionAndCommit();
    await save();

    await waitFor(() => expect(createBody()).toBeDefined());
    expect(createBody()).not.toHaveProperty("observability_enabled");
  });

  it.each([
    ["Provider API Key", /Provider API Key/],
    ["Assistant ID", /Assistant ID/],
  ])(
    "unticks the switch of a hosted voice agent when its %s is cleared",
    async (_label, field) => {
      showVersion(HOSTED_VAPI_ON);
      mount();
      await screen.findByText("Enable Observability");
      expect(switchBox()).toBeChecked();

      fireEvent.change(screen.getByLabelText(field), {
        target: { value: "" },
      });

      await waitFor(() => expect(switchBox()).not.toBeChecked());
      expect(switchBox()).toBeDisabled();
    },
  );
});

describe.each(MOUNTS)("LiveKit and prompt marks on $name", ({ mount }) => {
  // The agent-name input shares its label with the first field, so it is found by placeholder.
  const marked = () => [
    screen.getByLabelText(/Prompt\/Chains/),
    screen.getByLabelText(/LiveKit Server URL/),
    screen.getByLabelText(/LiveKit API Key/),
    screen.getByLabelText(/LiveKit API Secret/),
    screen.getByPlaceholderText("e.g. test-agent"),
  ];

  it("marks none of the five fields required for a code LiveKit voice agent", async () => {
    showVersion(versionDetail({ kind: "source", ...VOICE_LIVEKIT }));
    mount();
    await screen.findByLabelText(/LiveKit Server URL/);

    marked().forEach((field) => expect(field).not.toBeRequired());
  });

  it("marks all five fields required for a hosted LiveKit voice agent", async () => {
    showVersion(versionDetail({ kind: "hosted", ...VOICE_LIVEKIT }));
    mount();
    await screen.findByLabelText(/LiveKit Server URL/);

    marked().forEach((field) => expect(field).toBeRequired());
  });
});

describe.each(MOUNTS)(
  "description in the saved body on $name",
  ({ mount, save }) => {
    it.each([
      ["a chat code agent", CHAT],
      ["a voice code agent", VOICE_LIVEKIT],
    ])("sends an empty description for %s", async (_label, snapshot) => {
      showVersion(
        versionDetail({
          kind: "source",
          ...snapshot,
          description: "",
        }),
      );
      mount();
      await screen.findByText("Enable Observability");

      await userEvent.click(switchBox());
      dirtyWithCommitOnly();
      await save();

      await waitFor(() => expect(createBody()).toBeDefined());
      expect(createBody()).toHaveProperty("description", "");
    });

    it("sends a hosted agent's description as it is", async () => {
      showVersion(
        versionDetail({
          kind: "hosted",
          ...CHAT,
          description: "Answers support questions",
        }),
      );
      mount();
      await screen.findByLabelText(/Prompt\/Chains/);

      dirtyWithCommitOnly();
      await save();

      await waitFor(() => expect(createBody()).toBeDefined());
      expect(createBody()).toHaveProperty(
        "description",
        "Answers support questions",
      );
      expect(createBody()).not.toHaveProperty("observability_enabled");
    });
  },
);
