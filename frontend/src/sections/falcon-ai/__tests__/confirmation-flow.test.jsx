// Falcon's question with Confirm and Cancel, from the server's frame to the
// answer on the wire: the real page, sidebar, store and socket hook, with a
// fake WebSocket and REST API.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { HelmetProvider } from "react-helmet-async";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { act, fireEvent, render, screen, within } from "@testing-library/react";
import { SS_KEY_USER_ID } from "src/utils/sessionKeys";
import useFalconStore from "../store/useFalconStore";
import FalconAIFullPage from "../FalconAIFullPage";
import FalconAISidebar from "../FalconAISidebar";

const h = vi.hoisted(() => ({
  api: {
    checkStreamStatus: vi.fn(),
    createConversation: vi.fn(),
    getConversation: vi.fn(),
    uploadFile: vi.fn(),
  },
  notify: vi.fn(),
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: h.notify }));
vi.mock("notistack", () => ({ enqueueSnackbar: h.notify }));
vi.mock("src/routes/hooks", () => ({
  useRouter: () => ({ push: vi.fn(), replace: vi.fn() }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { accessToken: "mock-token" } }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "mock-ws" }),
}));
vi.mock("src/config-global", () => ({
  HOST_API: "http://localhost:8000",
  CURRENT_ENVIRONMENT: "local",
}));
vi.mock("../hooks/useFalconAPI", () => h.api);
vi.mock("../hooks/useFalconCatalog", () => ({ default: () => vi.fn() }));
vi.mock("../components/FalconAIHeader", () => ({ default: () => null }));
vi.mock("../components/ChatListPanel", () => ({ default: () => null }));
vi.mock("../components/SkillPicker", () => ({ default: () => null }));
vi.mock("../components/CustomizePanel", () => ({ default: () => null }));
vi.mock("../components/ContextSelector", () => ({ default: () => null }));
vi.mock("../components/SlashCommandPicker", () => ({ default: () => null }));

const LINE = "Delete dataset tickets-a";
const TEXT = [
  "Confirmation required before running:",
  `- ${LINE}`,
  "",
  'Reply "yes" to proceed, or "cancel" to stop.',
].join("\n");
const REPLY = `I found the dataset.\n\n${TEXT}`;
const QUESTION = {
  question_id: "q1",
  message_id: "a1",
  calls: [{ tool_name: "delete_dataset", text: LINE }],
  also_covers: [],
  destructive: true,
};
const ASKED = [
  { id: "u1", role: "user", content: "Delete tickets-a" },
  { id: "a1", role: "assistant", content: REPLY },
];
const DONE_IN_OTHER_TAB = [
  ...ASKED,
  { id: "u2", role: "user", content: "Yes" },
  { id: "a2", role: "assistant", content: "Deleted." },
];

let sockets;
class MockWebSocket {
  static CONNECTING = 0;
  static OPEN = 1;

  constructor() {
    this.readyState = MockWebSocket.OPEN;
    this.send = vi.fn();
    this.close = vi.fn();
    sockets.push(this);
  }
}

const socket = () => sockets[sockets.length - 1];
const frames = (type) =>
  sockets
    .flatMap((ws) => ws.send.mock.calls.map(([raw]) => JSON.parse(raw)))
    .filter((frame) => frame.type === type);
