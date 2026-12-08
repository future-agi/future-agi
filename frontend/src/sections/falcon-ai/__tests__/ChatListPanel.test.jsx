import PropTypes from "prop-types";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, act } from "src/utils/test-utils";
import {
  fetchConversations,
  getConversation,
  checkStreamStatus,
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

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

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

  it("restores the streaming state even when the history lookup fails", async () => {
    vi.mocked(getConversation).mockRejectedValue(new Error("history down"));
    vi.mocked(checkStreamStatus).mockResolvedValue({
      status: true,
      result: { stream_status: "running" },
    });
    renderSidebarAndComposer();
    fireEvent.click(await screen.findByText(CONV.title));
    await waitFor(() =>
      expect(useFalconStore.getState().isStreaming).toBe(true),
    );
    expect(useFalconStore.getState().currentConversationId).toBe(CONV.id);
    expect(screen.getByTitle("Stop")).toBeInTheDocument();
  });

  it("shows the streaming state while the history lookup is still pending", async () => {
    const lookup = deferred();
    vi.mocked(getConversation).mockImplementation(() => lookup.promise);
    vi.mocked(checkStreamStatus).mockResolvedValue({
      status: true,
      result: { stream_status: "running" },
    });
    renderSidebarAndComposer();
    fireEvent.click(await screen.findByText(CONV.title));
    await waitFor(() =>
      expect(useFalconStore.getState().isStreaming).toBe(true),
    );
    expect(useFalconStore.getState().messages).toHaveLength(0);
    expect(screen.getByTitle("Stop")).toBeInTheDocument();
    await act(async () => {
      lookup.resolve({
        status: true,
        result: { id: CONV.id, messages: [] },
      });
    });
  });

  it("ignores a late lookup and stream status after rapid switching", async () => {
    const convA = {
      id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
      title: "Chat A",
      updated_at: new Date().toISOString(),
    };
    const convB = {
      id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
      title: "Chat B",
      updated_at: new Date().toISOString(),
    };
    vi.mocked(fetchConversations).mockResolvedValue({
      results: [convA, convB],
      has_more: false,
    });
    const aLookup = deferred();
    const bLookup = deferred();
    vi.mocked(getConversation).mockImplementation((id) =>
      id === convA.id ? aLookup.promise : bLookup.promise,
    );
    const aStream = deferred();
    vi.mocked(checkStreamStatus).mockImplementation((id) =>
      id === convA.id
        ? aStream.promise
        : Promise.resolve({
            status: true,
            result: { stream_status: "done" },
          }),
    );
    renderSidebarAndComposer();
    fireEvent.click(await screen.findByText("Chat A"));
    fireEvent.click(await screen.findByText("Chat B"));
    await act(async () => {
      bLookup.resolve({
        status: true,
        result: {
          id: convB.id,
          messages: [{ id: "b1", role: "user", content: "B hello" }],
        },
      });
    });
    await waitFor(() =>
      expect(useFalconStore.getState().messages[0]?.content).toBe("B hello"),
    );
    await act(async () => {
      aStream.resolve({
        status: true,
        result: { stream_status: "running" },
      });
      aLookup.resolve({
        status: true,
        result: {
          id: convA.id,
          messages: [{ id: "a1", role: "user", content: "A hello" }],
        },
      });
    });
    expect(useFalconStore.getState().currentConversationId).toBe(convB.id);
    expect(useFalconStore.getState().messages[0]?.content).toBe("B hello");
    expect(useFalconStore.getState().isStreaming).toBe(false);
  });
});
