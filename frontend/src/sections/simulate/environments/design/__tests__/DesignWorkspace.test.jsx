import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import DesignWorkspace from "../DesignWorkspace";
import {
  designApproved,
  designQuestion,
  typeQuestion,
} from "../designQuestion";

vi.mock("../../components/ChatSplitPane", () => ({
  default: ({ children }) => children,
}));

vi.mock("src/api/simulate-environments/designEdits", () => ({
  useDesignEdits: () => ({ data: undefined }),
  useAddDesignEditLine: () => ({ mutate: vi.fn(), isPending: false }),
  useUndoDesignEditLine: () => ({ mutate: vi.fn(), isPending: false }),
  useApproveDesignWithEdits: () => ({
    mutateAsync: vi.fn(),
    isPending: false,
    isSuccess: false,
  }),
  getDesignEditImpact: vi.fn(),
  isDesignEditsClosed: () => false,
}));

const sourceReview = vi.hoisted(() => vi.fn(() => ({ data: null })));
vi.mock("src/api/simulate-environments/sourceImports", () => ({
  useEnvironmentSourceReview: sourceReview,
}));

const agentVersion = vi.hoisted(() => vi.fn(() => ({ data: null })));
vi.mock("src/api/agents/agentDetail", () => ({
  useAgentVersion: agentVersion,
}));

const question = {
  message_id: "approval-1",
  options: [
    {
      id: "approve",
      label: "Build this",
      description: "Approve the design and start building",
    },
    { id: "change", label: "Change something", description: "Say what" },
  ],
  design_proposal: {
    one_liner: "Returns desk",
    summary: "A customer requests a refund.",
    records: ["Orders"],
    tools: ["Refund lookup"],
    rules: ["Refunds within 30 days"],
    people: ["Supervisor"],
    use_cases: ["Approve an eligible return"],
  },
};

describe("Design approval", () => {
  it("uses the proposed items and requests a new approval after an omission", () => {
    const send = vi.fn();
    const { rerender } = render(
      <DesignWorkspace
        canEdit
        chat={{ send }}
        question={{
          ...question,
          design_proposal: {
            ...question.design_proposal,
            dependencies: ["External identity check"],
          },
        }}
      />,
    );
    expect(screen.getByText("Review the design")).toBeInTheDocument();
    // Without the builder's agent type, the brief keeps its Channel row.
    expect(screen.getByText("Channel")).toBeInTheDocument();
    expect(screen.queryByRole("combobox")).not.toBeInTheDocument();
    expect(screen.getByText("Orders")).toBeInTheDocument();
    expect(screen.getByText("Supervisor")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Leave out" }));
    expect(send).toHaveBeenCalledWith(
      expect.stringContaining(
        "Leave out this dependency: External identity check",
      ),
    );
    rerender(<DesignWorkspace canEdit chat={{ send }} question={question} />);
    fireEvent.click(screen.getByRole("button", { name: "Approve and build" }));
    expect(send).toHaveBeenLastCalledWith("Build this");
  });

  it("reads every part while the builder drafts, then fills in the proposal", () => {
    const accepted = {
      data: {
        state: "accepted",
        preview: {
          sources: [
            {
              filename: "Returns.pdf",
              pin: { source_id: "src_p", role: "policy" },
              visibility: "agent_visible",
            },
          ],
        },
      },
    };
    sourceReview.mockReturnValue(accepted);
    const props = {
      canEdit: true,
      chat: { send: vi.fn() },
      sourceReviewId: "review-1",
      requirements: "Handle refunds.",
    };
    const { rerender } = render(<DesignWorkspace {...props} drafting />);
    expect(
      screen.getByText(
        "The builder is drafting the design from Returns.pdf. Nothing is built until you approve it.",
      ),
    ).toBeVisible();
    expect(screen.getByText("Handle refunds.")).toBeVisible();
    expect(screen.getAllByText("Reading Returns.pdf…")).toHaveLength(5);
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeDisabled();
    sourceReview.mockReturnValue({ data: null });
    rerender(<DesignWorkspace {...props} drafting />);
    expect(
      screen.getByText(
        "The builder is drafting the design. Nothing is built until you approve it.",
      ),
    ).toBeVisible();
    sourceReview.mockReturnValue(accepted);
    rerender(<DesignWorkspace {...props} question={question} />);
    expect(screen.getByText("Orders")).toBeInTheDocument();
    expect(screen.queryByText("Reading Returns.pdf…")).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeEnabled();
    sourceReview.mockReset();
    sourceReview.mockReturnValue({ data: null });
  });

  it("shows real file names and only attributes clauses backed by a visible source", () => {
    sourceReview.mockReturnValueOnce({
      data: {
        state: "accepted",
        preview: {
          sources: [
            {
              filename: "Returns.pdf",
              pin: { source_id: "src_p", role: "policy" },
              visibility: "agent_visible",
            },
            {
              filename: "Grader.pdf",
              pin: { source_id: "src_g", role: "evaluation_reference" },
              visibility: "evaluator_only",
            },
          ],
        },
      },
    });
    render(
      <DesignWorkspace
        chat={{ send: vi.fn() }}
        sourceReviewId="review-1"
        question={{
          ...question,
          design_proposal: {
            ...question.design_proposal,
            rule_sources: [
              { rule_index: 0, source_id: "src_p", page: 2 },
              { rule_index: 0, source_id: "src_g", page: 1 },
            ],
          },
        }}
      />,
    );
    expect(screen.getByText("From Returns.pdf · page 2")).toBeVisible();
    expect(
      screen.queryByText("From Grader.pdf · page 1"),
    ).not.toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", {
        name: "What the builder took from Returns.pdf",
      }),
    );
    expect(screen.getByText("Reviewed source")).toBeVisible();
  });

  it("keeps legacy approval questions and suppresses already-answered or regular questions", () => {
    const legacy = {
      message_id: "one",
      prompt: "Approve the returns desk?",
      options: ["Build this: Approve", "Change something: Request a change"],
    };
    expect(designQuestion({ blocking_input: legacy })).toBe(legacy);
    expect(
      designQuestion({
        blocking_input: legacy,
        messages: [{ reply_to: "one" }],
      }),
    ).toBeNull();
    expect(
      designQuestion({ blocking_input: { options: ["Chat", "Voice"] } }),
    ).toBeNull();
  });

  it("counts a design approved only by a reply that picks the approve option", () => {
    const asked = (payload, content) => ({
      messages: [
        { message_id: "q", role: "assistant", kind: "question", payload },
        { role: "user", reply_to: "q", content },
      ],
    });
    const options = [
      "Build this: Approve the design and start building",
      "Change something: Say what to change first",
    ];
    const proposal = { design_proposal: question.design_proposal, options };
    expect(designApproved(asked(proposal, "Build this"))).toBe(true);
    expect(designApproved(asked(proposal, options[0]))).toBe(true);
    expect(designApproved(asked(proposal, "Change something"))).toBe(false);
    const cards = {
      design_proposal: question.design_proposal,
      options: [{ id: "approve", label: "Build this", description: "Go" }],
    };
    expect(designApproved(asked(cards, "approve"))).toBe(true);
    expect(designApproved(asked(cards, "Build this: Go"))).toBe(true);
    // The builder refuses approval while dependencies are open.
    const blocked = {
      options,
      design_proposal: { dependencies: ["External identity check"] },
    };
    expect(designApproved(asked(blocked, "Build this"))).toBe(false);
  });
});

