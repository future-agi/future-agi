import PropTypes from "prop-types";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor, act } from "src/utils/test-utils";
import {
  fetchConversations,
  getConversation,
  checkStreamStatus,
} from "../hooks/useFalconAPI";
import useFalconStore from "../store/useFalconStore";
import FalconAIHeader from "../components/FalconAIHeader";

function MockIconify({ icon, ...props }) {
  return <span data-testid="iconify" data-icon={icon} {...props} />;
}

MockIconify.propTypes = {
  icon: PropTypes.string.isRequired,
};

vi.mock("src/components/iconify", () => ({
  default: MockIconify,
}));

vi.mock("../hooks/useFalconAPI", () => ({
  fetchConversations: vi.fn(),
  getConversation: vi.fn(),
  checkStreamStatus: vi.fn(),
  listSkills: vi.fn(),
  createSkill: vi.fn(),
  updateSkill: vi.fn(),
  deleteSkill: vi.fn(),
}));

const CONV = {
  id: "11111111-1111-4111-8111-111111111111",
  title: "Running chat",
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

async function openHistoryAndSelect(streamStatus) {
  vi.mocked(checkStreamStatus).mockResolvedValue({
    status: true,
    result: { stream_status: streamStatus },
  });
  render(<FalconAIHeader />);
  fireEvent.click(screen.getByTitle("Chat history"));
  fireEvent.click(await screen.findByText(CONV.title));
  await waitFor(() => expect(checkStreamStatus).toHaveBeenCalledWith(CONV.id));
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
    result: { id: CONV.id, messages: [] },
  });
});

describe("FalconAIHeader history picker", () => {
  it("restores the streaming state of a still-running chat", async () => {
    await openHistoryAndSelect("running");
    await waitFor(() =>
      expect(useFalconStore.getState().isStreaming).toBe(true),
    );
  });

  it("shows the streaming state even when the history lookup fails", async () => {
    vi.mocked(getConversation).mockRejectedValue(new Error("history down"));
    await openHistoryAndSelect("running");
    await waitFor(() =>
      expect(useFalconStore.getState().isStreaming).toBe(true),
    );
    expect(useFalconStore.getState().currentConversationId).toBe(CONV.id);
  });

  it("shows the streaming state while the history lookup is still pending", async () => {
    const lookup = deferred();
    vi.mocked(getConversation).mockImplementation(() => lookup.promise);
    await openHistoryAndSelect("running");
    await waitFor(() =>
      expect(useFalconStore.getState().isStreaming).toBe(true),
    );
    expect(useFalconStore.getState().messages).toHaveLength(0);
    await act(async () => {
      lookup.resolve({
        status: true,
        result: { id: CONV.id, messages: [] },
      });
    });
  });

  it("leaves the chat idle when the stream already finished", async () => {
    useFalconStore.getState().setStreaming(true, "other-message");
    await openHistoryAndSelect("done");
    await waitFor(() =>
      expect(useFalconStore.getState().isStreaming).toBe(false),
    );
  });

  it("ignores a late lookup and stream status after rapid switching", async () => {
    const convA = {
      id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
      title: "Chat A",
    };
    const convB = {
      id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
      title: "Chat B",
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
    render(<FalconAIHeader />);
    fireEvent.click(screen.getByTitle("Chat history"));
    fireEvent.click(await screen.findByText("Chat A"));
    fireEvent.click(screen.getByTitle("Chat history"));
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