const tick = () =>
  act(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
const receive = (type, data = {}) =>
  act(() =>
    socket().onmessage({
      data: JSON.stringify({ type, data: { conversation_id: "c1", ...data } }),
    }),
  );

const saved = (messages, open) =>
  h.api.getConversation.mockResolvedValue({
    result: {
      id: "c1",
      messages,
      ...(open === undefined ? {} : { open_confirmation: open }),
    },
  });

const VIEWS = {
  page: () => (
    <Routes>
      <Route
        path="/dashboard/falcon-ai/:conversationId?"
        element={<FalconAIFullPage />}
      />
    </Routes>
  ),
  sidebar: () => <FalconAISidebar />,
};

async function open(view = "page", path = "/dashboard/falcon-ai/c1") {
  if (view === "sidebar") {
    useFalconStore.getState().openSidebar();
    useFalconStore.getState().setCurrentConversation("c1");
  }
  const result = render(
    <HelmetProvider>
      <MemoryRouter initialEntries={[view === "page" ? path : "/dashboard"]}>
        {VIEWS[view]()}
      </MemoryRouter>
    </HelmetProvider>,
  );
  await tick();
  await tick();
  return result;
}

const box = () => screen.getByPlaceholderText("Ask a follow-up...");
const type = (text) => {
  fireEvent.change(box(), { target: { value: text } });
  fireEvent.keyDown(box(), { key: "Enter" });
};
const confirmButton = () => screen.queryByRole("button", { name: LINE });
const cancelButton = () => screen.queryByRole("button", { name: "Cancel" });

// A turn that ends with the question, as the server streams it.
async function ask({ question = QUESTION, text = REPLY } = {}) {
  type("Delete tickets-a");
  await tick();
  receive("text_delta", { message_id: "a1", delta: text });
  receive("confirmation_question", question);
  receive("done", { message_id: "a1" });
}

const becomeVisible = async () => {
  act(() => document.dispatchEvent(new Event("visibilitychange")));
  await tick();
};
const loseConnection = async () => {
  vi.useFakeTimers();
  act(() => {
    socket().readyState = 3;
    socket().onclose({ code: 1006 });
  });
  await act(async () => vi.advanceTimersByTimeAsync(1500));
  vi.useRealTimers();
};

beforeEach(() => {
  sockets = [];
  vi.stubGlobal("WebSocket", MockWebSocket);
  vi.stubGlobal(
    "fetch",
    vi.fn(async () => ({
      ok: true,
      status: 200,
      json: async () => ({ ticket: "t".repeat(43) }),
    })),
  );
  Element.prototype.scrollTo = vi.fn();
  sessionStorage.setItem(SS_KEY_USER_ID, "mock-user");
  Object.values(h.api).forEach((fn) => fn.mockReset());
  h.notify.mockReset();
  h.api.checkStreamStatus.mockResolvedValue({
    result: { stream_status: "none" },
  });
  saved([]);
  useFalconStore.getState().resetAll();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
  sessionStorage.clear();
});

describe.each(["page", "sidebar"])("a question in the %s", (view) => {
  it("shows the buttons and not the question's text a second time", async () => {
    await open(view);
    await ask();

    expect(screen.getByText("I found the dataset.")).toBeInTheDocument();
    expect(screen.queryByText(/Confirmation required/)).toBeNull();
    expect(screen.queryByText(/Reply "yes"/)).toBeNull();
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
    expect(confirmButton()).toBeEnabled();
    expect(cancelButton()).toBeEnabled();
    expect(confirmButton()).not.toHaveFocus();
    expect(screen.getByRole("status")).toHaveTextContent(
      `Should Falcon do this? ${LINE}`,
    );
  });

  it.each([
    ["confirm", "Yes", "Confirmed"],
    ["cancel", "Cancel", "Cancelled"],
  ])("a click on %s sends one chat message", async (answer, text, label) => {
    await open(view);
    await ask();
    // A chat may show less than all of its history (Imagine does).
    const older = [{ id: "o1" }, { id: "o2" }];
    saved([...older, ...ASKED, { id: "u2" }, { id: "a2" }], null);
    fireEvent.change(box(), { target: { value: "my next idea" } });
    act(() =>
      useFalconStore.getState().addAttachedFile({ id: "f1", name: "a.csv" }),
    );

    const button = answer === "confirm" ? confirmButton() : cancelButton();
    // Both clicks of a double click, before React draws again.
    act(() => {
      button.click();
      button.click();
    });

    const chats = frames("chat");
    expect(chats).toHaveLength(2);
    expect(chats[0]).not.toHaveProperty("confirmation");
    expect(chats[1]).not.toHaveProperty("question_seen");
    expect(chats[1]).toMatchObject({
      type: "chat",
      message: text,
      conversation_id: "c1",
      file_ids: [],
      confirmation: { question_id: "q1", answer },
    });
    const { messages, attachedFiles } = useFalconStore.getState();
    expect(messages.at(-2)).toMatchObject({ role: "user", content: text });
    // What stands in the message box stays there.
    expect(attachedFiles).toHaveLength(1);
    expect(box()).toHaveValue("my next idea");

    // On its way: both off, the clicked one shows it.
    expect(confirmButton()).toBeDisabled();
    expect(cancelButton()).toBeDisabled();
    expect(button).toContainElement(screen.getByRole("progressbar"));

    receive("text_delta", { message_id: "a2", delta: "Fine." });
    expect(screen.getByText(label)).toBeInTheDocument();
    expect(confirmButton()).toBeNull();
    receive("done", { message_id: "a2" });
    await tick();
    expect(h.api.getConversation).toHaveBeenCalled();
    expect(screen.getByText(label)).toBeInTheDocument();
    expect(screen.getByRole("status")).toBeEmptyDOMElement();
  });

  it("a typed answer closes the question", async () => {
    await open(view);
    await ask();
    type("yes please");
    await tick();
    expect(screen.getByText("Answered in the chat")).toBeInTheDocument();
    expect(cancelButton()).toBeNull();
    expect(frames("chat").at(-1)).toMatchObject({ message: "yes please" });
    expect(frames("chat").at(-1)).not.toHaveProperty("confirmation");
  });

  it("without a connection a click says so and keeps the buttons", async () => {
    await open(view);
    await ask();
    const before = useFalconStore.getState().messages.length;
    socket().readyState = 3;
    fireEvent.click(confirmButton());

    expect(h.notify).toHaveBeenCalledWith(
      "Falcon isn't connected. Try again in a moment.",
      { variant: "warning" },
    );
    expect(useFalconStore.getState().messages).toHaveLength(before);
    expect(useFalconStore.getState().isStreaming).toBe(false);
    expect(confirmButton()).toBeEnabled();

    socket().readyState = 1;
    fireEvent.click(confirmButton());
    expect(frames("chat")).toHaveLength(2);
  });
});

describe("while Falcon runs and after Stop", () => {
  it("the buttons wait for the end of the run, like the message box", async () => {
    await open();
    type("Delete tickets-a");
    await tick();
    receive("text_delta", { message_id: "a1", delta: REPLY });
    receive("confirmation_question", QUESTION);
    expect(confirmButton()).toBeDisabled();
    expect(box()).toBeDisabled();
    receive("done", { message_id: "a1" });
    expect(confirmButton()).toBeEnabled();
    expect(box()).toBeEnabled();
  });

  it("Stop asks the server whether the question still stands", async () => {
    await open();
    type("Delete tickets-a");
    await tick();
    receive("text_delta", { message_id: "a1", delta: REPLY });
    receive("confirmation_question", QUESTION);
    saved(ASKED, null);
    receive("stopped");
    await tick();
    expect(cancelButton()).toBeNull();
    expect(screen.getByText("Answered in the chat")).toBeInTheDocument();
  });

  it("a refused answer gives the buttons back", async () => {
    await open();
    await ask();
    saved(ASKED, QUESTION);
    fireEvent.click(confirmButton());
    receive("error", { error: "Rate limit exceeded." });
    await tick();
    expect(screen.getByText("Rate limit exceeded.")).toBeInTheDocument();
    expect(confirmButton()).toBeEnabled();
  });

  it("a closed connection for good leaves no button working for ever", async () => {
    await open();
    await ask();
    fireEvent.click(confirmButton());
    act(() => socket().onclose({ code: 4404 }));
    expect(confirmButton()).toBeEnabled();
    expect(screen.queryByRole("progressbar")).toBeNull();
  });
});

describe("a newer question", () => {
  it("replaces the older one", async () => {
    await open();
    await ask();
    saved([], null);
    fireEvent.click(cancelButton());
    receive("text_delta", { message_id: "a2", delta: "Then this?" });
    receive("confirmation_question", {
      ...QUESTION,
      question_id: "q2",
      message_id: "a2",
      calls: [{ tool_name: "delete_dataset", text: "Delete dataset b" }],
    });
    receive("done", { message_id: "a2" });
    expect(screen.getByText("Cancelled")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Delete dataset b" }));
    expect(frames("chat").at(-1).confirmation).toEqual({
      question_id: "q2",
      answer: "confirm",
    });
  });

  it("closes an older one nobody answered here", async () => {
    await open();
    await ask();
    act(() => {
      useFalconStore
        .getState()
        .addMessage({ id: "a2", role: "assistant", content: "" });
      useFalconStore
        .getState()
        .askQuestion({ ...QUESTION, question_id: "q2", message_id: "a2" });
    });
    expect(screen.getByText("Answered in the chat")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: LINE })).toHaveLength(1);
  });

  it("the same frame again keeps the answer", async () => {
    await open();
    await ask();
    type("no, wait");
    receive("confirmation_question", QUESTION);
    expect(screen.getByText("Answered in the chat")).toBeInTheDocument();
  });

  it("a chat opened while Falcon asks shows the question's text once", async () => {
    // The question is stored a moment before the reply that asks it.
    saved(ASKED.slice(0, 1), QUESTION);
    h.api.checkStreamStatus.mockResolvedValue({
      result: { stream_status: "running" },
    });
    await open();
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
    receive("text_delta", { message_id: "a1", delta: REPLY });
    receive("confirmation_question", QUESTION);
    receive("done", { message_id: "a1" });
    expect(screen.getByText("I found the dataset.")).toBeInTheDocument();
    expect(screen.queryByText(/Confirmation required/)).toBeNull();
    expect(screen.getAllByRole("listitem")).toHaveLength(1);
    expect(confirmButton()).toBeEnabled();
  });
});

