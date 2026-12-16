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
});
