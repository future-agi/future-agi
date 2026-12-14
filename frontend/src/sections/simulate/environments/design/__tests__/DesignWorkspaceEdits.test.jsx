import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import DesignWorkspace from "../DesignWorkspace";
import {
  SCRATCH_COPY,
  answersApprove,
  foldEdits,
  removedLines,
  ruleParts,
} from "../useScratchDesignEdits";

const api = vi.hoisted(() => ({
  data: null,
  add: vi.fn(),
  undo: vi.fn(),
  approve: vi.fn(),
  impact: vi.fn(),
  refetch: vi.fn(),
  snack: vi.fn(),
  console: {},
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: api.snack,
}));

vi.mock("src/api/simulate-environments/designEdits", () => ({
  useDesignEdits: () => ({
    data: api.data,
    refetch: api.refetch,
  }),
  useAddDesignEditLine: () => ({ mutate: api.add, isPending: false }),
  useUndoDesignEditLine: () => ({ mutate: api.undo, isPending: false }),
  useApproveDesignWithEdits: () => ({
    mutateAsync: api.approve,
    isPending: false,
    isSuccess: false,
  }),
  getDesignEditImpact: api.impact,
  isDesignEditsClosed: () => false,
}));

vi.mock("src/api/simulate-environments/sourceImports", () => ({
  useEnvironmentSourceReview: () => ({ data: null }),
}));

vi.mock("../../components/ChatSplitPane", () => ({
  default: ({ chat, children }) => (
    <>
      {chat({ collapse: () => {}, open: true, collapseRef: null })}
      {children}
    </>
  ),
}));

vi.mock("../../buildEnvironment/console/BuilderConsole", () => ({
  default: (props) => {
    api.console = props;
    return null;
  },
}));

const proposal = {
  one_liner: "Hotel desk",
  summary: "Guests book rooms.",
  records: ["hotels (hotel_id TEXT PK)", "bookings (booking_id TEXT PK)"],
  tools: ["search_hotels(city: string): lists hotels", "book_room(id)"],
  rules: [
    "Only book listed hotels",
    "Refunds over 200 need a manager (system_invariant)",
  ],
  people: ["Guest", "Manager"],
  use_cases: ["Book a room", "Cancel a booking"],
};

const question = {
  message_id: "question-1",
  options: [
    {
      id: "approve",
      label: "Build this",
      description: "Approve the design and start building",
    },
    { id: "change", label: "Change something", description: "Say what" },
  ],
  design_proposal: proposal,
  design_edits: {
    accepted: true,
    proposal_digest: "sha256:abc",
    sections: ["records", "tools", "rules", "people", "use_cases"],
    max_rule_chars: 2000,
  },
};

const edits = (list = []) => ({
  status: "awaiting_approval",
  accepted: true,
  question_id: "question-1",
  proposal_digest: "sha256:abc",
  max_rule_chars: 2000,
  edits: list,
  revision: "r".repeat(64),
});

const renderPage = (props = {}) =>
  render(
    <DesignWorkspace
      envId="env-1"
      canEdit
      chat={{ send: vi.fn(), turns: [] }}
      question={question}
      {...props}
    />,
  );

beforeEach(() => {
  api.data = edits();
  api.add.mockReset();
  api.undo.mockReset();
  api.approve.mockReset();
  api.approve.mockResolvedValue(edits());
  api.impact.mockReset();
  api.refetch.mockReset();
  api.snack.mockReset();
  api.console = {};
});