describe("reload, other tabs and reconnect", () => {
  it("a reload brings the open question back, once", async () => {
    saved(ASKED, QUESTION);
    await open();
    expect(screen.getByText("I found the dataset.")).toBeInTheDocument();
    expect(screen.queryByText(/Confirmation required/)).toBeNull();
    expect(confirmButton()).toBeEnabled();
    fireEvent.click(confirmButton());
    expect(frames("chat")[0].confirmation).toEqual({
      question_id: "q1",
      answer: "confirm",
    });
  });

  it("finds the asking reply when the server does not name it", async () => {
    saved(ASKED, { ...QUESTION, message_id: null });
    await open();
    expect(confirmButton()).toBeEnabled();
    expect(screen.queryByText(/Confirmation required/)).toBeNull();
  });

  it("shows a question whose reply was not saved, never bare buttons", async () => {
    saved([{ id: "a0", role: "assistant", content: "Hello." }], {
      ...QUESTION,
      message_id: "lost",
    });
    await open();
    expect(screen.getByRole("listitem")).toHaveTextContent(LINE);
    expect(confirmButton()).toBeEnabled();
  });

  it("an answered chat has no buttons after a reload", async () => {
    saved(DONE_IN_OTHER_TAB, null);
    await open();
    expect(cancelButton()).toBeNull();
    expect(screen.getByText(/Confirmation required/)).toBeInTheDocument();
  });

  it.each([
    ["confirmed", "Confirmed", () => fireEvent.click(confirmButton())],
    ["cancelled", "Cancelled", () => fireEvent.click(cancelButton())],
    ["answered in the chat", "Answered in the chat", () => type("which one?")],
  ])(
    "a question that was %s looks the same after a reload",
    async (confirmation_result, label, answer) => {
      // The server's own form: sentence, remark, and the arguments below.
      const text = REPLY.replace(
        LINE,
        `${LINE} (this can delete or overwrite existing data)\n  \`delete_dataset\` with parameters \`{"dataset_id":"3f0c"}\``,
      );
      const details = '{\n  "dataset_id": "3f0c"\n}';
      const { unmount } = await open();
      await ask({
        text,
        question: {
          ...QUESTION,
          calls: [{ ...QUESTION.calls[0], details, details_open: false }],
        },
      });
      answer();
      await tick();
      receive("text_delta", { message_id: "a2", delta: "Fine." });
      receive("done", { message_id: "a2" });
      await tick();
      const openDetails = () =>
        fireEvent.click(screen.getByRole("button", { name: /^Details/ }));
      openDetails();
      const card = screen.getByRole("group").outerHTML;
      expect(screen.getByText(label)).toBeInTheDocument();
      unmount();

      useFalconStore.getState().resetAll();
      saved(
        [
          ASKED[0],
          { ...ASKED[1], content: text, confirmation_result },
          { id: "u2", role: "user", content: "x" },
          { id: "a2", role: "assistant", content: "Fine." },
        ],
        null,
      );
      await open();
      openDetails();
      expect(screen.getByRole("region").textContent).toBe(details);
      const ids = /(id|aria-labelledby|aria-controls)="[^"]*"/g;
      expect(screen.getByRole("group").outerHTML.replace(ids, "")).toBe(
        card.replace(ids, ""),
      );
      expect(screen.getByText("I found the dataset.")).toBeInTheDocument();
      expect(screen.queryByText(/Confirmation required/)).toBeNull();
      expect(cancelButton()).toBeNull();
    },
  );

  it("an answered question beside an open one: only the open one has buttons", async () => {
    saved(
      [
        { ...ASKED[1], id: "a0", confirmation_result: "cancelled" },
        { id: "u1", role: "user", content: "Again" },
        ASKED[1],
      ],
      QUESTION,
    );
    await open();
    expect(screen.getAllByRole("group")).toHaveLength(2);
    expect(screen.getByText("Cancelled")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Cancel" })).toHaveLength(1);
    await becomeVisible();
    expect(screen.getByText("Cancelled")).toBeInTheDocument();
    fireEvent.click(confirmButton());
    expect(frames("chat")[0].confirmation.question_id).toBe("q1");
  });

  it("a word it does not know leaves the text", async () => {
    saved([{ ...ASKED[1], confirmation_result: "expired" }], null);
    await open();
    expect(screen.getByText(/Confirmation required/)).toBeInTheDocument();
    expect(screen.queryByRole("group")).toBeNull();
  });

  it("coming back to a tab shows what another tab answered", async () => {
    saved(ASKED, QUESTION);
    await open();
    saved(DONE_IN_OTHER_TAB, null);
    await becomeVisible();
    expect(cancelButton()).toBeNull();
    expect(screen.getByText("Deleted.")).toBeInTheDocument();
  });

  it("coming back to a tab keeps a question that is still open", async () => {
    saved(ASKED, QUESTION);
    await open();
    await becomeVisible();
    expect(h.api.getConversation).toHaveBeenCalledTimes(2);
    expect(confirmButton()).toBeEnabled();
  });

  it("asks the server nothing on return when no question waits", async () => {
    saved(DONE_IN_OTHER_TAB, null);
    await open();
    await becomeVisible();
    expect(h.api.getConversation).toHaveBeenCalledTimes(1);
  });

  it("a click on a question another tab answered ends with the whole chat", async () => {
    saved(ASKED, QUESTION);
    await open();
    fireEvent.click(cancelButton());
    const gone = "This question is no longer open.";
    saved(
      [
        ...DONE_IN_OTHER_TAB,
        { id: "u3", role: "user", content: "Cancel" },
        { id: "a3", role: "assistant", content: gone },
      ],
      null,
    );
    receive("text_delta", { message_id: "a3", delta: gone });
    receive("done", { message_id: "a3" });
    await tick();
    // It must not say "Cancelled" here: the other tab confirmed.
    expect(screen.queryByText("Cancelled")).toBeNull();
    expect(screen.getByText("Deleted.")).toBeInTheDocument();
    expect(screen.getByText(gone)).toBeInTheDocument();
    expect(cancelButton()).toBeNull();
  });

  it("a typed yes names the question its own tab shows", async () => {
    const newer = {
      ...QUESTION,
      question_id: "q2",
      message_id: "b1",
      calls: [{ tool_name: "delete_dataset", text: "Delete dataset b" }],
    };
    // This tab still shows question A; the other tab has got question B.
    saved(ASKED, QUESTION);
    const { unmount } = await open();
    type("yes");
    expect(frames("chat")[0]).toMatchObject({
      message: "yes",
      question_seen: "q1",
    });
    // The server runs nothing and asks B again: from now on B is on the screen.
    receive("text_delta", { message_id: "b1", delta: "Delete dataset b?" });
    receive("confirmation_question", newer);
    receive("done", { message_id: "b1" });
    expect(screen.getByText("Answered in the chat")).toBeInTheDocument();
    type("yes");
    expect(frames("chat")[1]).toMatchObject({ question_seen: "q2" });
    receive("done", { message_id: "b2" });
    // Nothing is open any more, and the message says that too.
    type("thanks");
    expect(frames("chat")[2]).toMatchObject({ question_seen: "" });
    unmount();

    useFalconStore.getState().resetAll();
    saved([{ id: "b1", role: "assistant", content: "B?" }], newer);
    await open();
    type("yes");
    expect(frames("chat")[3]).toMatchObject({ question_seen: "q2" });
  });

  it("a typed yes says when its tab shows no question", async () => {
    // Another tab has a question open that this one has not heard of.
    saved(ASKED.slice(0, 1), null);
    await open();
    type("yes");
    expect(frames("chat")[0]).toMatchObject({
      message: "yes",
      question_seen: "",
    });
  });

  const REPLACED = "This question was replaced by a newer one.";
  const NOT_MADE = "This was confirmed, but it was not carried out.";
  const UNKNOWN =
    "This was confirmed. Whether it was carried out is not known; ask me to check.";
  it.each([
    ["confirmed", "This was already confirmed and is running.", "Confirmed"],
    [
      "answered in the chat",
      "This was already confirmed and is done.",
      "Confirmed",
    ],
    ["not carried out", NOT_MADE, NOT_MADE],
    ["not known", UNKNOWN, UNKNOWN],
    ["cancelled", "This was already cancelled.", "Cancelled"],
    ["answered in the chat", REPLACED, REPLACED],
    [null, REPLACED, REPLACED],
  ])(
    "a late click on a question that is %s shows: %s",
    async (confirmation_result, sentence, label) => {
      saved(ASKED, QUESTION);
      await open();
      // The other answer than the one that counted, where there was one.
      const late = label === "Confirmed" ? cancelButton() : confirmButton();
      fireEvent.click(late);
      const newer = {
        ...QUESTION,
        question_id: "q2",
        message_id: "a2",
        calls: [{ tool_name: "delete_dataset", text: "Delete dataset b" }],
      };
      const isReplaced = sentence === REPLACED;
      saved(
        [
          ASKED[0],
          { ...ASKED[1], confirmation_result },
          { id: "u2", role: "user", content: "and now?" },
          { id: "a2", role: "assistant", content: "Delete dataset b?" },
          { id: "u3", role: "user", content: "Yes" },
          { id: "a3", role: "assistant", content: sentence },
        ],
        isReplaced ? newer : null,
      );
      receive("text_delta", { message_id: "a3", delta: sentence });
      receive("done", { message_id: "a3" });
      await tick();

      const [card] = screen.getAllByRole("group");
      expect(card).toHaveTextContent(LINE);
      expect(card).toHaveTextContent(label);
      expect(within(card).queryByRole("button")).toBeNull();
      // The reply shows as it came; a newer question has its own buttons.
      expect(screen.getAllByText(sentence)).toHaveLength(
        sentence === label ? 2 : 1,
      );
      expect(screen.queryAllByText("Confirmed")).toHaveLength(
        label === "Confirmed" ? 1 : 0,
      );
      expect(screen.queryAllByRole("button", { name: "Cancel" })).toHaveLength(
        isReplaced ? 1 : 0,
      );
      expect(screen.queryByText(/Confirmation required/)).toBeNull();
    },
  );

  it("a confirmed change that was not made does not say Confirmed, also after a reload", async () => {
    await open();
    await ask();
    const messages = [
      ASKED[0],
      { ...ASKED[1], confirmation_result: "not carried out" },
      { id: "u2", role: "user", content: "Yes" },
      { id: "a2", role: "assistant", content: "The dataset is locked." },
    ];
    saved(messages, null);
    fireEvent.click(confirmButton());
    receive("text_delta", {
      message_id: "a2",
      delta: "The dataset is locked.",
    });
    receive("done", { message_id: "a2" });
    await tick();
    expect(screen.getByRole("group")).toHaveTextContent(NOT_MADE);
    expect(screen.queryByText("Confirmed")).toBeNull();

    act(() =>
      useFalconStore.getState().setMessages(
        messages.map((m) => ({ ...m, blocks: undefined })),
        null,
      ),
    );
    expect(screen.getByRole("group")).toHaveTextContent(NOT_MADE);
    expect(cancelButton()).toBeNull();
  });

  it("a late click with nothing new in the chat still ends right", async () => {
    saved(ASKED, QUESTION);
    await open();
    fireEvent.click(confirmButton());
    saved([ASKED[0], { ...ASKED[1], confirmation_result: "cancelled" }], null);
    receive("text_delta", {
      message_id: "a3",
      delta: "This was already cancelled.",
    });
    receive("done", { message_id: "a3" });
    await tick();
    expect(screen.getByText("Cancelled")).toBeInTheDocument();
    expect(screen.queryByText("Confirmed")).toBeNull();
  });

  it("a new connection checks the open question", async () => {
    saved(ASKED, QUESTION);
    await open();
    act(() => socket().onopen());
    expect(h.api.getConversation).toHaveBeenCalledTimes(1);
    saved(DONE_IN_OTHER_TAB, null);
    await loseConnection();
    expect(sockets).toHaveLength(2);
    act(() => socket().onopen());
    await tick();
    expect(cancelButton()).toBeNull();
    expect(screen.getByText("Deleted.")).toBeInTheDocument();
  });

  it("a question asked while the connection was gone still gets its buttons", async () => {
    await open();
    type("Delete tickets-a");
    await tick();
    await loseConnection();
    act(() => socket().onopen());
    expect(frames("reconnect")).toHaveLength(1);
    saved(ASKED, QUESTION);
    receive("reconnect_status", { status: "none" });
    await tick();
    expect(confirmButton()).toBeEnabled();
  });

  it("an answer typed without a connection goes out for the question it was typed under", async () => {
    await open();
    await ask();
    socket().readyState = 3;
    type("yes");
    expect(cancelButton()).toBeNull();
    await loseConnection();
    act(() => socket().onopen());
    expect(frames("chat")).toHaveLength(1);
    receive("pong");
    expect(frames("chat")).toHaveLength(2);
    expect(frames("chat")[1]).toMatchObject({
      message: "yes",
      question_seen: "q1",
    });
  });

  it("a click lost with the connection gives the buttons back, with the question once", async () => {
    await open();
    await ask();
    fireEvent.click(confirmButton());
    await loseConnection();
    act(() => socket().onopen());
    saved(ASKED, QUESTION);
    // The server knows only its last run and plays it again.
    receive("reconnect_status", { status: "done" });
    receive("text_delta", { message_id: "a1", delta: REPLY });
    receive("confirmation_question", QUESTION);
    expect(screen.queryByText("Confirmed")).toBeNull();
    receive("done", { message_id: "a1" });
    await tick();
    expect(confirmButton()).toBeEnabled();
    expect(screen.getAllByText("I found the dataset.")).toHaveLength(1);
    expect(screen.queryByText(/Confirmation required/)).toBeNull();
  });
});

