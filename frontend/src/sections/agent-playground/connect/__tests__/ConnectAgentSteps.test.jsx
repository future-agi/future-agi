import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import { AgentDetails, FoundAgents } from "../ConnectAgentSteps";

vi.mock(
  "src/api/simulate-environments/environments",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useUploadSecretFile: () => ({ mutate: vi.fn(), isPending: false }),
  }),
);

vi.mock("src/api/simulate-environments/sandboxLogs", () => ({
  useAgentScanLogs: () => ({
    data: null,
    isLoading: false,
    error: null,
    refetch: vi.fn(),
    isFetching: false,
    download: vi.fn(),
    hasMore: false,
    loadMore: vi.fn(),
    loadingMore: false,
  }),
}));

const makeAgent = (overrides = {}) => ({
  name: "support-agent",
  subfolder: "",
  entry: "agent.py",
  framework: { name: "langgraph", version: null, label: null },
  confidence: "high",
  estimates: { tools: 9, prompt_files: 2 },
  ...overrides,
});

describe("AgentDetails", () => {
  it("labels the Name input and marks it required for assistive tech", () => {
    const { container } = render(
      <AgentDetails
        name=""
        onName={vi.fn()}
        envNames={[]}
        values={{}}
        onValue={vi.fn()}
        extra={[]}
        onExtra={vi.fn()}
      />,
    );

    const input = screen.getByPlaceholderText("Support agent");
    expect(input).toHaveAttribute("aria-required", "true");
    const label = container.querySelector(`label[for="${input.id}"]`);
    expect(label).not.toBeNull();
    expect(label).toHaveTextContent("Name");
    expect(label.querySelector('[aria-hidden="true"]')).toHaveTextContent("*");
  });
});

describe("FoundAgents tool count display", () => {
  const renderCard = (agent) =>
    render(
      <FoundAgents
        scan={{ status: "found", agents: [agent], truncated: false }}
        picked={null}
        onPick={vi.fn()}
        onManual={vi.fn()}
      />,
    );

  it("shows tool count for a recognised framework with detected tools", () => {
    const { unmount } = renderCard(
      makeAgent({
        framework: { name: "langgraph" },
        confidence: "high",
        estimates: { tools: 9, prompt_files: 2 },
      }),
    );

    expect(screen.getByTestId("found-agent-support-agent")).toHaveTextContent(
      "about 9 tools · 2 prompt files · high confidence",
    );
    unmount();

    renderCard(
      makeAgent({
        framework: { name: "langgraph" },
        confidence: "high",
        estimates: { tools: 1, prompt_files: 1 },
      }),
    );
    expect(screen.getByTestId("found-agent-support-agent")).toHaveTextContent(
      "about 1 tool · 1 prompt file · high confidence",
    );
  });

  it("renders tools not counted yet when tools is 0 on unknown or missing framework", () => {
    const { unmount } = renderCard(
      makeAgent({
        framework: { name: "unknown" },
        confidence: "medium",
        estimates: { tools: 0, prompt_files: 1 },
      }),
    );

    const card = screen.getByTestId("found-agent-support-agent");
    expect(card).toHaveTextContent("tools not counted yet");
    expect(card).not.toHaveTextContent("0 tools");
    unmount();

    renderCard(
      makeAgent({
        framework: null,
        confidence: "high",
        estimates: { tools: 0 },
      }),
    );
    const missingFwCard = screen.getByTestId("found-agent-support-agent");
    expect(missingFwCard).toHaveTextContent("tools not counted yet");
    expect(missingFwCard).not.toHaveTextContent("0 tools");
  });

  it("renders tools not counted yet when tools is 0 on low confidence", () => {
    renderCard(
      makeAgent({
        framework: { name: "langgraph" },
        confidence: "low",
        estimates: { tools: 0, prompt_files: 0 },
      }),
    );

    const card = screen.getByTestId("found-agent-support-agent");
    expect(card).toHaveTextContent("tools not counted yet");
    expect(card).not.toHaveTextContent("0 tools");
  });

  it("renders tools not counted yet when tools is null or tools_counted is false", () => {
    const { unmount } = renderCard(
      makeAgent({
        framework: { name: "langgraph" },
        confidence: "high",
        estimates: { tools: null, prompt_files: 1 },
      }),
    );

    const card = screen.getByTestId("found-agent-support-agent");
    expect(card).toHaveTextContent("tools not counted yet");
    expect(card).not.toHaveTextContent("0 tools");
    expect(card).not.toHaveTextContent("null");
    unmount();

    renderCard(
      makeAgent({
        framework: { name: "langgraph" },
        confidence: "high",
        estimates: { tools: 0, tools_counted: false },
      }),
    );
    const uncountedCard = screen.getByTestId("found-agent-support-agent");
    expect(uncountedCard).toHaveTextContent("tools not counted yet");
    expect(uncountedCard).not.toHaveTextContent("0 tools");
  });

  it("renders tools not counted yet when tools is 0 on other or custom_loop frameworks", () => {
    const { unmount } = renderCard(
      makeAgent({
        framework: { name: "other", version: null, label: "Omega" },
        confidence: "high",
        estimates: { tools: 0, prompt_files: 1 },
      }),
    );

    const otherCard = screen.getByTestId("found-agent-support-agent");
    expect(otherCard).toHaveTextContent("tools not counted yet");
    expect(otherCard).not.toHaveTextContent("0 tools");
    unmount();

    renderCard(
      makeAgent({
        framework: { name: "custom_loop", version: null, label: null },
        confidence: "high",
        estimates: { tools: 0, prompt_files: 1 },
      }),
    );

    const customLoopCard = screen.getByTestId("found-agent-support-agent");
    expect(customLoopCard).toHaveTextContent("tools not counted yet");
    expect(customLoopCard).not.toHaveTextContent("0 tools");
  });

  it("keeps a real zero meaningful on a high-confidence recognised framework", () => {
    renderCard(
      makeAgent({
        framework: { name: "langgraph" },
        confidence: "high",
        estimates: { tools: 0, prompt_files: 1 },
      }),
    );

    const card = screen.getByTestId("found-agent-support-agent");
    expect(card).toHaveTextContent(
      "about 0 tools · 1 prompt file · high confidence",
    );
    expect(card).not.toHaveTextContent("tools not counted yet");
  });
});