const ReviewStub = () => null;

describe("Source review", () => {
  beforeEach(() => agentVersion.mockReturnValue({ data: null }));

  it("names the agent an agent build pins and drops the design parts", () => {
    agentVersion.mockReturnValue({
      data: {
        label: "v3",
        config: { agent_name: "Refunds", agent_type: "voice" },
      },
    });
    render(
      <DesignWorkspace
        canEdit
        chat={{ send: vi.fn() }}
        designBuild={false}
        agent={{ definitionId: "def-1", versionId: "ver-3" }}
        review={<ReviewStub />}
      />,
    );
    expect(agentVersion).toHaveBeenCalledWith("def-1", "ver-3");
    expect(screen.getByText("Refunds · v3")).toBeInTheDocument();
    expect(screen.getByText("Voice")).toBeInTheDocument();
    expect(screen.queryByText("Description")).not.toBeInTheDocument();
    expect(screen.queryByText("Design")).not.toBeInTheDocument();
  });
});

describe("Agent type and scenario kinds", () => {
  const options = [
    { id: "chat", label: "Chat" },
    { id: "voice", label: "Voice call" },
    {
      id: "browser",
      label: "Browser agent",
      available: false,
      unavailable_reason: "Not available yet",
    },
  ];

  it("answers the builder's type question from the design card", () => {
    const send = vi.fn();
    const conversation = {
      blocking_input: {
        message_id: "type-1",
        topic: "agent_type",
        prompt: "How do people reach this agent?",
        options,
      },
      messages: [],
    };
    render(
      <DesignWorkspace
        canEdit
        chat={{ send }}
        drafting
        typeQuestion={typeQuestion(conversation)}
      />,
    );
    fireEvent.mouseDown(screen.getByRole("combobox"));
    expect(
      screen.getByRole("option", { name: /Browser agent/ }),
    ).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(screen.getByRole("option", { name: "Voice call" }));
    expect(send).toHaveBeenCalledWith("Voice call");
    // The pick stays until the builder replies, so it can't be sent twice.
    expect(screen.getByRole("combobox")).toHaveTextContent("Voice call");
    expect(screen.getByRole("combobox")).toHaveAttribute(
      "aria-disabled",
      "true",
    );
    expect(
      typeQuestion({
        ...conversation,
        messages: [{ role: "user", reply_to: "type-1", content: "Voice call" }],
      }).answer,
    ).toBe("Voice call");
  });

  it("shows the proposed type with its reason and tags scenarios by kind", () => {
    const send = vi.fn();
    render(
      <DesignWorkspace
        canEdit
        chat={{ send }}
        question={{
          ...question,
          design_proposal: {
            ...question.design_proposal,
            agent_type: {
              value: "Voice call",
              reason: "Customers call in.",
              options: ["Chat", "Voice call"],
            },
            use_cases: [
              { text: "Refund over $200", kind: "edge_case" },
              "Approve an eligible return",
            ],
          },
        }}
      />,
    );
    expect(screen.getByText("Customers call in.")).toBeInTheDocument();
    expect(screen.getByRole("combobox")).toHaveTextContent("Voice call");
    expect(screen.getByText("Edge case")).toBeInTheDocument();
    expect(screen.getByText("Approve an eligible return")).toBeInTheDocument();
    fireEvent.mouseDown(screen.getByRole("combobox"));
    fireEvent.click(screen.getByRole("option", { name: "Chat" }));
    expect(send).toHaveBeenCalledWith("Revise the design. Agent type: Chat");
  });
});
