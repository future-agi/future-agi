import React, { useRef, useState } from "react";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import axios from "src/utils/axios";
import CreateNewPrompt from "src/sections/workbench-v2/components/CreateNewPrompt";
import WorkbenchLandingPage from "../../WorkbenchLandingPage";
import ShowPromptsComponents from "../../workbenchDetailView/ShowPromptsComponents";
import PromptSection from "../Playground/PromptSection";
import { usePromptWorkbenchContext } from "../WorkbenchContext";
import WorkbenchProvider from "../WorkbenchProvider";

const mocks = vi.hoisted(() => ({
  role: "Owner",
  runPromptOverSocket: vi.fn(),
  streamUrl: vi.fn(),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: mocks.role }),
}));
vi.mock("src/hooks/useRestrictSimulateToEnvironments", () => ({
  useRestrictSimulateToEnvironments: () => false,
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: vi.fn(),
}));
vi.mock("src/sections/workbench/createPrompt/hooks/usePromptStreamUrl", () => ({
  usePromptStreamUrl: () => mocks.streamUrl,
}));
vi.mock(
  "src/sections/workbench/createPrompt/common",
  async (importOriginal) => ({
    ...(await importOriginal()),
    runPromptOverSocket: mocks.runPromptOverSocket,
  }),
);
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    develop: {
      runPrompt: {
        createPromptDraft: "/prompts/create-draft/",
        getPrompt: (id) => `/prompts/${id}/`,
        runTemplatePrompt: (id) => `/prompts/${id}/run_template/`,
      },
    },
  },
}));
// The editor's text box and model picker are not part of this.
vi.mock("src/components/PromptCards/PromptCard", () => ({
  default: ({ role, onImprovePrompt }) => (
    <div>
      message of {role}
      <button type="button" onClick={onImprovePrompt}>
        improve {role}
      </button>
    </div>
  ),
}));
vi.mock("../Playground/ModelContainer", () => ({ default: () => null }));

// The answers of the server, as POST create-draft/ and GET <id>/ give them.
const TEMPLATE = "0c5d1bdc-764d-48a3-abc0-d8fe091b1c40";
const messages = [
  { role: "system", content: [{ type: "text", text: "" }] },
  { role: "user", content: [{ type: "text", text: "" }] },
];
const draftCreated = {
  status: true,
  result: {
    id: TEMPLATE,
    template_version: "v1",
    output: null,
    prompt_config_snapshot: { messages },
    template_name: "Untitled-2",
    original_template: TEMPLATE,
    variable_names: {},
    is_default: false,
    is_draft: true,
    name: "Untitled-2",
    root_template: TEMPLATE,
  },
};
const savedDraft = {
  id: TEMPLATE,
  name: "Untitled-2",
  variable_names: {},
  prompt_folder: null,
  placeholders: {},
  last_saved: "2026-12-24T18:30:56.788089Z",
  prompt_config: [{ messages }],
  version: "v1",
  output: [],
  is_draft: true,
  metadata: {},
  error_message: null,
};

function Editor() {
  const { prompts, setPromptsByIndex } = usePromptWorkbenchContext();
  const [playground, setPlayground] = useState(true);
  return (
    <>
      <button type="button" onClick={() => setPlayground((shown) => !shown)}>
        switch tab
      </button>
      {playground && (
        <PromptSection
          index={0}
          prompts={prompts[0]?.prompts || []}
          setPrompts={(value) => setPromptsByIndex(0, value)}
          modelConfig={{}}
          setModelConfig={() => {}}
        />
      )}
    </>
  );
}

function CreateMenu() {
  const anchor = useRef(null);
  return (
    <div ref={anchor}>
      <ShowPromptsComponents ref={anchor} open onClose={() => {}} id="menu" />
    </div>
  );
}

const START = "/dashboard/workbench/all";
const show = (start) =>
  render(
    <Routes>
      <Route path="/dashboard/workbench/:folder" element={start} />
      <Route
        path="/dashboard/workbench/create/:id"
        element={
          <WorkbenchProvider>
            <Editor />
          </WorkbenchProvider>
        }
      />
    </Routes>,
  );

const GENERATE = "Generate a prompt";
const IMPROVE = "Improve a prompt";
const generateHelp =
  "You can generate a prompt template by sharing basic details about your task.";
const windowsOpen = () => ({
  [GENERATE]: Boolean(screen.queryByText(generateHelp)),
  [IMPROVE]: Boolean(screen.queryByText(IMPROVE)),
});
const NONE = { [GENERATE]: false, [IMPROVE]: false };

const CreateDialog = () => <CreateNewPrompt open onClose={() => {}} />;
const ways = [
  ["Generate a Prompt", "start page", WorkbenchLandingPage, GENERATE],
  ["Improve an Existing Prompt", "start page", WorkbenchLandingPage, IMPROVE],
  ["Generate a prompt", "create menu", CreateMenu, GENERATE],
  ["Improve an existing prompt", "create menu", CreateMenu, IMPROVE],
  ["Generate with AI", "create dialog", CreateDialog, GENERATE],
  ["Improve an existing prompt", "create dialog", CreateDialog, IMPROVE],
];