// "2 steps" above a reply. The change Falcon asks about is no failure.
describe("the line of steps above a question", () => {
  const HELD = `Confirmation required before running 'delete_dataset' with parameters {"id": "3f0c"} (this can delete or overwrite existing data). No changes were made.`;
  const list = {
    call_id: "t1",
    tool_name: "list_datasets",
    params: {},
    status: "completed",
    result_summary: "3 datasets",
  };
  const held = {
    call_id: "t2",
    tool_name: "delete_dataset",
    params: { id: "3f0c" },
    status: "error",
    result_summary: HELD,
    result_full: HELD,
  };
  const line = () => screen.getAllByRole("button", { name: /^\d+ steps?/ })[0];
  const expectList = (sentence) => {
    expect(line()).not.toHaveTextContent("failed");
    fireEvent.click(line());
    expect(screen.getAllByText(sentence)[0]).toBeVisible();
    expect(screen.queryByText(HELD)).toBeNull();
  };
  const runSteps = (message_id = "a1") => {
    for (const { call_id, tool_name, params } of [list, held])
      receive("tool_call_start", { message_id, call_id, tool_name, params });
    receive("confirmation_required", { message_id, call_id: "t2" });
    receive("tool_call_result", { message_id, ...list });
  };
  const askWithSteps = async () => {
    type("Delete tickets-a");
    await tick();
    runSteps();
    // The other step is still to be reported; nothing is being deleted.
    expect(line()).toHaveTextContent("1 waiting for you");
    receive("tool_call_result", { message_id: "a1", ...held });
    receive("text_delta", { message_id: "a1", delta: REPLY });
    expect(line()).toHaveTextContent("1 waiting for you");
    receive("confirmation_question", QUESTION);
    receive("done", { message_id: "a1" });
  };
  const inHistory = (more, later = []) => [
    ASKED[0],
    { ...ASKED[1], tool_calls: [list, held], ...more },
    ...later,
  ];
  const typed = (content) => ({ id: "u2", role: "user", content });

  it("waits for the person, also in the opened list", async () => {
    await open();
    await askWithSteps();
    expect(line()).toHaveTextContent("1 waiting for you");
    expectList("This waits for your answer. It has not run yet.");
  });

  it.each([
    ["Confirm", confirmButton, "You confirmed this."],
    ["Cancel", cancelButton, "You cancelled this. It did not run."],
  ])("after %s it says so", async (name, button, sentence) => {
    await open();
    await askWithSteps();
    fireEvent.click(button());
    expect(line()).toHaveTextContent("1 waiting for you");
    receive("text_delta", { message_id: "a2", delta: "Fine." });
    expect(line()).not.toHaveTextContent("waiting");
    if (name === "Cancel") expect(line()).toHaveTextContent("1 cancelled");
    else expect(line().textContent).toMatch(/^2 steps( · \d+s)?$/);
    expectList(sentence);
  });

  it.each([
    ["open", {}, QUESTION, "2 steps · 1 waiting for you"],
    ["confirmed", { confirmation_result: "confirmed" }, null, "2 steps"],
    [
      "cancelled",
      { confirmation_result: "cancelled" },
      null,
      "2 steps · 1 cancelled",
    ],
    [
      "not carried out",
      { confirmation_result: "not carried out" },
      null,
      "2 steps · 1 needed your OK",
    ],
  ])("after a reload, %s", async (_, more, question, text) => {
    saved(inHistory(more, question ? [] : [typed("x")]), question);
    await open();
    expect(line().textContent).toBe(text);
  });

  it("after a reload, a typed yes shows by the step of the next reply", async () => {
    const made = { ...held, status: "completed", result_summary: "Deleted" };
    saved(
      inHistory({ confirmation_result: "answered in the chat" }, [
        typed("yes"),
        { id: "a2", role: "assistant", content: "Done.", tool_calls: [made] },
      ]),
      null,
    );
    await open();
    expect(line().textContent).toBe("2 steps");
  });

  it("an older server: it waits while the question is the last word, then not", async () => {
    saved(inHistory({}));
    await open();
    expect(line()).toHaveTextContent("1 waiting for you");
    type("no");
    expect(line()).toHaveTextContent("1 needed your OK");
    expectList("This needed your OK first, so it did not run here.");
  });

  it("a real failure stays one", async () => {
    saved(
      inHistory({
        tool_calls: [list, { ...held, result_summary: "Not found" }],
      }),
      null,
    );
    await open();
    expect(line()).toHaveTextContent("2 steps · 1 failed");
  });
});