describe("Inline edits on a scratch design", () => {
  it("removes a tool after confirming what else names it", async () => {
    api.impact.mockResolvedValue({
      section: "tools",
      index: 0,
      tools: [],
      rules: [{ index: 0, text: "Only book listed hotels" }],
    });
    renderPage();

    fireEvent.click(
      screen.getByRole("button", { name: "Remove search_hotels" }),
    );

    await screen.findByText("Remove search_hotels?");
    expect(api.impact).toHaveBeenCalledWith("env-1", "tools", 0);
    fireEvent.click(screen.getByRole("button", { name: "Remove anyway" }));
    expect(api.add).toHaveBeenCalledWith(
      { op: "remove", section: "tools", index: 0 },
      expect.any(Object),
    );
  });

  it("removes a record nothing names without asking", async () => {
    api.impact.mockResolvedValue({ tools: [], rules: [] });
    renderPage();

    fireEvent.click(screen.getByRole("button", { name: "Remove bookings" }));

    await waitFor(() =>
      expect(api.add).toHaveBeenCalledWith(
        { op: "remove", section: "records", index: 1 },
        expect.any(Object),
      ),
    );
  });

  it("removes a person straight away", () => {
    renderPage();

    fireEvent.click(screen.getByRole("button", { name: "Remove Manager" }));

    expect(api.impact).not.toHaveBeenCalled();
    expect(api.add).toHaveBeenCalledWith(
      { op: "remove", section: "people", index: 1 },
      expect.any(Object),
    );
  });

  it("rewords a rule inline, keeping the builder's kind tag", () => {
    renderPage();

    fireEvent.click(screen.getByRole("button", { name: "Edit rule 2" }));
    expect(screen.getByRole("textbox", { name: "Rule" })).toHaveValue(
      "Refunds over 200 need a manager",
    );
    fireEvent.change(screen.getByRole("textbox", { name: "Rule" }), {
      target: { value: "Refunds over 500 need a manager" },
    });
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeDisabled();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));

    expect(api.add).toHaveBeenCalledWith(
      {
        op: "edit",
        section: "rules",
        index: 1,
        text: "Refunds over 500 need a manager (system_invariant)",
      },
      expect.any(Object),
    );
  });

  it("keeps a removed item in its place with its own undo, and shows a reworded rule", () => {
    api.data = edits([
      {
        edit_id: "e1",
        op: "remove",
        section: "tools",
        index: 1,
        by: "",
        at: "",
      },
      {
        edit_id: "e2",
        op: "edit",
        section: "rules",
        index: 0,
        text: "Book from the list only",
        by: "",
        at: "",
      },
    ]);
    renderPage();

    expect(screen.queryByRole("button", { name: "Remove book_room" })).toBe(
      null,
    );
    expect(screen.getByText("Removed")).toBeInTheDocument();
    expect(screen.getByText("Book from the list only")).toBeInTheDocument();
    expect(screen.getByText("From your change")).toBeInTheDocument();
    fireEvent.click(
      screen.getByRole("button", { name: "Undo removing book_room" }),
    );
    expect(api.undo).toHaveBeenCalledWith("e1", expect.any(Object));
  });

  it("approves with the revision it showed", async () => {
    const send = vi.fn();
    renderPage({ chat: { send, turns: [] } });

    fireEvent.click(screen.getByRole("button", { name: "Approve and build" }));

    await waitFor(() =>
      expect(api.approve).toHaveBeenCalledWith("r".repeat(64)),
    );
    expect(send).not.toHaveBeenCalled();
  });

  it("never approves a revision it hasn't shown, and refreshes instead", async () => {
    api.data = null;
    renderPage();

    fireEvent.click(screen.getByRole("button", { name: "Approve and build" }));

    expect(api.approve).not.toHaveBeenCalled();
    expect(api.refetch).toHaveBeenCalledTimes(1);
    expect(api.snack).toHaveBeenCalledWith(SCRATCH_COPY.designChanged, {
      variant: "info",
    });
  });

  it("can't approve a card that offers no approve option", () => {
    const send = vi.fn();
    renderPage({
      chat: { send, turns: [] },
      question: {
        ...question,
        options: [
          { id: "chat", label: "Chat" },
          { id: "voice", label: "Voice call" },
        ],
      },
    });

    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeDisabled();
    expect(send).not.toHaveBeenCalled();
  });

  it("routes the chat's Build this through the same approval", async () => {
    const change = vi.fn();
    renderPage({
      chat: {
        send: vi.fn(),
        turns: [
          {
            id: "t1",
            role: "builder",
            steps: [
              {
                id: "question-1",
                kind: "ask",
                replyTo: "question-1",
                resolved: false,
                onSubmit: change,
              },
            ],
          },
        ],
      },
    });
    const step = api.console.turns[0].steps[0];

    step.onSubmit(["Build this"]);
    step.onSubmit(["Change something"]);

    await waitFor(() => expect(api.approve).toHaveBeenCalledTimes(1));
    expect(change).toHaveBeenCalledWith(["Change something"]);
  });

  it.each([
    ["with changes", true],
    ["without changes", false],
  ])(
    "says the changes weren't applied when the builder proposes again after an approval %s",
    async (_label, withChanges) => {
      const removal = {
        edit_id: "e1",
        op: "remove",
        section: "people",
        index: 1,
        by: "",
        at: "",
      };
      api.data = edits(withChanges ? [removal] : []);
      const send = vi.fn();
      const page = (shown) => (
        <DesignWorkspace
          envId="env-1"
          canEdit
          chat={{ send, turns: [] }}
          question={shown}
        />
      );
      const { rerender } = render(page(question));

      fireEvent.click(
        screen.getByRole("button", { name: "Approve and build" }),
      );
      await waitFor(() => expect(api.approve).toHaveBeenCalledTimes(1));
      expect(screen.queryByText(SCRATCH_COPY.editsNotApplied)).toBeNull();

      api.data = { ...edits(), question_id: "question-2" };
      rerender(page({ ...question, message_id: "question-2" }));

      if (withChanges)
        expect(
          await screen.findByText(SCRATCH_COPY.editsNotApplied),
        ).toBeInTheDocument();
      else expect(screen.queryByText(SCRATCH_COPY.editsNotApplied)).toBeNull();
    },
  );

  it("gives a viewer no actions", () => {
    renderPage({ canEdit: false });

    expect(screen.queryByRole("button", { name: /^Remove/ })).toBe(null);
    expect(screen.queryByRole("button", { name: /^Edit/ })).toBe(null);
    expect(
      screen.getByRole("button", { name: "Approve and build" }),
    ).toBeDisabled();
  });

  it.each([
    ["the builder is working", { chat: { send: vi.fn(), running: true } }],
    [
      "the edits belong to another question",
      { question: { ...question, message_id: "question-2" } },
    ],
    [
      "an older builder offers no edits",
      { question: { ...question, design_edits: undefined } },
    ],
  ])("locks every row while %s", (_label, props) => {
    renderPage(props);

    expect(screen.queryByRole("button", { name: /^Remove/ })).toBe(null);
    expect(screen.queryByRole("button", { name: /^Edit/ })).toBe(null);
  });

  it("approves the old way when the builder offers no edits", () => {
    const send = vi.fn();
    renderPage({
      chat: { send, turns: [] },
      question: { ...question, design_edits: undefined },
    });

    fireEvent.click(screen.getByRole("button", { name: "Approve and build" }));

    expect(send).toHaveBeenCalledWith("Build this");
    expect(api.approve).not.toHaveBeenCalled();
  });
});

