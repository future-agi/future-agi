import PropTypes from "prop-types";
import { afterEach, describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "src/utils/test-utils";
import {
  fetchConversations,
  getConversation,
  checkStreamStatus,
  deleteConversation,
  renameConversation,
} from "../hooks/useFalconAPI";
import useFalconStore from "../store/useFalconStore";
import ChatListPanel from "../components/ChatListPanel";
import ChatInput from "../components/ChatInput";

function MockIconify({ icon, ...props }) {
  return <span data-testid="iconify" data-icon={icon} {...props} />;
}

MockIconify.propTypes = {
  icon: PropTypes.string.isRequired,
};

vi.mock("src/components/iconify", () => ({
  default: MockIconify,
}));

vi.mock("src/routes/hooks", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}));

vi.mock("../components/ContextSelector", () => ({
  default: () => <div data-testid="context-selector" />,
}));

vi.mock("../components/SlashCommandPicker", () => ({
  default: () => <div data-testid="slash-command-picker" />,
}));

vi.mock("../hooks/useFalconAPI", () => ({
  fetchConversations: vi.fn(),
  getConversation: vi.fn(),
  deleteConversation: vi.fn(),
  renameConversation: vi.fn(),
  checkStreamStatus: vi.fn(),
  uploadFile: vi.fn(),
}));

const CONV = {
  id: "11111111-1111-4111-8111-111111111111",
  title: "Finished chat",
  updated_at: new Date().toISOString(),
};

function renderSidebarAndComposer() {
  return render(
    <>
      <ChatListPanel />
      <ChatInput onSend={vi.fn()} onStop={vi.fn()} />
    </>,
  );
}

async function openConversation(streamStatus) {
  vi.mocked(checkStreamStatus).mockResolvedValue({
    status: true,
    result: { stream_status: streamStatus },
  });
  renderSidebarAndComposer();
  fireEvent.click(await screen.findByText(CONV.title));
  await waitFor(() => expect(checkStreamStatus).toHaveBeenCalledWith(CONV.id));
  await waitFor(() =>
    expect(useFalconStore.getState().messages).toHaveLength(2),
  );
}

beforeEach(() => {
  useFalconStore.getState().resetAll();
  vi.mocked(fetchConversations).mockReset();
  vi.mocked(getConversation).mockReset();
  vi.mocked(checkStreamStatus).mockReset();
  vi.mocked(fetchConversations).mockResolvedValue({
    results: [CONV],
    has_more: false,
  });
  vi.mocked(getConversation).mockResolvedValue({
    status: true,
    result: {
      id: CONV.id,
      messages: [
        { id: "m1", role: "user", content: "Hello" },
        { id: "m2", role: "assistant", content: "Hi there" },
      ],
    },
  });
});

describe("ChatListPanel reopening a conversation", () => {
  it.each(["done", "none", "error", "cancelled"])(
    "keeps the message box usable when the stream status is %s",
    async (streamStatus) => {
      await openConversation(streamStatus);
      expect(useFalconStore.getState().isStreaming).toBe(false);
      expect(
        screen.getByPlaceholderText("Ask a follow-up..."),
      ).not.toBeDisabled();
      expect(screen.queryByTitle("Stop")).not.toBeInTheDocument();
      expect(screen.getByTitle("Send")).toBeInTheDocument();
    },
  );

  it("unlocks the message box when switching from a streaming chat to a finished one", async () => {
    useFalconStore.getState().setStreaming(true, "other-message");
    await openConversation("done");
    await waitFor(() =>
      expect(useFalconStore.getState().isStreaming).toBe(false),
    );
    expect(
      screen.getByPlaceholderText("Ask a follow-up..."),
    ).not.toBeDisabled();
    expect(screen.queryByTitle("Stop")).not.toBeInTheDocument();
  });

  it("still locks the message box while the reply is running", async () => {
    await openConversation("running");
    await waitFor(() =>
      expect(useFalconStore.getState().isStreaming).toBe(true),
    );
    expect(screen.getByPlaceholderText("Ask a follow-up...")).toBeDisabled();
    expect(screen.getByTitle("Stop")).toBeInTheDocument();
  });
});

