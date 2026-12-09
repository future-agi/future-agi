// Run waits for the column's pending saves. The run then saves the editor
// once more and gets its stream address before it opens the socket. A save
// that fails holds the run back: the run does not start, Run shows the save
// error, and the next Run saves again.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
} from "src/utils/test-utils";
import axios from "src/utils/axios";
import { usePromptWorkbenchContext } from "../WorkbenchContext";
import WorkbenchProvider from "../WorkbenchProvider";
import SingleResult from "../Playground/OutputSection/SingleResult";
import PromptActions from "../promptActions/PromptActions";

const mocks = vi.hoisted(() => ({
  notify: vi.fn(),
  streamUrl: "ws://test/ws/prompt-stream/",
}));
vi.mock("src/hooks/useRestrictSimulateToEnvironments", () => ({
  useRestrictSimulateToEnvironments: () => false,
}));
vi.mock("src/components/snackbar", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: mocks.notify,
  useSnackbar: () => ({ enqueueSnackbar: mocks.notify }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    role: "Owner",
    user: { organization_role: "Owner" },
  }),
}));
vi.mock("../hooks/use-prompt-versions", () => ({
  usePromptVersions: () => ({ versions: [], refetch: vi.fn() }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("../VersionHistory/LabelDropdown/LabelSelectPopover", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/develop-detail/Common/SingleImageViewer/SingleImageContext",
  () => ({ useSingleImageViewContext: () => ({ setImageUrl: vi.fn() }) }),
);
vi.mock("src/sections/common/RunSources/RunOnRowsButton", () => ({
  default: () => null,
}));
vi.mock("src/utils/logger", () => ({
  default: { error: vi.fn(), warn: vi.fn(), info: vi.fn() },
}));
vi.mock("src/sections/workbench/createPrompt/hooks/usePromptStreamUrl", () => ({
  // Each run asks for its stream address just before it opens the socket.
  usePromptStreamUrl: () => async () => {
    if (!mocks.streamUrl) throw new Error("No prompt stream address");
    return mocks.streamUrl;
  },
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    develop: {
      runPrompt: {
        getPrompt: (id) => `/prompts/${id}/`,
        addDraftInPrompt: (id) => `/prompts/${id}/add-new-draft/`,
        runTemplatePrompt: (id) => `/prompts/${id}/run_template/`,
        getStatus: (id) => `/prompts/${id}/get-run-status/`,
        compareVersions: (id) => `/prompts/${id}/compare/`,
      },
    },
  },
}));

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
}

const config = {
  messages: [{ role: "user", content: [{ type: "text", text: "hello" }] }],
  configuration: { model: "original", tools: [], output_format: "string" },
};
const savedVersion = (version, isDraft) => ({
  template_version: version,
  is_draft: isDraft,
  prompt_config_snapshot: config,
  output: ["previous output"],
});
let context;
let navigate;
let sockets;
function Capture() {
  context = usePromptWorkbenchContext();
  navigate = useNavigate();
  return null;
}
async function mount(isDraft = true, caller = null) {
  axios.get.mockResolvedValue({
    data: {
      name: "Prompt",
      version: "v1",
      is_draft: isDraft,
      prompt_config: [config],
      output: ["previous output"],
    },
  });
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const view = renderWithRouter(
    <QueryClientProvider client={client}>
      <Routes>
        <Route
          path="/dashboard/workbench/create/:id"
          element={
            <WorkbenchProvider>
              <Capture />
              {caller}
            </WorkbenchProvider>
          }
        />
      </Routes>
    </QueryClientProvider>,
    { route: "/dashboard/workbench/create/prompt-1" },
  );
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });
  expect(context.modelConfig[0].model).toBe("original");
  return view;
}
function editModel(model, index = 0) {
  act(() =>
    context.setModelConfigByIndex(index, (previous) => ({
      ...previous,
      model,
    })),
  );
}
async function startRun(index) {
  let run;
  await act(async () => {
    run = context.saveAndRun(index);
  });
  return { run };
}
// Lets a dispatched run save the editor and open its socket.
async function settle() {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0);
  });
}
async function sentVersions() {
  await settle();
  sockets.forEach((socket) => socket.onopen());
  return sockets.map(
    (socket) => JSON.parse(socket.send.mock.calls[0][0]).version,
  );
}
const savedModels = () =>
  axios.post.mock.calls.map(
    ([, payload]) => payload.prompt_config[0].configuration.model,
  );