describe.each(["page", "sidebar"])(
  "a message typed before the connection is there, in the %s",
  (view) => {
    const openUnconnected = async () => {
      await open(view);
      socket().readyState = MockWebSocket.CONNECTING;
    };
    const connected = () => {
      act(() => {
        socket().readyState = MockWebSocket.OPEN;
        socket().onopen();
      });
    };
    const sent = () => frames("chat").map((frame) => frame.message);

    it("says that it is being sent, and goes out once", async () => {
      await openUnconnected();
      type("Which runs failed?");
      await tick();
      expect(screen.getByText("Sending…")).toBeInTheDocument();
      expect(sent()).toEqual([]);

      connected();
      // Open is not yet accepted, and there is no reply to ask for.
      expect(sent()).toEqual([]);
      expect(frames("ping")).toHaveLength(1);
      expect(frames("reconnect")).toHaveLength(0);
      receive("pong");
      expect(sent()).toEqual(["Which runs failed?"]);
      expect(frames("chat")[0]).toMatchObject({
        conversation_id: "c1",
        question_seen: "",
      });
      expect(screen.queryByText("Sending…")).toBeNull();

      receive("pong");
      connected();
      receive("pong");
      expect(sent()).toHaveLength(1);
      receive("text_delta", { message_id: "a1", delta: "Two runs." });
      receive("done", { message_id: "a1" });
      expect(screen.getByText("Two runs.")).toBeInTheDocument();
      expect(useFalconStore.getState().messages).toHaveLength(2);
      expect(box()).toBeEnabled();
    });

    it("waits on when the new connection is refused before an answer", async () => {
      await openUnconnected();
      type("one");
      await tick();
      connected();
      await loseConnection();
      expect(sent()).toEqual([]);
      expect(screen.getByText("Sending…")).toBeInTheDocument();
      connected();
      receive("pong");
      expect(sent()).toEqual(["one"]);
    });

    it("keeps the order, and of one chat sends the next after the answer", async () => {
      await openUnconnected();
      const go = (id) =>
        act(() => useFalconStore.getState().setCurrentConversation(id));
      type("one");
      await tick();
      go("c2");
      expect(screen.queryByText("one")).toBeNull();
      type("two");
      await tick();
      go("c1");
      expect(screen.getByText("one")).toBeInTheDocument();
      type("three");
      await tick();
      expect(screen.getAllByText("Sending…")).toHaveLength(2);

      connected();
      receive("pong");
      expect(sent()).toEqual(["one", "two"]);
      expect(frames("chat").map((f) => f.conversation_id)).toEqual([
        "c1",
        "c2",
      ]);
      receive("done", { conversation_id: "c2", message_id: "b1" });
      expect(sent()).toHaveLength(2);
      receive("text_delta", { message_id: "a1", delta: "First." });
      receive("done", { message_id: "a1" });
      expect(sent()).toEqual(["one", "two", "three"]);
      expect(screen.queryByText("Sending…")).toBeNull();
    });

    it("after half a minute it is not sent, and Send again sends it once", async () => {
      await openUnconnected();
      vi.useFakeTimers();
      type("Which runs failed?");
      await act(async () => vi.advanceTimersByTimeAsync(29000));
      expect(screen.getByText("Sending…")).toBeInTheDocument();
      await act(async () => vi.advanceTimersByTimeAsync(1500));
      vi.useRealTimers();
      expect(screen.getByRole("alert")).toHaveTextContent("Not sent");
      expect(screen.queryByText(/didn't answer/)).toBeNull();
      expect(box()).toBeEnabled();

      // It does not go out behind the person's back.
      connected();
      receive("pong");
      expect(sent()).toEqual([]);

      const again = screen.getByRole("button", { name: "Send again" });
      act(() => {
        again.click();
        again.click();
      });
      expect(sent()).toEqual(["Which runs failed?"]);
      expect(screen.queryByText("Not sent")).toBeNull();
      expect(screen.getAllByText("Which runs failed?")).toHaveLength(1);
    });

    it("a refused connection says so at once, and Send again tries anew", async () => {
      await openUnconnected();
      type("one");
      await tick();
      act(() => socket().onclose({ code: 4404 }));
      expect(screen.getByText("Not sent")).toBeInTheDocument();
      fireEvent.click(screen.getByRole("button", { name: "Send again" }));
      await tick();
      expect(sockets).toHaveLength(2);
      expect(screen.getByText("Sending…")).toBeInTheDocument();
      connected();
      receive("pong");
      expect(sent()).toEqual(["one"]);
    });

    it("Stop keeps it from going out", async () => {
      await openUnconnected();
      type("one");
      await tick();
      fireEvent.click(screen.getByTitle("Stop"));
      expect(screen.getByText("Not sent")).toBeInTheDocument();
      connected();
      receive("pong");
      expect(sent()).toEqual([]);
      expect(frames("stop")).toHaveLength(0);
    });

    it("a typed answer that is not sent gives the buttons back; a click never waits", async () => {
      await open(view);
      await ask();
      socket().readyState = MockWebSocket.CONNECTING;
      type("yes");
      await tick();
      expect(cancelButton()).toBeNull();
      fireEvent.click(screen.getByTitle("Stop"));
      expect(confirmButton()).toBeEnabled();

      fireEvent.click(confirmButton());
      expect(h.notify).toHaveBeenCalledTimes(1);
      connected();
      receive("pong");
      expect(sent()).toEqual(["Delete tickets-a"]);
      expect(confirmButton()).toBeEnabled();
    });

    it("a sign-out or a lost workspace takes it away", async () => {
      await openUnconnected();
      type("one");
      await tick();
      act(() => useFalconStore.getState().resetAll());
      connected();
      receive("pong");
      expect(sent()).toEqual([]);
    });
  },
);

it("the page and the closed sidebar have a connection each; the message goes out on one", async () => {
  render(
    <HelmetProvider>
      <MemoryRouter initialEntries={["/dashboard/falcon-ai/c1"]}>
        {VIEWS.page()}
        {VIEWS.sidebar()}
      </MemoryRouter>
    </HelmetProvider>,
  );
  await tick();
  await tick();
  expect(sockets).toHaveLength(2);
  sockets.forEach((ws) => {
    ws.readyState = MockWebSocket.CONNECTING;
  });
  type("one");
  await tick();
  sockets.forEach((ws) =>
    act(() => {
      ws.readyState = MockWebSocket.OPEN;
      ws.onopen();
      ws.onmessage({ data: JSON.stringify({ type: "pong" }) });
    }),
  );
  expect(frames("chat")).toHaveLength(1);
});

it("saved messages that load late do not take a waiting message away", async () => {
  let load;
  h.api.getConversation.mockReturnValue(
    new Promise((resolve) => {
      load = resolve;
    }),
  );
  await open();
  socket().readyState = MockWebSocket.CONNECTING;
  type("one more thing");
  await tick();
  await act(async () => load({ result: { messages: ASKED } }));
  expect(screen.getByText("Delete tickets-a")).toBeInTheDocument();
  expect(screen.getByText("one more thing")).toBeInTheDocument();
  expect(screen.getByText("Sending…")).toBeInTheDocument();
  act(() => {
    socket().readyState = MockWebSocket.OPEN;
    socket().onopen();
  });
  receive("pong");
  receive("text_delta", { message_id: "a9", delta: "Here it is." });
  expect(screen.getByText("Here it is.")).toBeInTheDocument();
});

describe("the server stops in the middle of a reply", () => {
  const STOPPED =
    "The server stopped while it was working on this reply. Any text shown is partial.";
  const status = (stream_status) =>
    h.api.checkStreamStatus.mockResolvedValue({ result: { stream_status } });
  // What the server plays again to a page that was loaded anew.
  const replay = (stream_status) => {
    receive("reconnect_status", { status: stream_status });
    receive("text_delta", { message_id: "a1", delta: "I looked at " });
    receive("text_delta", { message_id: "a1", delta: "two datasets." });
    receive("tool_call_start", {
      message_id: "a1",
      call_id: "t1",
      tool_name: "list_datasets",
    });
    receive("text_delta", { message_id: "a1", delta: "Next I will" });
  };
  const expectStopped = () => {
    const parts = ["I looked at two datasets.", "Next I will", STOPPED].map(
      (text) => screen.getByText(text),
    );
    parts.slice(1).forEach((part, i) => {
      expect(parts[i].compareDocumentPosition(part)).toBe(
        Node.DOCUMENT_POSITION_FOLLOWING,
      );
    });
    const { messages } = useFalconStore.getState();
    expect(messages.map((m) => m.id)).toEqual(["u1", "a1"]);
    expect(messages[1].tool_calls).toHaveLength(1);
    expect(box()).toBeEnabled();
    expect(screen.queryByTitle("Stop")).toBeNull();
  };

  // "running" until the server notices, "cancelled" from then on.
  it.each(["running", "cancelled"])(
    "a reload while the reply is %s shows its text and the error, once",
    async (stream_status) => {
      saved(ASKED.slice(0, 1), null);
      status(stream_status);
      await open();
      act(() => socket().onopen());
      expect(frames("reconnect").length).toBeGreaterThan(0);
      replay(stream_status);
      // As it comes, and not only once it is over.
      expect(screen.getByText("Next I will")).toBeInTheDocument();
      receive("error", { message_id: "a1", error: STOPPED });
      receive("error", { message_id: "a1", error: STOPPED });
      await tick();
      expectStopped();

      // Loading the saved messages again does not take it away.
      act(() => useFalconStore.getState().setMessages(ASKED.slice(0, 1), null));
      expectStopped();

      type("Go on");
      expect(frames("chat")).toHaveLength(1);
    },
  );

  it("the error may come before the saved messages", async () => {
    let load;
    h.api.getConversation.mockReturnValue(
      new Promise((resolve) => {
        load = resolve;
      }),
    );
    status("running");
    await open();
    replay("running");
    receive("error", { message_id: "a1", error: STOPPED });
    await act(async () =>
      load({
        result: { messages: ASKED.slice(0, 1), open_confirmation: null },
      }),
    );
    expectStopped();
  });

  it("a reply that is on the screen gets the error and no second message", async () => {
    await open();
    type("Delete tickets-a");
    await tick();
    receive("text_delta", { message_id: "a1", delta: "I looked at " });
    await loseConnection();
    act(() => socket().onopen());
    receive("reconnect_status", { status: "cancelled" });
    receive("text_delta", { message_id: "a1", delta: "two datasets." });
    receive("error", { message_id: "a1", error: STOPPED });
    await tick();
    expect(screen.getByText("I looked at two datasets.")).toBeInTheDocument();
    expect(screen.getByText(STOPPED)).toBeInTheDocument();
    expect(useFalconStore.getState().messages).toHaveLength(2);
    expect(box()).toBeEnabled();
  });

  it("a reply that was stopped and saved is not asked for again", async () => {
    saved(ASKED, null);
    status("cancelled");
    await open();
    act(() => socket().onopen());
    expect(frames("reconnect")).toHaveLength(0);
    expect(box()).toBeEnabled();
  });

  it("a reply that goes on after a reload shows once, when it is saved", async () => {
    saved(ASKED.slice(0, 1), null);
    status("running");
    await open();
    replay("running");
    saved([ASKED[0], { id: "a1", role: "assistant", content: "All." }], null);
    receive("done", { message_id: "a1" });
    await tick();
    expect(screen.getByText("All.")).toBeInTheDocument();
    expect(screen.queryByText("Next I will")).toBeNull();
    expect(useFalconStore.getState().messages).toHaveLength(2);
  });
});

describe("other servers", () => {
  it("an older server: the question stays text, and typing answers it", async () => {
    saved(ASKED);
    await open();
    expect(screen.getByText(/Confirmation required/)).toBeInTheDocument();
    expect(cancelButton()).toBeNull();
    type("yes");
    expect(frames("chat")[0]).toEqual({
      type: "chat",
      message: "yes",
      conversation_id: "c1",
      context: expect.any(Object),
      file_ids: [],
      question_seen: "",
      turn_id: expect.any(String),
    });
    receive("text_delta", { message_id: "a2", delta: "Deleted." });
    receive("done", { message_id: "a2" });
    await tick();
    expect(screen.getByText("Deleted.")).toBeInTheDocument();
    expect(h.api.getConversation).toHaveBeenCalledTimes(1);
  });

  it("an older server behind an open question changes nothing", async () => {
    await open();
    await ask();
    saved(ASKED);
    await becomeVisible();
    expect(confirmButton()).toBeEnabled();
  });

  it("a frame that does not say what would happen leaves the text", async () => {
    await open();
    await ask({ question: { ...QUESTION, calls: [] } });
    expect(screen.getByText(/Confirmation required/)).toBeInTheDocument();
    expect(cancelButton()).toBeNull();
  });

  it("fields it does not know do no harm", async () => {
    await open();
    await ask({
      question: { ...QUESTION, expires_at: 1, calls: [{ text: LINE, x: {} }] },
    });
    expect(confirmButton()).toBeEnabled();
  });
});
