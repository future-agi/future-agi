import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import ConnectAgentDrawer from "../../workspace/agents/ConnectAgentDrawer";

// The hosted build has no Vapi chat connector: a chat agent isn't offered
// Vapi and is told why, while a voice agent still gets Vapi's voice form.
vi.mock("src/api/agents/connectedAgents", async (actual) => ({
  ...(await actual()),
  useConnectedAgentsInfinite: () => ({
    data: { items: [], total: 0 },
    isLoading: false,
  }),
}));

vi.mock("src/api/harness/harness", async (actual) => ({
  ...(await actual()),
  preflightHarnessJob: vi.fn(),
  createHarnessJob: vi.fn(),
}));

// Agent reading is on, so a chat agent has more than one way and the list shows.
vi.mock("src/api/agents/agentConnect", async (actual) => ({
  ...(await actual()),
  useConnectAvailability: () => ({
    data: { readingEnabled: true },
    isPending: false,
    isError: false,
  }),
}));

vi.mock("src/auth/hooks", async (actual) => ({
  ...(await actual()),
  useAuthContext: () => ({ role: "Member" }),
}));

// Vapi's form asks whether this deployment can import calls.
vi.mock("src/hooks/useCapabilities", async (actual) => ({
  ...(await actual()),
  useCapabilities: () => ({ data: { voice_provider_import_enabled: true } }),
}));

// The drawer's agent list, version and fit; their own tests cover them.
vi.mock("src/api/agents/agentDetail", () => ({
  useAgentDetail: () => ({ data: undefined }),
  useAgentVersion: () => ({ data: null }),
}));
vi.mock("../starts/useAgentFit", () => ({
  useAdaptedVersion: () => ({ version: null }),
  useFit: () => ({
    fit: null,
    reading: false,
    counted: true,
    retry: () => {},
  }),
}));
vi.mock("src/api/harness/releases", async () => {
  const { useMutation } = await import("@tanstack/react-query");
  return {
    useConnectAgentInPlace: () => useMutation({ mutationFn: vi.fn() }),
  };
});
vi.mock("../../workspace/agents/SyncVersionButton", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/agent-playground/connected/detail/AgentVersionSelect",
  () => ({ default: () => null }),
);

const REASON = "Vapi chat agents can't be connected yet.";

const openWays = (agentType) => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ConnectAgentDrawer
        open
        env={{ id: "env-1", name: "Refund desk", agentType }}
        onClose={vi.fn()}
      />
    </QueryClientProvider>,
  );
  const word = agentType === "voice" ? "voice" : "chat";
  fireEvent.click(
    screen.getByRole("button", {
      name: new RegExp(`Connect a new ${word} agent`),
    }),
  );
  fireEvent.click(screen.getByRole("tab", { name: /Hosted platforms/ }));
};

describe("Vapi for a chat or a voice agent", () => {
  it("doesn't offer Vapi to a chat agent, and says why", () => {
    openWays("text");
    expect(screen.queryByRole("button", { name: "Connect Vapi" })).toBeNull();
    expect(
      screen.getByRole("button", { name: "Connect Retell AI" }),
    ).toBeInTheDocument();
    expect(screen.getByText(REASON)).toBeInTheDocument();
  });

  it("still opens Vapi's voice form for a voice agent", () => {
    openWays("voice");
    expect(screen.queryByText(REASON)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Connect Vapi" }));
    expect(screen.getByText("Vapi API key")).toBeInTheDocument();
    expect(screen.getByText("Assistant ID")).toBeInTheDocument();
    expect(screen.getByText("Web simulation (WebRTC)")).toBeInTheDocument();
    expect(screen.queryByText("Agent type")).toBeNull();
  });
});
