import { Route, Routes } from "react-router-dom";
import {
  afterAll,
  beforeAll,
  beforeEach,
  describe,
  expect,
  it,
  vi,
} from "vitest";
import {
  act,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";
import FalconAIFullPage from "../FalconAIFullPage";
import { checkStreamStatus, getConversation } from "../hooks/useFalconAPI";
import useFalconStore from "../store/useFalconStore";

const { sendChat } = vi.hoisted(() => ({ sendChat: vi.fn() }));
vi.mock("../hooks/useFalconSocket", () => ({ default: () => ({ sendChat }) }));
vi.mock("../hooks/useFalconContext", () => ({ useFalconContext: () => ({}) }));
vi.mock("src/hooks/use-responsive", () => ({ useResponsive: () => true }));
vi.mock("../hooks/useFalconAPI", () => ({
  fetchConversations: async () => ({
    results: ["A", "B"].map((id) => ({
      id,
      title: `Chat ${id}`,
      updated_at: "2025-01-01T12:00:00Z",
    })),
  }),
  getConversation: vi.fn(),
  checkStreamStatus: vi.fn(),
  listSkills: async () => [],
  fetchConnectors: async () => [],
}));
vi.mock("../components/FalconAIHeader", () => ({ default: () => null }));
vi.mock("../components/SkillPicker", () => ({ default: () => null }));
vi.mock("../components/CustomizePanel", () => ({ default: () => null }));
vi.mock("../components/ContextSelector", () => ({ default: () => null }));
vi.mock("../components/SlashCommandPicker", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const basePath = "/dashboard/falcon-ai";
const history = (content) => ({
  result: { messages: [{ id: content, role: "assistant", content }] },
});
const status = (stream_status) => ({ result: { stream_status } });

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

function openPage(id) {
  renderWithRouter(
    <Routes>
      <Route
        path={`${basePath}/:conversationId?`}
        element={<FalconAIFullPage />}
      />
    </Routes>,
    { route: id ? `${basePath}/${id}` : basePath },
  );
}

async function select(id) {
  fireEvent.click(await screen.findByText(`Chat ${id}`));
}

const originalScrollTo = Element.prototype.scrollTo;
beforeAll(() => {
  Element.prototype.scrollTo = vi.fn();
});
afterAll(() => {
  if (originalScrollTo) Element.prototype.scrollTo = originalScrollTo;
  else delete Element.prototype.scrollTo;
});

beforeEach(() => {
  useFalconStore.getState().resetAll();
  getConversation.mockReset();
  checkStreamStatus.mockReset().mockResolvedValue(status("done"));
  sendChat.mockClear();
});

describe("Falcon conversation selection", () => {
  it("keeps the visible answer, URL and follow-up in the selected chat", async () => {
    const finishA = deferNext(getConversation);
    const finishB = deferNext(getConversation);
    openPage();
    await select("A");
    await select("B");
    await finishB(history("Answer B"));
    await finishA(history("Answer A"));

    expect(window.location.pathname).toBe(`${basePath}/B`);
    expect(screen.getByText("Answer B")).toBeInTheDocument();
    expect(screen.queryByText("Answer A")).not.toBeInTheDocument();
    fireEvent.change(screen.getByPlaceholderText("Ask a follow-up..."), {
      target: { value: "Explain that answer" },
    });
    fireEvent.click(screen.getByTitle("Send"));
    expect(sendChat).toHaveBeenCalledWith(
      "Explain that answer",
      "B",
      {},
      [],
      [],
      expect.any(String),
    );
  });

  it("keeps the selected composer's status when an earlier status arrives", async () => {
    getConversation.mockImplementation(async (id) => history(`Answer ${id}`));
    const finishStatusA = deferNext(checkStreamStatus);
    openPage();
    await select("A");
    await waitFor(() => expect(checkStreamStatus).toHaveBeenCalledWith("A"));
    await select("B");
    await waitFor(() => expect(checkStreamStatus).toHaveBeenCalledWith("B"));
    await finishStatusA(status("running"));

    expect(screen.getByPlaceholderText("Ask a follow-up...")).toBeEnabled();
    expect(screen.queryByTitle("Stop")).not.toBeInTheDocument();
  });

  it("an open question comes back with its own chat only", async () => {
    getConversation.mockImplementation(async (id) => ({
      result: {
        ...history(`Answer ${id}`).result,
        open_confirmation:
          id === "A"
            ? { question_id: "q", calls: [{ text: "Send the email" }] }
            : null,
      },
    }));
    openPage();
    const confirm = () => screen.queryByRole("button", { name: "Confirm" });
    await select("A");
    await waitFor(() => expect(confirm()).toBeEnabled());
    await select("B");
    expect(await screen.findByText("Answer B")).toBeInTheDocument();
    expect(confirm()).toBeNull();
    await select("A");
    await waitFor(() => expect(confirm()).toBeEnabled());
  });

  it.each(["URL", "list"])(
    "keeps the latest A history after opening A from the %s, then B, then A",
    async (source) => {
      const finishFirstA = deferNext(getConversation);
      getConversation.mockResolvedValueOnce(history("Answer B"));
      getConversation.mockResolvedValueOnce(history("Latest A"));
      openPage(source === "URL" ? "A" : null);
      if (source === "list") await select("A");
      await select("B");
      await select("A");
      expect(await screen.findByText("Latest A")).toBeInTheDocument();
      await finishFirstA(history("Earlier A"));

      expect(window.location.pathname).toBe(`${basePath}/A`);
      expect(screen.getByText("Latest A")).toBeInTheDocument();
      expect(screen.queryByText("Earlier A")).not.toBeInTheDocument();
    },
  );
});
