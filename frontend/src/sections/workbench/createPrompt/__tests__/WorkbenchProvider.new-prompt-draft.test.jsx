import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { BrowserRouter, Route, Routes, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render } from "@testing-library/react";
import axios from "src/utils/axios";
import { usePromptWorkbenchContext } from "../WorkbenchContext";
import WorkbenchProvider from "../WorkbenchProvider";

const mocks = vi.hoisted(() => ({
  notify: vi.fn(),
  streamUrl: "ws://test/ws/prompt-stream/",
}));
vi.mock("src/hooks/useRestrictSimulateToEnvironments", () => ({
  useRestrictSimulateToEnvironments: () => false,
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.notify }),
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/utils/logger", () => ({
  default: { error: vi.fn(), warn: vi.fn(), info: vi.fn() },
}));
vi.mock("src/sections/workbench/createPrompt/hooks/usePromptStreamUrl", () => ({
  usePromptStreamUrl: () => () => Promise.resolve(mocks.streamUrl),
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    develop: {
      runPrompt: {
        createPromptDraft: "/prompts/create-draft/",
        getPrompt: (id) => `/prompts/${id}/`,
        addDraftInPrompt: (id) => `/prompts/${id}/add-new-draft/`,
        runTemplatePrompt: (id) => `/prompts/${id}/run_template/`,
        getStatus: (id) => `/prompts/${id}/get-run-status/`,
        compareVersions: (id) => `/prompts/${id}/compare/`,
      },
    },
  },
}));

const CREATE_DRAFT = "/prompts/create-draft/";
const SAVE_TO_DRAFT = "/prompts/tmpl-1/run_template/";
const draftCreated = {
  data: {
    result: {
      root_template: "tmpl-1",
      name: "Untitled-1",
      template_version: "v1",
    },
  },
};
// What the server holds right after create-draft: the default, empty messages.
const serverLatest = {
  name: "Untitled-1",
  version: "v1",
  is_draft: true,
  prompt_config: [
    {
      messages: [
        { role: "system", content: [{ type: "text", text: "" }] },
        { role: "user", content: [{ type: "text", text: "" }] },
      ],
      configuration: { model: "server-model", tools: [] },
    },
  ],
};

function deferred() {
  let resolve;
  const promise = new Promise((yes) => {
    resolve = yes;
  });
  return { promise, resolve };
}

let context;
let navigate;
let sockets;
function Capture() {
  context = usePromptWorkbenchContext();
  navigate = useNavigate();
  return null;
}

// create-draft answers with `createDraft` (default: at once); saves succeed.
function answerPosts(createDraft = Promise.resolve(draftCreated)) {
  axios.post.mockImplementation((url) =>
    url === CREATE_DRAFT ? createDraft : Promise.resolve({ data: {} }),
  );
}
const postedUrls = () => axios.post.mock.calls.map(([url]) => url);
const userText = (payload) =>
  payload.prompt_config[0].messages.find((m) => m.role === "user").content[0]
    .text;

async function mountNewPrompt(state = null) {
  axios.get.mockResolvedValue({ data: serverLatest });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  window.history.pushState(
    { usr: state },
    "",
    "/dashboard/workbench/create/new",
  );
  // The app's router runs navigations without transitions (src/main.jsx).
  render(
    <BrowserRouter useTransitions={false}>
      <QueryClientProvider client={client}>
        <Routes>
          <Route
            path="/dashboard/workbench/create/:id"
            element={
              <WorkbenchProvider>
                <Capture />
              </WorkbenchProvider>
            }
          />
          <Route path="/dashboard/workbench/:folder" element={<div />} />
        </Routes>
      </QueryClientProvider>
    </BrowserRouter>,
  );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });
  expect(context.selectedVersions).toHaveLength(1);
  expect(context.selectedVersions[0]).toMatchObject({
    isDraft: true,
    version: "v1",
  });
}

function typeUserText(text) {
  act(() =>
    context.setPromptsByIndex(0, (previous) =>
      previous.map((message) =>
        message.role === "user"
          ? { ...message, content: [{ type: "text", text }] }
          : message,
      ),
    ),
  );
}

async function wait(ms) {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(ms);
  });
}

