// The Imagine chat's own context picker and attachments, from the click to the
// frame on the socket. Only the socket itself is a stand-in.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "src/utils/test-utils";
import ChatInput from "src/sections/falcon-ai/components/ChatInput";
import useFalconStore, {
  createFalconStore,
} from "src/sections/falcon-ai/store/useFalconStore";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import useImagineStore from "../useImagineStore";
import ImagineChatPanel from "../ImagineChatPanel";

const sockets = vi.hoisted(() => []);

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { accessToken: "mock-token" } }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "mock-ws" }),
}));
vi.mock("src/config-global", async (importOriginal) => ({
  ...(await importOriginal()),
  HOST_API: "http://localhost:8000",
  CURRENT_ENVIRONMENT: "local",
}));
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

Element.prototype.scrollTo = vi.fn();

class MockWebSocket {
  static OPEN = 1;

  constructor() {
    this.readyState = MockWebSocket.OPEN;
    this.send = vi.fn();
    this.close = vi.fn();
    sockets.push(this);
  }
}

const VIEW = "view-1";
const OWNER = "owner-1";
const CONVERSATION_KEY = `project-1::${VIEW}::${OWNER}`;
const FILE = {
  id: "file-1",
  name: "targets.csv",
  size: 12,
  content_type: "text/csv",
};

async function openPanel(props) {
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
      {...props}
    />,
  );
  await act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
  return store;
}

const pick = (from, to) => {
  fireEvent.click(screen.getByRole("button", { name: from }));
  fireEvent.click(screen.getByRole("menuitem", { name: to }));
};

function sentChat(text) {
  const box = screen.getByPlaceholderText("Ask a follow-up...");
  fireEvent.change(box, { target: { value: text } });
  fireEvent.keyDown(box, { key: "Enter" });
  const frames = sockets
    .at(-1)
    .send.mock.calls.map(([frame]) => JSON.parse(frame));
  return frames.filter((frame) => frame.type === "chat").at(-1);
}

beforeEach(() => {
  sockets.length = 0;
  let tickets = 0;
  vi.stubGlobal("WebSocket", MockWebSocket);
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => {
      tickets += 1;
      const ticket = `t${String(tickets).padStart(42, "0")}`;
      return { ok: true, status: 200, json: async () => ({ ticket }) };
    }),
  );
  // The signed-in tab knows its account, so its socket opens at once.
  sessionStorage.setItem(SS_KEY_USER_ID, "mock-user");
  useFalconStore.getState().resetAll();
  useImagineStore.getState().reset();
});

afterEach(() => {
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

describe("ImagineChatPanel context picker", () => {
  it("sends the pick beside the Imagine page and leaves the sidebar alone", async () => {
    useFalconStore.getState().setSelectedContext("prompts");
    const store = await openPanel();

    // It starts on its own choice, not on the sidebar's.
    pick("Auto", "Datasets");

    expect(store.getState().selectedContext).toBe("datasets");
    expect(useFalconStore.getState().selectedContext).toBe("prompts");
    expect(sentChat("Compare this trace").context).toMatchObject({
      page: "imagine",
      focus: "datasets",
      entity_type: "trace",
      entity_id: "trace-1",
      extra: { projectId: "project-1" },
    });
  });

  it("says which widgets the view shows, so Falcon can change them", async () => {
    await openPanel({
      widgets: [
        {
          id: "w-44b893da",
          type: "bar_chart",
          title: "Span latency",
          config: { series: [1, 2] },
          _source: { traceId: "trace-1" },
        },
      ],
    });
    expect(sentChat("Remove the chart").context.widgets).toEqual([
      { id: "w-44b893da", type: "bar_chart", title: "Span latency" },
    ]);
  });

  it("says that an empty view has none", async () => {
    await openPanel();
    expect(sentChat("Remove the chart").context.widgets).toEqual([]);
  });

  it("sends no second context while Auto is picked", async () => {
    await openPanel();
    const { context } = sentChat("Why is this slow?");
    expect(context.page).toBe("imagine");
    expect(context).not.toHaveProperty("focus");
  });

  it("still changes the sidebar's context from the sidebar's own picker", () => {
    render(<ChatInput onSend={vi.fn()} />);
    pick("Auto", "Tracing");
    expect(useFalconStore.getState().selectedContext).toBe("tracing");
  });
});

describe("ImagineChatPanel attachments", () => {
  it("sends the attached files once", async () => {
    const store = await openPanel();
    act(() => store.getState().addAttachedFile(FILE));

    expect(sentChat("Draw the targets").file_ids).toEqual(["file-1"]);

    expect(store.getState().attachedFiles).toEqual([]);
    const [question] = store.getState().messages;
    expect(question.files).toEqual([FILE]);
  });

  it("keeps the files when the message did not go out", async () => {
    const store = await openPanel();
    act(() => store.getState().addAttachedFile(FILE));
    sockets.at(-1).readyState = 3;

    expect(sentChat("Draw the targets")).toBeUndefined();
    expect(store.getState().attachedFiles).toEqual([FILE]);
  });
});
