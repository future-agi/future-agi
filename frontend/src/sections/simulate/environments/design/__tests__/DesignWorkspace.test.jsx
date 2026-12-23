import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import DesignWorkspace from "../DesignWorkspace";
import SourceReviewDesign from "../SourceReviewDesign";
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
    expect(screen.getAllByText("Reading Returns.pdf…")).toHaveLength(4);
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

describe("Agent type", () => {
  const typeOptions = [
    { id: "voice", label: "Voice call", description: "People call the agent" },
    { id: "chat", label: "Chat", description: "People message the agent" },
  ];

  it("answers the builder's type question, asked before its first proposal", () => {
    const send = vi.fn();
    // As the real builder (ALK #455) asks it, in the chat.
    const conversation = {
      blocking_input: {
        message_id: "ask-1",
        prompt: "How do people reach this agent?",
        options: [
          "Chat: Customers reach the agent via a text/chat interface.",
          "Voice call: Customers reach the agent over a phone call.",
        ],
      },
      messages: [],
    };
    render(
      <DesignWorkspace
        canEdit
        chat={{ send }}
        drafting
        typeAsk={typeQuestion(conversation)}
      />,
    );
    expect(screen.getByRole("combobox")).toHaveTextContent("Pick one");
    fireEvent.mouseDown(screen.getByRole("combobox"));
    fireEvent.click(screen.getByRole("option", { name: "Voice call" }));
    expect(send).toHaveBeenCalledWith("Voice call");
    // Answered in the chat, it's no longer open.
    expect(
      typeQuestion({
        ...conversation,
        messages: [{ role: "user", reply_to: "ask-1", content: "Chat" }],
      }),
    ).toBeNull();
  });

  it("asks for the type on the design card when the builder can't tell", () => {
    const send = vi.fn();
    render(
      <DesignWorkspace
        canEdit
        chat={{ send }}
        question={{
          ...question,
          options: typeOptions,
          design_proposal: { ...question.design_proposal, modality: null },
        }}
      />,
    );
    expect(screen.getByRole("combobox")).toHaveTextContent("Pick one");
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeDisabled();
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
  });

  it("shows the proposed type with its reason, and no scenarios before the build", () => {
    const send = vi.fn();
    render(
      <DesignWorkspace
        canEdit
        chat={{ send }}
        question={{
          ...question,
          options: ["Build this: Approve", "Change something: Say what"],
          design_proposal: {
            ...question.design_proposal,
            modality: "voice",
            modality_reason: "Customers call in.",
          },
        }}
      />,
    );
    expect(screen.getByText("Customers call in.")).toBeInTheDocument();
    expect(screen.getByRole("combobox")).toHaveTextContent("Voice call");
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeEnabled();
    expect(screen.queryByText("Approve an eligible return")).toBeNull();
    fireEvent.mouseDown(screen.getByRole("combobox"));
    fireEvent.click(screen.getByRole("option", { name: "Chat" }));
    expect(send).toHaveBeenCalledWith("Revise the design. Agent type: Chat");
    expect(screen.getByRole("combobox")).toHaveAttribute("aria-busy", "true");
    expect(screen.getByRole("status")).toHaveTextContent(/redrawing/);
  });

  it("renders shared human-readable synthetic modality labels in DesignWorkspace and SourceReviewDesign", () => {
    const { unmount } = render(
      <DesignWorkspace
        canEdit
        chat={{ send: vi.fn() }}
        modality="ocr_document"
        question={question}
      />,
    );
    expect(screen.getByText("OCR & Documents")).toBeInTheDocument();
    expect(screen.queryByText("ocr_document")).toBeNull();
    expect(screen.queryByText("Not decided yet")).toBeNull();
    unmount();

    render(
      <SourceReviewDesign
        requirements="Transcribe noisy clinic calls."
        modality="speech_asr"
        review={<div>Review stub</div>}
      />,
    );
    expect(screen.getByText("Speech & ASR")).toBeInTheDocument();
    expect(screen.queryByText("speech_asr")).toBeNull();
    expect(screen.queryByText("Not decided yet")).toBeNull();
  });
});
