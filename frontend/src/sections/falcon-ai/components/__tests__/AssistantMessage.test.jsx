// Chat > a reply with no answer (AUD-CHAT-03). A failed reply showed its
// error with no way to ask again, and after a reload (which keeps the empty
// reply but not its error) it showed nothing at all under the question.
import { beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, screen } from "src/utils/test-utils";
import useFalconStore from "../../store/useFalconStore";
import AssistantMessage from "../AssistantMessage";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../TextBlock", () => ({
  default: ({ content }) => (content ? <p>{content}</p> : null),
}));
vi.mock("../ToolCallCard", () => ({ default: () => null }));
vi.mock("../CompletionCard", () => ({
  default: () => <div>Completion card</div>,
}));

// The steps each trail was given.
const trail = [];
vi.mock("../ThinkingTrail", () => ({
  default: ({ toolCalls }) => {
    trail.push(toolCalls);
    return null;
  },
}));

const question = { id: "q1", role: "user", content: "Why did run 42 fail?" };
const NO_ANSWER = "Falcon didn't answer this message.";

function show(reply, { streaming = false } = {}) {
  useFalconStore.setState({
    messages: [question, reply],
    isStreaming: streaming,
    streamingMessageId: streaming ? reply.id : null,
  });
  render(<AssistantMessage message={reply} />);
}

beforeEach(() => {
  useFalconStore.getState().resetAll();
});

describe("AssistantMessage without an answer", () => {
  it("a reply saved empty says so, and Ask again puts the question back in the box", () => {
    show({
      id: "r1",
      role: "assistant",
      content: "",
      tool_calls: [],
      blocks: [],
    });

    expect(screen.getByText(NO_ANSWER)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Ask again" }));
    expect(useFalconStore.getState().pendingPrompt).toBe(
      "Why did run 42 fail?",
    );
  });

  it("a failed reply keeps its reason, and Ask again puts the question back in the box", () => {
    show({
      id: "r1",
      role: "assistant",
      content: "",
      blocks: [],
      error: "Falcon couldn't answer this time.",
    });

    expect(
      screen.getByText("Falcon couldn't answer this time."),
    ).toBeInTheDocument();
    expect(screen.queryByText(NO_ANSWER)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Ask again" }));
    expect(useFalconStore.getState().pendingPrompt).toBe(
      "Why did run 42 fail?",
    );
  });

  it("a failed reply loaded again keeps its reason next to the steps it ran", () => {
    useFalconStore.setState({ currentConversationId: "c1" });
    const loaded = {
      id: "r1",
      role: "assistant",
      content: "",
      tool_calls: [
        { call_id: "tc_1", tool_name: "create_column", status: "completed" },
      ],
      error: "The AI model is busy right now. Wait a minute, then ask again.",
    };
    useFalconStore.getState().setMessages([question, loaded]);
    const [, reply] = useFalconStore.getState().messages;
    render(<AssistantMessage message={reply} />);

    expect(screen.getByText(loaded.error)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Ask again" }));
    expect(useFalconStore.getState().pendingPrompt).toBe(
      "Why did run 42 fail?",
    );
  });

  it("a stopped reply keeps its text and says that it isn't finished", () => {
    show({
      id: "r1",
      role: "assistant",
      content: "Rivers shape the land.",
      stopped: true,
    });

    expect(screen.getByText("Rivers shape the land.")).toBeInTheDocument();
    expect(
      screen.getByText("Stopped. This answer isn't finished."),
    ).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Ask again" })).toBeNull();
  });

  it("says that the model is slow only while it is waited for", () => {
    const waiting = "The AI model is slow right now.";
    const reply = { id: "r1", role: "assistant", content: "Two", waiting };
    show(reply, { streaming: true });
    expect(screen.getByRole("status")).toHaveTextContent(waiting);
    cleanup();
    show(reply);
    expect(screen.queryByText(waiting)).toBeNull();
  });

  it("finds what became of a held step behind a reply that was stopped at once", () => {
    const held = {
      call_id: "tc_1",
      tool_name: "delete_dataset",
      params: { id: "1" },
      status: "error",
      requires_confirmation: true,
    };
    const asked = {
      id: "r1",
      role: "assistant",
      content: "",
      tool_calls: [held],
      blocks: [],
    };
    const made = { ...held, status: "completed", requires_confirmation: false };
    useFalconStore.setState({
      messages: [
        question,
        asked,
        { id: "q2", role: "user", content: "yes" },
        { id: "r2", role: "assistant", content: "", stopped: true },
        { id: "q3", role: "user", content: "yes" },
        { id: "r3", role: "assistant", content: "Done.", tool_calls: [made] },
      ],
    });
    render(<AssistantMessage message={asked} />);
    expect(trail.at(-1)[0].status).toBe("completed");
  });

  it("a finished reply says nothing of a stop", () => {
    show({ id: "r1", role: "assistant", content: "Two.", stopped: false });

    expect(screen.queryByText(/^Stopped/)).toBeNull();
  });

  it("a reply still being written shows no failure", () => {
    show(
      { id: "r1", role: "assistant", content: "", blocks: [] },
      {
        streaming: true,
      },
    );

    expect(screen.queryByText(NO_ANSWER)).toBeNull();
    expect(screen.queryByRole("button", { name: "Ask again" })).toBeNull();
  });

  it("an answered reply shows no failure", () => {
    show({
      id: "r1",
      role: "assistant",
      content: "Run 42 timed out.",
      blocks: [{ type: "text", id: "t1", content: "Run 42 timed out." }],
    });

    expect(screen.getByText("Run 42 timed out.")).toBeInTheDocument();
    expect(screen.queryByText(NO_ANSWER)).toBeNull();
    expect(screen.queryByRole("button", { name: "Ask again" })).toBeNull();
  });

  it("a reply holding only a completion card shows no failure", () => {
    show({
      id: "r1",
      role: "assistant",
      content: "",
      blocks: [],
      completion_card: { title: "Dataset created" },
    });

    expect(screen.getByText("Completion card")).toBeInTheDocument();
    expect(screen.queryByText(NO_ANSWER)).toBeNull();
    expect(screen.queryByRole("button", { name: "Ask again" })).toBeNull();
  });
});