describe("Unit: Workbench new prompt creates its draft on the first save", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    sockets = [];
    vi.stubGlobal(
      "WebSocket",
      class {
        send = vi.fn();
        close = vi.fn();
        constructor() {
          sockets.push(this);
        }
      },
    );
  });
  afterEach(() => {
    cleanup();
    vi.clearAllTimers();
    vi.useRealTimers();
    vi.unstubAllGlobals();
  });

  it("first edit creates one draft, then autosaves the edit to that draft", async () => {
    answerPosts();
    await mountNewPrompt();
    expect(axios.post).not.toHaveBeenCalled();

    typeUserText("hello world");
    await wait(500);

    expect(postedUrls()).toEqual([CREATE_DRAFT, SAVE_TO_DRAFT]);
    const saved = axios.post.mock.calls[1][1];
    expect(userText(saved)).toBe("hello world");
    expect(saved).toMatchObject({ is_run: false, version: "v1" });
    // The draft keeps the name create-draft gave it.
    expect(saved).not.toHaveProperty("name");

    // The page now shows the draft, keeping its column (selected-versions).
    expect(window.location.pathname).toBe("/dashboard/workbench/create/tmpl-1");
    expect(context.selectedVersions).toHaveLength(1);
    expect(context.selectedVersions[0]).toMatchObject({
      isDraft: true,
      version: "v1",
    });
    expect(context.promptName).toBe("Untitled-1");

    // Loading the new draft's latest version does not replace the typed text.
    await wait(0);
    expect(context.prompts[0].prompts[1].content[0].text).toBe("hello world");
    expect(context.modelConfig[0].model).not.toBe("server-model");
  });

  it("creates the draft in the folder the prompt was started from", async () => {
    answerPosts();
    // As CreateNewPrompt hands it over.
    await mountNewPrompt({
      fromOption: "start_from_scratch",
      promptFolder: "folder-1",
    });
    // Writing selected-versions into the URL has dropped the router state.
    expect(window.history.state?.usr ?? null).toBeNull();

    typeUserText("hello");
    await wait(500);

    const [url, body] = axios.post.mock.calls[0];
    expect(url).toBe(CREATE_DRAFT);
    expect(body).toMatchObject({ prompt_folder: "folder-1" });
  });

  it("creates the draft in no folder when it was started outside one", async () => {
    answerPosts();
    await mountNewPrompt({ fromOption: "start_from_scratch" });
    typeUserText("hello");
    await wait(500);

    expect(axios.post.mock.calls[0][1]).not.toHaveProperty("prompt_folder");
  });

  it("a burst of edits during create-draft makes one draft and saves the last edit", async () => {
    const createDraft = deferred();
    answerPosts(createDraft.promise);
    await mountNewPrompt();

    typeUserText("a");
    await wait(500);
    typeUserText("ab");
    await wait(500);
    typeUserText("abc");
    await wait(500);
    expect(postedUrls()).toEqual([CREATE_DRAFT]);

    await act(async () => {
      createDraft.resolve(draftCreated);
      await vi.advanceTimersByTimeAsync(0);
    });

    const urls = postedUrls();
    expect(urls.filter((url) => url === CREATE_DRAFT)).toHaveLength(1);
    expect(urls.slice(1).length).toBeGreaterThan(0);
    expect(urls.slice(1).every((url) => url === SAVE_TO_DRAFT)).toBe(true);
    expect(userText(axios.post.mock.calls.at(-1)[1])).toBe("abc");
  });

  it("Generate with AI (setPrompts) creates the draft and saves to it", async () => {
    answerPosts();
    await mountNewPrompt();

    act(() =>
      context.setPrompts([
        {
          id: "generated",
          prompts: [
            { id: "s", role: "system", content: [{ type: "text", text: "" }] },
            {
              id: "u",
              role: "user",
              content: [{ type: "text", text: "generated prompt" }],
            },
          ],
        },
      ]),
    );
    await wait(500);

    expect(postedUrls()).toEqual([CREATE_DRAFT, SAVE_TO_DRAFT]);
    expect(userText(axios.post.mock.calls[1][1])).toBe("generated prompt");
  });

  it("leaving with no edit creates no draft", async () => {
    answerPosts();
    await mountNewPrompt();

    act(() => navigate("/dashboard/workbench/all"));
    await wait(1000);

    expect(axios.post).not.toHaveBeenCalled();
  });

  it("leaving during create-draft still saves the edit and stays on the new page", async () => {
    const createDraft = deferred();
    answerPosts(createDraft.promise);
    await mountNewPrompt();

    typeUserText("keep me");
    await wait(500);
    expect(postedUrls()).toEqual([CREATE_DRAFT]);

    act(() => navigate("/dashboard/workbench/all"));
    await act(async () => {
      createDraft.resolve(draftCreated);
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(postedUrls()).toEqual([CREATE_DRAFT, SAVE_TO_DRAFT]);
    expect(userText(axios.post.mock.calls[1][1])).toBe("keep me");
    expect(window.location.pathname).toBe("/dashboard/workbench/all");
  });

  it("Run as the first action runs the new draft, not 'new'", async () => {
    answerPosts();
    await mountNewPrompt();

    await act(async () => {
      await context.saveAndRun(0);
      await vi.advanceTimersByTimeAsync(0);
    });

    expect(postedUrls()).toEqual([CREATE_DRAFT]);
    expect(sockets).toHaveLength(1);
    sockets[0].onopen();
    const runPayload = JSON.parse(sockets[0].send.mock.calls[0][0]);
    expect(runPayload).toMatchObject({ template_id: "tmpl-1", version: "v1" });
    // Marking the column as run must not send the page back to /create/new.
    expect(window.location.pathname).toBe("/dashboard/workbench/create/tmpl-1");
    expect(context.selectedVersions).toHaveLength(1);
    expect(context.selectedVersions[0].isDraft).toBe(false);
  });
});