describe("FoundAgents", () => {
  it("renders LangGraph.js for a TypeScript entry and matches it in search", () => {
    const agents = [
      {
        name: "recruiting-screener",
        subfolder: "",
        entry: "src/main.ts",
        framework: { name: "langgraph", version: null, label: null },
        confidence: "high",
        estimates: { tools: 6, prompt_files: 0 },
      },
      ...Array.from({ length: 5 }, (_, i) => ({
        name: `py-agent-${i}`,
        subfolder: `agents/py_${i}`,
        entry: `agents/py_${i}/main.py`,
        framework: { name: "langgraph", version: null, label: null },
        confidence: "high",
        estimates: { tools: 1, prompt_files: 0 },
      })),
    ];

    render(
      <FoundAgents
        scan={{ status: "found", agents }}
        picked={null}
        onPick={vi.fn()}
        onManual={vi.fn()}
      />,
    );

    expect(screen.getByTestId("found-agent-recruiting-screener")).toHaveTextContent(
      "LangGraph.js",
    );
    expect(screen.getByTestId("found-agent-py-agent-0")).not.toHaveTextContent(
      "LangGraph.js",
    );

    fireEvent.change(screen.getByLabelText("Search the agents found"), {
      target: { value: "langgraph.js" },
    });
    expect(
      screen.getByTestId("found-agent-recruiting-screener"),
    ).toBeInTheDocument();
    expect(screen.queryByTestId("found-agent-py-agent-0")).toBeNull();
  });

  it("forwards envSources to CodeEnvValues so file origins appear per key", () => {
    render(
      <AgentDetails
        name="Support agent"
        onName={vi.fn()}
        envNames={["DEV_TOKEN", "EXAMPLE_KEY"]}
        requiredEnvNames={["DEV_TOKEN", "EXAMPLE_KEY"]}
        envSources={{
          DEV_TOKEN: [".env.dev"],
          EXAMPLE_KEY: [".env.example"],
        }}
        values={{}}
        onValue={vi.fn()}
        extra={[]}
        onExtra={vi.fn()}
      />,
    );
    expect(screen.getByTestId("env-source-DEV_TOKEN")).toHaveTextContent(
      "From .env.dev",
    );
    expect(screen.getByTestId("env-source-EXAMPLE_KEY")).toHaveTextContent(
      "From .env.example",
    );
  });
});