// The chat list asked for the stream status only after the history loaded, so
// a failed or slow history lookup showed a running reply as idle, and the
// chat being left kept the composer locked until both lookups finished.
describe("ChatListPanel stream status does not wait for the history", () => {
  const running = { status: true, result: { stream_status: "running" } };

  it("locks the message box when the history lookup fails", async () => {
    vi.mocked(checkStreamStatus).mockResolvedValue(running);
    vi.mocked(getConversation).mockReset().mockRejectedValue(new Error("x"));
    renderSidebarAndComposer();
    fireEvent.click(await screen.findByText(CONV.title));

    await waitFor(() =>
      expect(useFalconStore.getState().isStreaming).toBe(true),
    );
    expect(useFalconStore.getState().currentConversationId).toBe(CONV.id);
    expect(screen.getByTitle("Stop")).toBeInTheDocument();
  });

  it("locks the message box while the history lookup is still loading", async () => {
    vi.mocked(checkStreamStatus).mockResolvedValue(running);
    vi.mocked(getConversation)
      .mockReset()
      .mockImplementation(() => new Promise(() => {}));
    renderSidebarAndComposer();
    fireEvent.click(await screen.findByText(CONV.title));

    await waitFor(() =>
      expect(useFalconStore.getState().isStreaming).toBe(true),
    );
    expect(screen.getByTitle("Stop")).toBeInTheDocument();
  });

  it("gives the message box back as soon as another chat is picked", async () => {
    useFalconStore.getState().setStreaming(true, "other-message");
    vi.mocked(checkStreamStatus).mockImplementation(
      () => new Promise(() => {}),
    );
    vi.mocked(getConversation)
      .mockReset()
      .mockImplementation(() => new Promise(() => {}));
    renderSidebarAndComposer();
    fireEvent.click(await screen.findByText(CONV.title));

    expect(useFalconStore.getState()).toMatchObject({
      currentConversationId: CONV.id,
      isStreaming: false,
      streamingMessageId: null,
    });
    expect(
      screen.getByPlaceholderText("Ask a follow-up..."),
    ).not.toBeDisabled();
    expect(screen.queryByTitle("Stop")).not.toBeInTheDocument();
  });
});

// Opened from the list, a chat whose reply was still being written stayed empty
// and locked for ever: nobody asked the server for the reply, nor for its end.
describe("ChatListPanel follows a running reply", () => {
  const openWith = async (streamStatus) => {
    const onResume = vi.fn();
    vi.mocked(checkStreamStatus).mockResolvedValue({
      result: { stream_status: streamStatus },
    });
    render(<ChatListPanel onResume={onResume} />);
    fireEvent.click(await screen.findByText(CONV.title));
    await waitFor(() =>
      expect(useFalconStore.getState().messages).toHaveLength(2),
    );
    return onResume;
  };

  it("asks the server for it", async () => {
    const onResume = await openWith("running");
    expect(onResume).toHaveBeenCalledTimes(1);
    expect(onResume).toHaveBeenCalledWith(CONV.id);
  });

  it("asks for nothing in an idle chat", async () => {
    const onResume = await openWith("done");
    expect(onResume).not.toHaveBeenCalled();
  });
});

describe("ChatListPanel density", () => {
  it("lists chats in compact 28px rows", async () => {
    render(<ChatListPanel />);

    const title = await screen.findByText(CONV.title);
    expect(getComputedStyle(title.parentElement).height).toBe("28px");
  });

  it("keeps the search box at the 28px side-list height", async () => {
    render(<ChatListPanel />);

    const search = await screen.findByPlaceholderText("Search chats...");
    expect(getComputedStyle(search.closest(".MuiInputBase-root")).height).toBe(
      "28px",
    );
  });
});

describe("ChatListPanel rename and delete", () => {
  const choose = async (item) => {
    render(<ChatListPanel />);
    const row = (await screen.findByText(CONV.title)).parentElement;
    fireEvent.click(row.querySelector("button"));
    fireEvent.click(await screen.findByRole("menuitem", { name: item }));
    return screen.findByRole("dialog");
  };

  beforeEach(() => {
    vi.mocked(deleteConversation).mockReset().mockResolvedValue({});
    vi.mocked(renameConversation).mockReset().mockResolvedValue({});
    vi.stubGlobal("prompt", vi.fn());
  });

  afterEach(() => vi.unstubAllGlobals());

  it("asks before it deletes a chat", async () => {
    // The list is read again shortly after it is shown: then without the chat.
    vi.mocked(deleteConversation).mockImplementation(async () => {
      vi.mocked(fetchConversations).mockResolvedValue({ results: [] });
      return {};
    });
    const dialog = await choose("Delete");
    expect(dialog).toHaveTextContent(CONV.title);
    expect(deleteConversation).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole("button", { name: "Delete chat" }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(deleteConversation).toHaveBeenCalledWith(CONV.id);
    expect(screen.queryByText(CONV.title)).not.toBeInTheDocument();
  });

  it("keeps the chat after Cancel", async () => {
    await choose("Delete");
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(deleteConversation).not.toHaveBeenCalled();
    expect(screen.getByText(CONV.title)).toBeInTheDocument();
  });

  it("renames in the app's own dialog, not in the browser's", async () => {
    await choose("Rename");
    expect(window.prompt).not.toHaveBeenCalled();
    const name = screen.getByLabelText("Name");
    expect(name).toHaveValue(CONV.title);
    fireEvent.change(name, { target: { value: "  Refund questions " } });
    fireEvent.keyDown(name, { key: "Enter" });

    expect(await screen.findByText("Refund questions")).toBeInTheDocument();
    expect(renameConversation).toHaveBeenCalledWith(
      CONV.id,
      "Refund questions",
    );
  });

  it("keeps the new name in the dialog when it could not be saved", async () => {
    vi.mocked(renameConversation).mockRejectedValue(new Error("offline"));
    await choose("Rename");
    const name = screen.getByLabelText("Name");
    fireEvent.change(name, { target: { value: "Refunds" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => expect(renameConversation).toHaveBeenCalled());
    expect(screen.getByLabelText("Name")).toHaveValue("Refunds");
    expect(screen.getByText(CONV.title)).toBeInTheDocument();
  });
});