describe("Inline edit helpers", () => {
  it("reads the approve answers from the question's own options", () => {
    expect(answersApprove(question, "Build this")).toBe(true);
    expect(answersApprove(question, "approve")).toBe(true);
    expect(
      answersApprove(
        question,
        "Build this: Approve the design and start building",
      ),
    ).toBe(true);
    expect(answersApprove(question, "Change something")).toBe(false);
    expect(
      answersApprove(
        { options: ["Build this: Go", "Change something: Say what"] },
        "Build this",
      ),
    ).toBe(true);
    expect(
      answersApprove(
        { options: [{ id: "chat", label: "Chat" }] },
        "Build this",
      ),
    ).toBe(false);
  });

  it("folds removals and rewordings by position", () => {
    const { removed, reworded } = foldEdits([
      { op: "remove", section: "tools", index: 1 },
      { op: "edit", section: "rules", index: 0, text: "New" },
    ]);

    expect(removed.has("tools:1")).toBe(true);
    expect(reworded.get(0)).toBe("New");
    expect(
      removedLines(
        [{ edit_id: "e1", op: "remove", section: "people", index: 0 }],
        proposal,
      ),
    ).toEqual([{ editId: "e1", section: "people", index: 0, label: "Guest" }]);
  });

  it("turns the builder's rule kind tag into a plain label and drops it from the text", () => {
    expect(ruleParts("Speak briefly. (agent_policy)")).toEqual({
      text: "Speak briefly.",
      kind: "Agent rule",
      tag: " (agent_policy)",
    });
    expect(ruleParts("Keep (this) text")).toEqual({
      text: "Keep (this) text",
      kind: null,
      tag: "",
    });
  });
});