describe("Unit: Workbench save-before-run", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.clearAllMocks();
    axios.post.mockReset();
    axios.post.mockResolvedValue({});
    mocks.streamUrl = "ws://test/ws/prompt-stream/";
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

  it.each([0, undefined])(
    "flushes the click-time model before constructing a socket (index %s)",
    async (index) => {
      await mount();
      const save = deferred();
      axios.post.mockReturnValue(save.promise);
      // The debounce captures mutateAsync before this edit renders. Real TanStack
      // must use its observer's updated mutationFn, not the original model closure.
      editModel("selected");
      const { run } = await startRun(index);
      expect(axios.post).toHaveBeenCalledTimes(1);
      expect(axios.post.mock.calls[0][1]).toMatchObject({
        version: "v1",
        is_run: false,
        prompt_config: [{ configuration: { model: "selected" } }],
      });
      expect(sockets).toHaveLength(0);
      expect(context.promptGeneratingStatus).toEqual([true]);
      await act(async () => {
        save.resolve({});
        await run;
      });
      expect(await sentVersions()).toEqual(["v1"]);
      expect(context.selectedVersions[0].isDraft).toBe(false);
      // The run saves the same editor once more before it opens its stream.
      expect(axios.post).toHaveBeenCalledTimes(2);
      expect(axios.post.mock.calls[1][1]).toMatchObject({
        version: "v1",
        is_run: false,
        prompt_config: [{ configuration: { model: "selected" } }],
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(500);
      });
      expect(axios.post).toHaveBeenCalledTimes(2);
    },
  );

  it("awaits a save whose debounce timer already fired", async () => {
    await mount();
    const save = deferred();
    axios.post.mockReturnValue(save.promise);
    editModel("selected");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    const { run } = await startRun(0);
    expect(sockets).toHaveLength(0);
    expect(axios.post).toHaveBeenCalledTimes(1);
    await act(async () => {
      save.resolve({});
      await run;
    });
    expect(await sentVersions()).toEqual(["v1"]);
  });

  function deferDraftCreation() {
    const draft = deferred();
    axios.post.mockImplementation((url) =>
      String(url).endsWith("/add-new-draft/")
        ? draft.promise
        : Promise.resolve({}),
    );
    return draft;
  }

  async function waitOnSlowDraft() {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(4500);
    });
    expect(axios.post).toHaveBeenCalledWith(
      "/prompts/prompt-1/add-new-draft/",
      expect.any(Object),
    );
    expect(sockets).toHaveLength(0);
  }

  async function finishDraft(draft) {
    await act(async () => {
      draft.resolve({
        data: { result: [{ template_version: "v2", is_draft: true }] },
      });
    });
    expect(await sentVersions()).toEqual(["v2"]);
  }

  it("waits for a new draft before the header run starts", async () => {
    await mount(false, <PromptActions />);
    const draft = deferDraftCreation();
    const run = screen.getByTestId("run-prompt");
    expect(run).toBeEnabled();
    // The editor and Run can dispatch before the header has rendered the
    // draft request's pending state.
    act(() => {
      context.setModelConfigByIndex(0, (previous) => ({
        ...previous,
        model: "selected",
      }));
      fireEvent.click(run);
    });
    await waitOnSlowDraft();
    await finishDraft(draft);
  });

  it("waits for a new draft before the output rerun starts", async () => {
    await mount(
      false,
      <SingleResult
        result={{
          outputFormat: "string",
          text: "previous output",
          metadata: {
            steps: [{ kind: "final", content: "previous output" }],
            tools: ["lookup"],
            toolChoice: "auto",
          },
        }}
      />,
    );
    const draft = deferDraftCreation();
    // No header is mounted, so after four seconds SingleResult calls the
    // provider directly instead of clicking the header Run button.
    fireEvent.click(screen.getByRole("button", { name: "Set Required" }));
    await waitOnSlowDraft();
    expect(context.promptGeneratingStatus).toEqual([true]);
    await finishDraft(draft);
  });

  it("does not run when creating the draft fails", async () => {
    await mount(false);
    const draft = deferDraftCreation();
    editModel("selected");
    const { run } = await startRun();
    await waitOnSlowDraft();
    await act(async () => {
      draft.reject(new Error("Draft unavailable"));
    });
    await run;
    expect(sockets).toHaveLength(0);
    expect(axios.post).toHaveBeenCalledTimes(1);
    expect(context.promptGeneratingStatus).toEqual([false]);
    expect(context.selectedVersions[0]).toMatchObject({
      version: "v1",
      isDraft: false,
    });
    expect(mocks.notify).toHaveBeenCalledWith("Draft unavailable", {
      variant: "error",
    });
  });

  it("waits for the newly added compare column to have a version", async () => {
    await mount(false);
    const draft = deferDraftCreation();
    act(() => {
      void context.addToCompare();
    });
    await startRun();
    await waitOnSlowDraft();
    await act(async () => {
      draft.resolve({
        data: { result: [{ template_version: "v2", is_draft: true }] },
      });
    });
    expect(await sentVersions()).toEqual(["v1", "v2"]);
  });

  it("keeps a pending draft with its column when the preceding column is removed", async () => {
    await mount(false);
    act(() => context.applyCompare([savedVersion("v2", false)]));
    const draft = deferDraftCreation();
    editModel("edited", 1);
    const { run } = await startRun(1);
    const originalRunFinished = vi.fn();
    void run.then(originalRunFinished);
    await waitOnSlowDraft();

    act(() => context.removeFromCompare(0));
    act(() => context.applyCompare([savedVersion("v4", false)]));
    expect(context.selectedVersions.map(({ version }) => version)).toEqual([
      null,
      "v4",
    ]);

    // The new column has a version and can run independently of the draft.
    await startRun(1);
    expect(await sentVersions()).toEqual(["v4"]);

    await act(async () => {
      draft.resolve({
        data: { result: [{ template_version: "v3", is_draft: true }] },
      });
    });
    expect(originalRunFinished).toHaveBeenCalledOnce();
    expect(context.selectedVersions.map(({ version }) => version)).toEqual([
      "v3",
      "v4",
    ]);
    expect(context.promptGeneratingStatus).toEqual([false, true]);
    expect(sockets).toHaveLength(1);

    await startRun(0);
    expect(await sentVersions()).toEqual(["v4", "v3"]);
  });

  it("drops a pending draft when History replaces its column", async () => {
    await mount(false);
    act(() => context.applyCompare([savedVersion("v2", false)]));
    const draft = deferDraftCreation();
    editModel("edited", 1);
    const { run } = await startRun(1);
    const originalRunFinished = vi.fn();
    void run.then(originalRunFinished);
    await waitOnSlowDraft();

    act(() => context.applyCompare([savedVersion("v4", false)]));
    await settle();
    expect(originalRunFinished).toHaveBeenCalledOnce();
    expect(context.promptGeneratingStatus).toEqual([false, false]);
    expect(sockets).toHaveLength(0);
    await startRun(1);
    expect(await sentVersions()).toEqual(["v4"]);

    await act(async () => {
      draft.resolve({
        data: { result: [{ template_version: "v3", is_draft: true }] },
      });
    });
    expect(context.selectedVersions.map(({ version }) => version)).toEqual([
      "v1",
      "v4",
    ]);
    expect(context.promptGeneratingStatus).toEqual([false, true]);
    expect(sockets).toHaveLength(1);
  });

  it("serializes an older in-flight save before the final model save", async () => {
    await mount();
    const first = deferred();
    const last = deferred();
    axios.post
      .mockReturnValueOnce(first.promise)
      .mockReturnValueOnce(last.promise);
    editModel("A");
    await act(async () => {
      await vi.advanceTimersByTimeAsync(500);
    });
    editModel("B");
    const { run } = await startRun();
    expect(axios.post).toHaveBeenCalledTimes(1);
    expect(sockets).toHaveLength(0);
    await act(async () => {
      first.resolve({});
    });
    expect(
      axios.post.mock.calls.map(
        ([, payload]) => payload.prompt_config[0].configuration.model,
      ),
    ).toEqual(["A", "B"]);
    expect(sockets).toHaveLength(0);
    await act(async () => {
      last.resolve({});
      await run;
    });
    expect(await sentVersions()).toEqual(["v1"]);
  });

  it.each([true, false])(
    "fails closed on save rejection (socket available: %s)",
    async (hasSocket) => {
      await mount();
      mocks.streamUrl = hasSocket ? "ws://test/ws/prompt-stream/" : null;
      const save = deferred();
      axios.post.mockReturnValue(save.promise);
      editModel("selected");
      const { run } = await startRun(0);
      await act(async () => {
        save.reject(new Error("Save unavailable"));
        await run;
      });
      await settle();
      expect(sockets).toHaveLength(0);
      expect(axios.post).toHaveBeenCalledTimes(1);
      expect(axios.post.mock.calls[0][1].is_run).toBe(false);
      expect(context.promptGeneratingStatus).toEqual([false]);
      expect(context.selectedVersions[0].isDraft).toBe(true);
      expect(context.results[0].output[0].text).toBe("previous output");
      expect(mocks.notify).toHaveBeenCalledWith("Save unavailable", {
        variant: "error",
      });
    },
  );

  it("retries a failed save on the next Run, then dispatches", async () => {
    await mount();
    axios.post.mockRejectedValueOnce(new Error("Save unavailable"));
    editModel("selected");
    await act(async () => {
      await context.saveAndRun(0);
    });
    await settle();
    expect(sockets).toHaveLength(0);
    expect(mocks.notify).toHaveBeenCalledWith("Save unavailable", {
      variant: "error",
    });
    axios.post.mockResolvedValueOnce({});
    await act(async () => {
      await context.saveAndRun(0);
    });
    expect(await sentVersions()).toEqual(["v1"]);
    // The retried save, then the run's own save of the editor: a Run of a
    // draft saves twice on this line, so three posts in all.
    expect(axios.post).toHaveBeenCalledTimes(3);
    axios.post.mock.calls.slice(1).forEach(([, payload]) =>
      expect(payload).toMatchObject({
        is_run: false,
        prompt_config: [{ configuration: { model: "selected" } }],
      }),
    );
  });

  it("drops a failed autosave once its column holds a committed version", async () => {
    await mount();
    axios.post.mockRejectedValueOnce(new Error("Save unavailable"));
    editModel("selected");
    await act(async () => {
      await context.saveAndRun(0);
    });
    await settle();
    // Restoring a committed version from history replaces the draft column.
    act(() =>
      context.setSelectedVersionByIndex(0, (previous) => ({
        ...previous,
        isDraft: false,
      })),
    );
    await act(async () => {
      await context.saveAndRun(0);
    });
    expect(axios.post).toHaveBeenCalledTimes(1);
    expect(await sentVersions()).toEqual(["v1"]);
  });

  it("Stop during the save wait cancels the pending run", async () => {
    await mount();
    const save = deferred();
    axios.post.mockReturnValue(save.promise);
    editModel("selected");
    const { run } = await startRun(0);
    // Both Stop Generating buttons close the column's run and compare sockets.
    act(() => {
      context.closeSocketByIndex("compare-0");
      context.closeSocketByIndex("run-0");
    });
    await act(async () => {
      save.resolve({});
      await run;
    });
    await settle();
    expect(sockets).toHaveLength(0);
  });

  it("saves an edit typed during the save wait before dispatching", async () => {
    await mount();
    const first = deferred();
    axios.post.mockReturnValueOnce(first.promise).mockResolvedValueOnce({});
    editModel("selected");
    const { run } = await startRun(0);
    editModel("edited-during-wait");
    await act(async () => {
      first.resolve({});
      await run;
    });
    expect(await sentVersions()).toEqual(["v1"]);
    // Then the run's own save of the same editor.
    expect(savedModels()).toEqual([
      "selected",
      "edited-during-wait",
      "edited-during-wait",
    ]);
  });

  it("keeps flushing edits typed during each save until none is left", async () => {
    await mount();
    const saves = Array.from({ length: 7 }, deferred);
    axios.post.mockImplementation(
      () =>
        saves[axios.post.mock.calls.length - 1]?.promise ?? Promise.resolve({}),
    );
    editModel("edit-0");
    const { run } = await startRun(0);
    for (let edit = 1; edit < saves.length; edit += 1) {
      editModel(`edit-${edit}`);
      await act(async () => {
        saves[edit - 1].resolve({});
      });
    }
    expect(sockets).toHaveLength(0);
    await act(async () => {
      saves[saves.length - 1].resolve({});
      await run;
    });
    expect(await sentVersions()).toEqual(["v1"]);
    // Every edit was saved in turn; the last save is the run's own.
    expect(savedModels()).toEqual([
      ...saves.map((_, edit) => `edit-${edit}`),
      `edit-${saves.length - 1}`,
    ]);
  });

  it("Stop on one column during Run all clears every column's spinner", async () => {
    await mount();
    act(() => context.applyCompare([savedVersion("v2", true)]));
    const save = deferred();
    axios.post.mockReturnValue(save.promise);
    editModel("selected", 0);
    const { run } = await startRun();
    expect(context.promptGeneratingStatus).toEqual([true, true]);
    act(() => context.closeSocketByIndex("compare-0"));
    await act(async () => {
      save.resolve({});
      await run;
    });
    await settle();
    expect(sockets).toHaveLength(0);
    expect(context.promptGeneratingStatus).toEqual([false, false]);
  });

  it("Run, Stop, Run during one save dispatches once and keeps the spinner", async () => {
    await mount();
    const save = deferred();
    axios.post.mockReturnValue(save.promise);
    editModel("selected");
    const { run: stopped } = await startRun(0);
    act(() => {
      context.closeSocketByIndex("compare-0");
      context.closeSocketByIndex("run-0");
    });
    const { run: rerun } = await startRun(0);
    await act(async () => {
      save.resolve({});
      await Promise.all([stopped, rerun]);
    });
    expect(await sentVersions()).toEqual(["v1"]);
    expect(context.promptGeneratingStatus).toEqual([true]);
  });

  it("a column Run after Stop on Run all dispatches only that column", async () => {
    await mount();
    act(() => context.applyCompare([savedVersion("v2", true)]));
    const save = deferred();
    axios.post.mockReturnValue(save.promise);
    editModel("selected", 0);
    const { run: all } = await startRun();
    act(() => {
      [0, 1].forEach((column) => {
        context.closeSocketByIndex(`compare-${column}`);
        context.closeSocketByIndex(`run-${column}`);
      });
    });
    const { run: single } = await startRun(0);
    await act(async () => {
      save.resolve({});
      await Promise.all([all, single]);
    });
    expect(await sentVersions()).toEqual(["v1"]);
    expect(context.promptGeneratingStatus).toEqual([true, false]);
  });

  it("does not run a column that moved during the save wait", async () => {
    await mount();
    act(() => context.applyCompare([savedVersion("v2", true)]));
    const save = deferred();
    axios.post.mockReturnValue(save.promise);
    editModel("selected", 1);
    const { run } = await startRun(1);
    act(() => context.removeFromCompare(0));
    await act(async () => {
      save.resolve({});
      await run;
    });
    await settle();
    expect(sockets).toHaveLength(0);
    expect(context.selectedVersions.map(({ version }) => version)).toEqual([
      "v2",
    ]);
    expect(context.promptGeneratingStatus).toEqual([false]);
    expect(mocks.notify).toHaveBeenCalledWith(
      "The prompt changed while saving. Run it again.",
      { variant: "info" },
    );
  });

  it("does not Run all after a sibling column changed version during the save", async () => {
    await mount();
    act(() => context.applyCompare([savedVersion("v2", false)]));
    const save = deferred();
    const addDraft = deferred();
    axios.post.mockImplementation((url) =>
      url.endsWith("/add-new-draft/") ? addDraft.promise : save.promise,
    );
    editModel("selected", 0);
    const { run } = await startRun();
    // Editing the committed sibling starts a new draft; its version is null
    // until the draft is created.
    editModel("edited", 1);
    expect(context.selectedVersions[1]).toMatchObject({
      isDraft: true,
      version: null,
    });
    await act(async () => {
      save.resolve({});
      await run;
    });
    expect(sockets).toHaveLength(0);
    expect(context.promptGeneratingStatus).toEqual([false, false]);
    expect(mocks.notify).toHaveBeenCalledWith(
      "The prompt changed while saving. Run it again.",
      { variant: "info" },
    );
  });

  it("toasts a rate-limited save that the app handler leaves silent", async () => {
    await mount();
    const error = Object.assign(new Error("Rate limit reached"), {
      result: { detail: "Too many requests" },
      statusCode: 429,
    });
    axios.post.mockRejectedValueOnce(error);
    editModel("selected");
    await act(async () => {
      await context.saveAndRun(0);
    });
    await settle();
    expect(sockets).toHaveLength(0);
    expect(mocks.notify).toHaveBeenCalledWith("Rate limit reached", {
      variant: "error",
    });
  });

  it("leaves HTTP error toasts to the app's mutation handler", async () => {
    await mount();
    const error = Object.assign(new Error("Request failed"), {
      result: { detail: "Bad payload" },
    });
    axios.post.mockRejectedValueOnce(error);
    editModel("selected");
    await act(async () => {
      await context.saveAndRun(0);
    });
    await settle();
    expect(sockets).toHaveLength(0);
    expect(context.promptGeneratingStatus).toEqual([false]);
    expect(mocks.notify).not.toHaveBeenCalled();
  });

  it.each([0, undefined])(
    "runs a clean committed version without saving (index %s)",
    async (index) => {
      await mount(false);
      await act(async () => {
        await context.saveAndRun(index);
      });
      expect(axios.post).not.toHaveBeenCalled();
      expect(await sentVersions()).toEqual(["v1"]);
    },
  );

  it.each([true, false])(
    "does not dispatch or overwrite the newly navigated prompt (save succeeds: %s)",
    async (succeeds) => {
      await mount();
      const save = deferred();
      axios.post.mockReturnValue(save.promise);
      editModel("selected");
      const { run } = await startRun(0);
      axios.get.mockResolvedValue({
        data: {
          name: "Next prompt",
          version: "v9",
          is_draft: true,
          prompt_config: [
            {
              ...config,
              configuration: { ...config.configuration, model: "next-model" },
            },
          ],
        },
      });
      await act(async () => {
        navigate("/dashboard/workbench/create/prompt-2");
      });
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expect(context.promptName).toBe("Next prompt");
      expect(context.modelConfig[0].model).toBe("next-model");
      // A new prompt's own loading state must not be cleared by the old save.
      act(() => context.setLoadingStatus([true]));
      await act(async () => {
        if (succeeds) save.resolve({});
        else save.reject(new Error("Old save failed"));
        await run;
      });
      expect(sockets).toHaveLength(0);
      expect(axios.post).toHaveBeenCalledTimes(1);
      expect(context.selectedVersions[0]).toMatchObject({
        version: "v9",
        isDraft: true,
      });
      expect(context.modelConfig[0].model).toBe("next-model");
      expect(context.promptGeneratingStatus).toEqual([true]);
      expect(mocks.notify).not.toHaveBeenCalled();
    },
  );

  it.each([true, false])(
    "does not dispatch after unmount (save succeeds: %s)",
    async (succeeds) => {
      const view = await mount();
      const save = deferred();
      axios.post.mockReturnValue(save.promise);
      editModel("selected");
      const { run } = await startRun();
      view.unmount();
      await act(async () => {
        if (succeeds) save.resolve({});
        else save.reject(new Error("Old save failed"));
        await run;
      });
      expect(sockets).toHaveLength(0);
      expect(axios.post).toHaveBeenCalledTimes(1);
      expect(mocks.notify).not.toHaveBeenCalled();
    },
  );

  it.each([true, false])(
    "awaits every compare target before dispatch (last save succeeds: %s)",
    async (succeeds) => {
      await mount();
      act(() => context.applyCompare([savedVersion("v2", true)]));
      const first = deferred();
      const last = deferred();
      axios.post
        .mockReturnValueOnce(first.promise)
        .mockReturnValueOnce(last.promise);
      editModel("first", 0);
      editModel("last", 1);
      const { run } = await startRun();
      expect(
        axios.post.mock.calls.map(([, payload]) => payload.version),
      ).toEqual(["v1", "v2"]);
      expect(context.promptGeneratingStatus).toEqual([true, true]);
      expect(sockets).toHaveLength(0);
      await act(async () => {
        first.resolve({});
      });
      expect(sockets).toHaveLength(0);
      await act(async () => {
        if (succeeds) last.resolve({});
        else last.reject(new Error("Second save failed"));
        await run;
      });
      if (succeeds) {
        expect(await sentVersions()).toEqual(["v1", "v2"]);
      } else {
        await settle();
        expect(sockets).toHaveLength(0);
        expect(context.promptGeneratingStatus).toEqual([false, false]);
        expect(mocks.notify).toHaveBeenCalledWith("Second save failed", {
          variant: "error",
        });
      }
    },
  );

  it("a run replacing its own socket does not cancel a Run waiting for its save", async () => {
    await mount();
    const save = deferred();
    axios.post.mockReturnValueOnce(save.promise);
    editModel("selected");
    const { run } = await startRun(0);
    // A run opening its stream closes the column's earlier socket this way.
    act(() => context.closeSocketByIndex("run-0", { stopWaitingRun: false }));
    await act(async () => {
      save.resolve({});
      await run;
    });
    expect(await sentVersions()).toEqual(["v1"]);
    expect(context.promptGeneratingStatus).toEqual([true]);
  });

  it("flushes only the requested compare column", async () => {
    await mount(false);
    act(() => context.applyCompare([savedVersion("v2", true)]));
    editModel("pending-other-column", 1);
    await act(async () => {
      await context.saveAndRun(0);
    });
    expect(axios.post).not.toHaveBeenCalled();
    expect(await sentVersions()).toEqual(["v1"]);
  });
});
