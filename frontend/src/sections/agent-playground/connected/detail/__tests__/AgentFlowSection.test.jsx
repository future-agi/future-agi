import { describe, it, expect, vi, afterEach } from "vitest";
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MULTI_AGENT_STORED_AGENT } from "src/api/agents/_fixtures/agentDetail";
import AgentFlowSection from "../AgentFlowSection";

const BEHAVIOUR = MULTI_AGENT_STORED_AGENT.agent.behaviour;

const nodeButton = (name) =>
  screen.getByRole("button", { name: new RegExp(`^${name}[.,]`) });

const details = () => within(screen.getByTestId("agent-flow-details"));

const detailValue = (label) => {
  const term = details().getByText(label, { selector: "dt" });
  return term.nextElementSibling;
};

describe("AgentFlowSection", () => {
  it("draws one node per agent and shows the first one's details", () => {
    render(<AgentFlowSection behaviour={BEHAVIOUR} gaps={[]} />);
    expect(screen.getByText("Agents · 4")).toBeInTheDocument();
    expect(screen.getAllByTestId("agent-flow-node")).toHaveLength(4);
    expect(nodeButton("Main")).toHaveAttribute("aria-pressed", "true");
    expect(nodeButton("Researcher")).toHaveAttribute("aria-pressed", "false");
    expect(
      within(nodeButton("Main")).getByText("Starts here"),
    ).toBeInTheDocument();
    expect(screen.getAllByText("Starts here")).toHaveLength(1);
    expect(nodeButton("Main")).toHaveAccessibleName(
      "Main, starts here. Hands off to Researcher, Data analyst, Seat booking agent",
    );

    expect(detailValue("Name")).toHaveTextContent("Main");
    expect(detailValue("Role")).toHaveTextContent(
      "Coordinator · starts the conversation",
    );
    expect(detailValue("Prompt")).toHaveTextContent(
      "You coordinate a research team. Route each question.",
    );
    expect(detailValue("Tools")).toHaveTextContent("None");
    expect(
      within(detailValue("Hands off to"))
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["Researcher", "Data analyst", "Seat booking agent"]);
  });

  it("shows another agent when its node is clicked", () => {
    render(<AgentFlowSection behaviour={BEHAVIOUR} gaps={[]} />);
    fireEvent.click(nodeButton("Data analyst"));
    expect(nodeButton("Data analyst")).toHaveAttribute("aria-pressed", "true");
    expect(nodeButton("Main")).toHaveAttribute("aria-pressed", "false");
    expect(detailValue("Name")).toHaveTextContent("Data analyst");
    expect(detailValue("Role")).toHaveTextContent("Agent");
    expect(detailValue("Tools")).toHaveTextContent("run_sqlmake_chart");
    expect(
      within(detailValue("Hands off to"))
        .getAllByRole("button")
        .map((b) => b.textContent),
    ).toEqual(["Researcher"]);
  });

  it("follows a Hands off to link, including a hand-back to the coordinator", () => {
    render(<AgentFlowSection behaviour={BEHAVIOUR} gaps={[]} />);
    fireEvent.click(
      within(detailValue("Hands off to")).getByRole("button", {
        name: "Researcher",
      }),
    );
    expect(detailValue("Name")).toHaveTextContent("Researcher");
    expect(nodeButton("Researcher")).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(
      within(detailValue("Hands off to")).getByRole("button", {
        name: "Main",
      }),
    );
    expect(detailValue("Name")).toHaveTextContent("Main");
  });

  it("says when an agent has no prompt and hands off to no one", () => {
    render(<AgentFlowSection behaviour={BEHAVIOUR} gaps={[]} />);
    fireEvent.click(nodeButton("Seat booking agent"));
    expect(detailValue("Prompt")).toHaveTextContent(
      "No prompt found in the code",
    );
    expect(detailValue("Hands off to")).toHaveTextContent("None");
    expect(nodeButton("Seat booking agent")).toHaveAccessibleName(
      "Seat booking agent. No hand-offs",
    );
  });

  it("notes missing hand-offs only when the reading says so", () => {
    const { unmount } = render(
      <AgentFlowSection behaviour={BEHAVIOUR} gaps={[]} />,
    );
    expect(screen.queryByTestId("agent-flow-note")).toBeNull();
    unmount();
    render(
      <AgentFlowSection
        behaviour={BEHAVIOUR.map((u) => ({ ...u, transitions: [] }))}
        gaps={["flow_not_described"]}
      />,
    );
    expect(screen.getByTestId("agent-flow-note")).toHaveTextContent(
      "Hand-offs between these agents weren't found in the code.",
    );
    expect(screen.getAllByTestId("agent-flow-node")).toHaveLength(4);
  });

  it("calls a linked chain of prompts steps", () => {
    render(
      <AgentFlowSection
        behaviour={[
          { id: "main", instructions: "One.", transitions: ["prompt_2"] },
          { id: "prompt_2", instructions: "Two.", transitions: [] },
        ]}
      />,
    );
    expect(screen.getByText("Prompt chain")).toBeInTheDocument();
    expect(detailValue("Role")).toHaveTextContent("Step 1");
    fireEvent.click(nodeButton("Prompt 2"));
    expect(detailValue("Role")).toHaveTextContent("Step 2");
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it("steps through agents, toggles layout direction, and expands fullscreen", async () => {
    render(<AgentFlowSection behaviour={BEHAVIOUR} gaps={[]} />);
    expect(screen.getByText("Multi-agent")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Copy prompt" }),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Next agent" }));
    expect(detailValue("Name")).toHaveTextContent("Researcher");

    fireEvent.click(screen.getByRole("button", { name: "Previous agent" }));
    expect(detailValue("Name")).toHaveTextContent("Main");

    fireEvent.click(
      screen.getByRole("button", { name: "Switch to left-to-right layout" }),
    );
    expect(
      screen.getByRole("button", { name: "Switch to top-to-bottom layout" }),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Expand graph" }));
    expect(
      screen.getByTestId("agent-flow-graph-fullscreen"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Close graph" }));
    await waitFor(() => {
      expect(screen.queryByTestId("agent-flow-graph-fullscreen")).toBeNull();
    });
  });

  it("marks Copy prompt as copied only after the clipboard write resolves", async () => {
    const original = navigator.clipboard;
    try {
      const writeText = vi.fn(() => Promise.resolve());
      Object.defineProperty(navigator, "clipboard", {
        configurable: true,
        value: { writeText },
      });

      const { unmount } = render(
        <AgentFlowSection behaviour={BEHAVIOUR} gaps={[]} />,
      );
      fireEvent.click(screen.getByRole("button", { name: "Copy prompt" }));
      expect(writeText).toHaveBeenCalledWith(
        "You coordinate a research team. Route each question.",
      );
      await waitFor(() => {
        expect(
          screen.getByRole("button", { name: "Copied prompt" }),
        ).toBeInTheDocument();
      });
      unmount();

      // Rejected write keeps the button in its uncopied state.
      Object.defineProperty(navigator, "clipboard", {
        configurable: true,
        value: { writeText: vi.fn(() => Promise.reject(new Error("denied"))) },
      });
      const rejected = render(
        <AgentFlowSection behaviour={BEHAVIOUR} gaps={[]} />,
      );
      fireEvent.click(screen.getByRole("button", { name: "Copy prompt" }));
      await new Promise((r) => setTimeout(r, 20));
      expect(
        screen.queryByRole("button", { name: "Copied prompt" }),
      ).toBeNull();
      rejected.unmount();

      // Missing clipboard API also avoids showing "Copied".
      Object.defineProperty(navigator, "clipboard", {
        configurable: true,
        value: undefined,
      });
      render(<AgentFlowSection behaviour={BEHAVIOUR} gaps={[]} />);
      fireEvent.click(screen.getByRole("button", { name: "Copy prompt" }));
      await new Promise((r) => setTimeout(r, 20));
      expect(
        screen.queryByRole("button", { name: "Copied prompt" }),
      ).toBeNull();
    } finally {
      Object.defineProperty(navigator, "clipboard", {
        configurable: true,
        value: original,
      });
    }
  });

  it("renders peer workers without a false Starts here or Coordinator badge and cleans raw Python prompts", () => {
    render(
      <AgentFlowSection
        behaviour={[
          {
            id: "billing",
            instructions:
              '"You are a senior Billing & Revenue Operations specialist.\\n" + _load_skill("refund-policy") + "\\nAlways check account status and 90-day credit limits before issuing credits."',
            tools: ["issue_credit"],
            transitions: [],
          },
          {
            id: "technical",
            instructions: "Resolve API and SDK incidents.",
            tools: [],
            transitions: [],
          },
          {
            id: "account",
            instructions: "Manage seats and permissions.",
            tools: [],
            transitions: [],
          },
        ]}
        gaps={["flow_not_described"]}
      />,
    );

    expect(screen.queryByText("Starts here")).toBeNull();
    expect(screen.queryByText("Coordinator")).toBeNull();
    expect(nodeButton("Billing")).toHaveAccessibleName("Billing. No hand-offs");
    expect(detailValue("Name")).toHaveTextContent("Billing");
    expect(detailValue("Role")).toHaveTextContent("Agent");
    expect(detailValue("Prompt")).toHaveTextContent(
      "You are a senior Billing & Revenue Operations specialist.",
    );
    expect(detailValue("Prompt")).toHaveTextContent("[Skill: refund-policy]");
    expect(detailValue("Prompt")).not.toHaveTextContent("_load_skill");
    expect(screen.getByTestId("agent-flow-note")).toHaveTextContent(
      "Entry point and hand-offs between these agents weren't found in the code.",
    );
  });

  it("selects and badges an explicit supervisor node even when it is not first in behaviour", () => {
    render(
      <AgentFlowSection
        behaviour={[
          {
            id: "billing",
            instructions: "Handle billing.",
            tools: [],
            transitions: [],
          },
          {
            id: "supervisor",
            instructions: null,
            tools: [],
            transitions: ["billing", "technical"],
          },
          {
            id: "technical",
            instructions: "Handle technical support.",
            tools: [],
            transitions: [],
          },
        ]}
        gaps={[]}
      />,
    );

    expect(nodeButton("Supervisor")).toHaveAttribute("aria-pressed", "true");
    expect(
      within(nodeButton("Supervisor")).getByText("Starts here"),
    ).toBeInTheDocument();
    expect(within(nodeButton("Billing")).queryByText("Starts here")).toBeNull();
    expect(detailValue("Name")).toHaveTextContent("Supervisor");
    expect(detailValue("Role")).toHaveTextContent(
      "Coordinator · starts the conversation",
    );
    expect(screen.queryByTestId("agent-flow-note")).toBeNull();
  });
});
