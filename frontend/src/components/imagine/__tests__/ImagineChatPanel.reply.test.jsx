// The Imagine chat keeps its own store, apart from the Falcon sidebar's: its
// replies and its message box must both follow that store.
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import useFalconStore, {
  createFalconStore,
} from "src/sections/falcon-ai/store/useFalconStore";
import useImagineStore from "../useImagineStore";

const mocks = vi.hoisted(() => ({
  sendChat: vi.fn(),
  sendAnswer: vi.fn(),
  sendStop: vi.fn(),
}));

vi.mock("src/sections/falcon-ai/hooks/useFalconSocket", () => {
  const useFalconSocket = () => ({
    sendChat: mocks.sendChat,
    sendAnswer: mocks.sendAnswer,
    sendStop: mocks.sendStop,
  });
  return { useFalconSocket, default: useFalconSocket };
});
vi.mock("src/routes/hooks", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/falcon-ai/components/TextBlock", () => ({
  default: ({ content }) => (content ? <p>{content}</p> : null),
}));
vi.mock("src/sections/falcon-ai/components/ToolCallCard", () => ({
  default: () => null,
}));
vi.mock("src/sections/falcon-ai/components/CompletionCard", () => ({
  default: () => null,
}));

import ImagineChatPanel from "../ImagineChatPanel";

// jsdom has no scrollTo; the message list calls it on every new message.
Element.prototype.scrollTo = vi.fn();

const VIEW = "view-1";
const OWNER = "owner-1";
const CONVERSATION_KEY = `project-1::${VIEW}::${OWNER}`;
const QUESTION = "Why is this trace slow?";
const NO_ANSWER = "Falcon didn't answer this message.";
const NOT_CONNECTED = "Falcon isn't connected. Try again in a moment.";

const box = () => screen.getByPlaceholderText("Ask a follow-up...");
const askAgain = () => screen.queryByRole("button", { name: "Ask again" });

// Opens the panel on a conversation it already has and asks the question.
function ask() {
  const store = createFalconStore();
  useImagineStore.getState().setConversationId("conv-1", CONVERSATION_KEY);
  render(
    <ImagineChatPanel
      viewKey={VIEW}
      requestOwner={OWNER}
      conversationKey={CONVERSATION_KEY}
      traceId="trace-1"
      projectId="project-1"
      store={store}
    />,
  );
  fireEvent.change(box(), { target: { value: QUESTION } });
  fireEvent.keyDown(box(), { key: "Enter" });
  return store;
}

beforeEach(() => {
  mocks.sendChat.mockReset();
  mocks.sendAnswer.mockReset();
  useFalconStore.getState().resetAll();
  useImagineStore.getState().reset();
});

describe("ImagineChatPanel replies", () => {
  it("shows no failure while the reply is being written", () => {
    mocks.sendChat.mockReturnValue(true);
    const store = ask();

    expect(mocks.sendChat).toHaveBeenCalledTimes(1);
    expect(screen.getByText(QUESTION)).toBeInTheDocument();
    expect(screen.getByTitle("Stop")).toBeInTheDocument();
    expect(screen.queryByText(NO_ANSWER)).toBeNull();
    expect(askAgain()).toBeNull();

    // The run ends with nothing written: only now is it unanswered.
    act(() => store.getState().setStreaming(false));
    expect(screen.getByText(NO_ANSWER)).toBeInTheDocument();
    expect(askAgain()).toBeInTheDocument();
  });

  it("Ask again puts the question back in this chat's box, not the sidebar's", () => {
    // The socket is closed, so the message does not go out.
    mocks.sendChat.mockReturnValue(false);
    ask();

    expect(screen.getByText(NOT_CONNECTED)).toBeInTheDocument();
    expect(box()).toHaveValue("");

    fireEvent.click(askAgain());

    expect(box()).toHaveValue(QUESTION);
    expect(useFalconStore.getState().pendingPrompt).toBeNull();
  });
});

describe("ImagineChatPanel question with Confirm and Cancel", () => {
  // Falcon's reply to the first message ends with a question.
  function asked() {
    mocks.sendChat.mockReturnValue(true);
    const store = ask();
    act(() => {
      const { streamingMessageId, askQuestion, setStreaming } =
        store.getState();
      askQuestion({
        question_id: "q1",
        message_id: streamingMessageId,
        calls: [{ tool_name: "send_email", text: "Send the email" }],
      });
      setStreaming(false);
    });
    return store;
  }
  const confirm = () => screen.queryByRole("button", { name: "Confirm" });

  it("a click answers in this chat, once, and leaves waiting files alone", () => {
    mocks.sendAnswer.mockReturnValue(true);
    const store = asked();
    act(() => store.getState().addAttachedFile({ id: "f1", name: "a.csv" }));
    act(() => {
      const button = confirm();
      button.click();
      button.click();
    });

    expect(mocks.sendAnswer).toHaveBeenCalledTimes(1);
    expect(mocks.sendAnswer).toHaveBeenCalledWith(
      { question_id: "q1", answer: "confirm" },
      "conv-1",
      expect.objectContaining({ page: "imagine", entity_id: "trace-1" }),
    );
    expect(mocks.sendChat).toHaveBeenCalledTimes(1);
    expect(screen.getByText("Yes")).toBeInTheDocument();
    expect(store.getState().attachedFiles).toHaveLength(1);
  });

  it("without a connection the buttons come back", () => {
    mocks.sendAnswer.mockReturnValue(false);
    asked();
    fireEvent.click(confirm());

    expect(screen.getByText(NOT_CONNECTED)).toBeInTheDocument();
    expect(confirm()).toBeEnabled();
  });
});
