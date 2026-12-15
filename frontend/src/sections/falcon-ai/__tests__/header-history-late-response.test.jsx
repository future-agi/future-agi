import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import FalconAIHeader from "../components/FalconAIHeader";
import { getConversation } from "../hooks/useFalconAPI";
import useFalconStore from "../store/useFalconStore";

vi.mock("../hooks/useFalconContext", () => ({ useFalconContext: () => ({}) }));
vi.mock("../hooks/useFalconAPI", () => ({
  fetchConversations: async () => ({
    results: ["A", "B"].map((id) => ({
      id,
      title: `Chat ${id}`,
      updated_at: "2025-01-01T12:00:00Z",
    })),
  }),
  getConversation: vi.fn(),
}));
vi.mock("../components/SkillEditorDialog", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const history = (content) => ({
  result: { messages: [{ id: content, role: "assistant", content }] },
});

// The next getConversation call waits until the returned function answers it.
function deferNext(mock) {
  let resolve;
  const promise = new Promise((res) => {
    resolve = res;
  });
  mock.mockReturnValueOnce(promise);
  return (value) =>
    act(async () => {
      resolve(value);
      await promise;
    });
}

// Picks a chat from the header's history menu, which closes after each pick.
async function pick(id) {
  fireEvent.click(screen.getByTitle("Chat history"));
  fireEvent.click(await screen.findByText(`Chat ${id}`));
}

const shownMessages = () =>
  useFalconStore.getState().messages.map((message) => message.content);

describe("Falcon header — chat history menu", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useFalconStore.getState().resetChat();
  });

  it("keeps the chat picked last when an earlier pick's history arrives late", async () => {
    const answerA = deferNext(getConversation);
    const answerB = deferNext(getConversation);
    render(<FalconAIHeader />);

    await pick("A");
    await pick("B");
    await answerB(history("from B"));
    await answerA(history("from A"));

    expect(useFalconStore.getState().currentConversationId).toBe("B");
    expect(shownMessages()).toEqual(["from B"]);
  });

  it("shows a picked chat's history once it arrives", async () => {
    const answerA = deferNext(getConversation);
    render(<FalconAIHeader />);

    await pick("A");
    await answerA(history("from A"));

    expect(useFalconStore.getState().currentConversationId).toBe("A");
    expect(shownMessages()).toEqual(["from A"]);
  });
});