describe("Prompts start page: Generate and Improve open the editor's window", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mocks.role = "Owner";
    axios.post.mockResolvedValue({ data: draftCreated });
    axios.get.mockResolvedValue({ data: savedDraft });
    window.history.replaceState(null, "", START);
  });
  afterEach(cleanup);

  it.each(ways)("%s (%s)", async (label, _where, Start, wanted) => {
    show(<Start />);
    fireEvent.click(screen.getByText(label));

    await waitFor(() =>
      expect(windowsOpen()).toEqual({ ...NONE, [wanted]: true }),
    );
    expect(window.location.pathname).toMatch(
      /^\/dashboard\/workbench\/create\//,
    );
    if (wanted === IMPROVE)
      expect(screen.getByLabelText(/Prompt to improve/)).toHaveValue("");
    // Nothing runs before the button in the window is pressed.
    expect(mocks.streamUrl).not.toHaveBeenCalled();
    expect(mocks.runPromptOverSocket).not.toHaveBeenCalled();

    // The wish is used once: gone with a switch of tabs and with a reload.
    await waitFor(() =>
      expect(window.history.state?.usr?.fromOption).toBeUndefined(),
    );
    fireEvent.click(screen.getByText("switch tab"));
    await waitFor(() => expect(windowsOpen()).toEqual(NONE));
    fireEvent.click(screen.getByText("switch tab"));
    await screen.findByText("message of user");
    expect(windowsOpen()).toEqual(NONE);

    cleanup();
    show(<Start />);
    await screen.findByText("message of user");
    expect(windowsOpen()).toEqual(NONE);
  });

  it("the cards make one draft, like writing from scratch", async () => {
    let answer;
    axios.post.mockReturnValue(
      new Promise((resolve) => {
        answer = resolve;
      }),
    );
    show(<WorkbenchLandingPage />);
    fireEvent.click(screen.getByText("Improve an Existing Prompt"));
    await waitFor(() =>
      screen
        .getAllByRole("button")
        .forEach((button) => expect(button).toBeDisabled()),
    );
    fireEvent.click(screen.getByText("Generate a Prompt"));
    answer({ data: draftCreated });
    await screen.findByText(IMPROVE);

    expect(axios.post.mock.calls).toEqual([
      ["/prompts/create-draft/", { name: "", prompt_config: [{ messages }] }],
    ]);
    expect(window.location.pathname).toBe(
      `/dashboard/workbench/create/${TEMPLATE}`,
    );
  });

  // The drawer keeps its content while it slides out.
  it.each([
    ["with text", "Answer politely.", "Describe your task...", false],
    ["without text", "", "Say what should be better...", true],
  ])(
    "Cancel on a message %s leaves the closing window as it was",
    async (_message, text, placeholder, asks) => {
      const user = { role: "user", content: [{ type: "text", text }] };
      axios.get.mockResolvedValue({
        data: {
          ...savedDraft,
          prompt_config: [{ messages: [messages[0], user] }],
        },
      });
      window.history.replaceState(
        null,
        "",
        `/dashboard/workbench/create/${TEMPLATE}`,
      );
      show(<div />);
      fireEvent.click(await screen.findByText("improve user"));
      const shown = () => ({
        wish: Boolean(screen.queryByPlaceholderText(placeholder)),
        asks: Boolean(screen.queryByLabelText(/Prompt to improve/)),
      });
      await waitFor(() => expect(shown()).toEqual({ wish: true, asks }));

      fireEvent.click(screen.getByText("Cancel"));
      expect(shown()).toEqual({ wish: true, asks });
      await waitFor(() => expect(windowsOpen()).toEqual(NONE));
    },
  );

  it("Write a prompt from scratch opens no window", async () => {
    show(<CreateMenu />);
    fireEvent.click(screen.getByText("Write a prompt from scratch"));
    await screen.findByText("message of user");
    expect(windowsOpen()).toEqual(NONE);
  });

  it("a viewer can start nothing, and gets no window by an address", async () => {
    mocks.role = "Viewer";
    show(<WorkbenchLandingPage />);
    fireEvent.click(screen.getByText("Generate a Prompt"));
    fireEvent.click(screen.getByText("Write a prompt from scratch"));
    cleanup();
    show(<CreateMenu />);
    fireEvent.click(screen.getByText("Improve an existing prompt"));
    fireEvent.click(screen.getByText("Write a prompt from scratch"));
    cleanup();
    await new Promise((resolve) => setTimeout(resolve, 0));
    expect(axios.post).not.toHaveBeenCalled();

    window.history.replaceState(
      { usr: { fromOption: "gen_ai" }, key: "k", idx: 0 },
      "",
      `/dashboard/workbench/create/${TEMPLATE}`,
    );
    show(<div />);
    await screen.findByText("message of user");
    expect(windowsOpen()).toEqual(NONE);
  });
});
