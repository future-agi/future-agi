import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes, useNavigate } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  renderWithRouter,
  userEvent,
} from "src/utils/test-utils";
import axios from "src/utils/axios";
import logger from "src/utils/logger";
import { usePromptWorkbenchContext } from "../WorkbenchContext";
import WorkbenchProvider from "../WorkbenchProvider";
import VariableValuesInline from "../Playground/VariableValuesInline";

const mocks = vi.hoisted(() => ({
  notify: vi.fn(),
  authNotify: vi.fn(),
  streamUrl: "ws://test/ws/prompt-stream/",
}));
vi.mock("src/hooks/useRestrictSimulateToEnvironments", () => ({
  useRestrictSimulateToEnvironments: () => false,
}));
vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: mocks.notify }),
}));
// The auth-fail close path shows its message through notistack directly.
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: mocks.authNotify,
}));
vi.mock("src/utils/logger", () => ({
  default: { error: vi.fn(), warn: vi.fn(), info: vi.fn() },
}));
vi.mock("src/sections/workbench/createPrompt/hooks/usePromptStreamUrl", () => ({
  usePromptStreamUrl: () => () =>
    mocks.streamUrl
      ? Promise.resolve(mocks.streamUrl)
      : Promise.reject(new Error("missing_prompt_stream_url")),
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
  return context.variableData.word ? (
    <VariableValuesInline
      names={["word", "who"]}
      variableData={context.variableData}
      setVariableData={context.setVariableData}
    />
  ) : null;
}
async function mount(isDraft = true, overrides = {}) {
  axios.get.mockResolvedValue({
    data: {
      name: "Prompt",
      version: "v1",
      is_draft: isDraft,
      prompt_config: [config],
      output: ["previous output"],
      ...overrides,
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
function sentVersions() {
  sockets.forEach((socket) => socket.onopen());
  return sockets.map(
    (socket) => JSON.parse(socket.send.mock.calls[0][0]).version,
  );
}
async function startCompareRun() {
  await mount(false);
  act(() => context.applyCompare([savedVersion("v2", false)]));
  await act(async () => {
    await context.saveAndRun();
  });
  expect(sentVersions()).toEqual(["v1", "v2"]);
  expect(context.promptGeneratingStatus).toEqual([true, true]);
}
async function completeRun(socket) {
  await act(async () => {
    socket.onmessage({
      data: JSON.stringify({ streaming_status: "all_completed" }),
    });
    await vi.advanceTimersByTimeAsync(0);
  });
}

describe("Unit: Workbench save-before-run", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    // Lets Testing Library see the fake clock, so awaiting user-event can finish.
    vi.stubGlobal("jest", { advanceTimersByTime: vi.advanceTimersByTime });
    vi.clearAllMocks();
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

  describe("inline prompt variables", () => {
    const original = { word: ["old", "next"], who: ["first", "last"] };
    const edited = { word: ["hello", "next"], who: ["world", "last"] };
    const created = { data: { result: [savedVersion("v2", true)] } };

    async function openVariables(isDraft = false) {
      axios.post.mockReset();
      const view = await mount(isDraft, {
        variable_names: original,
        prompt_config: [
          {
            ...config,
            messages: [
              {
                role: "user",
                content: [{ type: "text", text: "Say {{word}} to {{who}}" }],
              },
            ],
          },
        ],
      });
      return {
        word: view.getByLabelText("Value of word"),
        who: view.getByLabelText("Value of who"),
        unmount: view.unmount,
      };
    }

    async function advance(ms) {
      await act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
      });
    }

    const expectFirstEdit = () => {
      const [, body] = axios.post.mock.calls[0];
      expect(body.new_prompts[0].variable_names).toEqual({
        ...original,
        word: edited.word,
      });
    };

    it.each(["before", "after"])(
      "saves both pastes when creation finishes %s the second timer",
      async (timing) => {
        const { word, who } = await openVariables();
        const draft = deferred();
        axios.post.mockReturnValueOnce(draft.promise).mockResolvedValue({});
        const user = userEvent.setup({ advanceTimers: vi.advanceTimersByTime });
        await user.click(word);
        word.select();
        await user.paste("hello");
        await user.tab();
        await advance(350);
        expect(who).toHaveFocus();
        who.select();
        await user.paste("world");
        expect(axios.post).toHaveBeenCalledTimes(1);
        expect(axios.post.mock.calls[0][0]).toMatch(/add-new-draft\/$/);
        expectFirstEdit();

        if (timing === "after") await advance(700);
        await act(async () => draft.resolve(created));
        await advance(6000);
        expect(word).toHaveValue("hello");
        expect(who).toHaveValue("world");
        expect(context.variableData).toEqual(edited);
        expect(axios.post).toHaveBeenCalledTimes(2);
        expect(axios.post).toHaveBeenLastCalledWith(
          "/prompts/prompt-1/run_template/",
          expect.objectContaining({
            version: "v2",
            is_run: false,
            variable_names: edited,
          }),
        );
        await startRun();
        expect(sentVersions()).toEqual(["v2"]);
        expect(axios.post).toHaveBeenCalledTimes(2);
      },
    );

    it.each(["blur", "Enter"])(
      "commits one edit on %s without duplicating it on blur or timeout",
      async (trigger) => {
        const { word } = await openVariables();
        axios.post.mockResolvedValue(created);
        fireEvent.change(word, { target: { value: "hello" } });
        expect(axios.post).not.toHaveBeenCalled();
        if (trigger === "Enter") {
          fireEvent.keyDown(word, { key: "Enter" });
        } else {
          fireEvent.blur(word);
        }
        await advance(0);
        expectFirstEdit();
        fireEvent.blur(word);
        await advance(1500);
        expect(axios.post).toHaveBeenCalledTimes(1);
      },
    );

    it("waits for the focused edit and its new draft on Run", async () => {
      const { word, who } = await openVariables();
      const draft = deferred();
      const save = deferred();
      axios.post
        .mockReturnValueOnce(draft.promise)
        .mockReturnValueOnce(save.promise);
      fireEvent.change(word, { target: { value: "hello" } });
      fireEvent.blur(word);
      await advance(0);
      fireEvent.change(who, { target: { value: "world" } });
      const { run } = await startRun();
      expect(sockets).toHaveLength(0);
      await act(async () => draft.resolve(created));
      await advance(0);
      expect(axios.post.mock.calls[1][1]).toMatchObject({
        version: "v2",
        is_run: false,
        variable_names: edited,
      });
      expect(sockets).toHaveLength(0);
      await act(async () => {
        save.resolve({});
        await run;
      });
      expect(sentVersions()).toEqual(["v2"]);
    });

    it("saves a paste during autosave before the HTTP run", async () => {
      const { word, who } = await openVariables(true);
      mocks.streamUrl = null;
      const save = deferred();
      axios.post.mockReturnValueOnce(save.promise).mockResolvedValue({});
      axios.get.mockResolvedValue({
        data: {
          result: {
            status: "completed",
            executions_result: { output: ["hello world"] },
          },
        },
      });
      fireEvent.change(word, { target: { value: "hello" } });
      fireEvent.blur(word);
      await advance(500);
      expect(axios.post).toHaveBeenCalledTimes(1);
      const { run } = await startRun(0);
      fireEvent.change(who, { target: { value: "world" } });
      expect(axios.post).toHaveBeenCalledTimes(1);
      await act(async () => {
        save.resolve({});
        await run;
      });
      await advance(0);
      expect(axios.post.mock.calls.map(([, body]) => body)).toMatchObject([
        { is_run: false, variable_names: { ...original, word: edited.word } },
        { is_run: false, version: "v1", variable_names: edited },
        { is_run: "prompt", version: "v1", variable_names: edited },
      ]);
    });

    it("keeps a key typed before the row's autosave renders", async () => {
      const { word } = await openVariables(true);
      axios.post.mockResolvedValue({});
      fireEvent.change(word, { target: { value: "hello" } });
      // Batch the next key with the timer so React has yet to render the save.
      act(() => {
        vi.advanceTimersByTime(700);
        fireEvent.change(word, { target: { value: "hello!" } });
      });
      expect(context.variableData.word).toEqual(edited.word);
      expect(word).toHaveValue("hello!");

      await advance(1500);
      const saved = axios.post.mock.calls.map(([, req]) => req.variable_names);
      expect(saved).toEqual([
        { ...original, word: edited.word },
        { ...original, word: ["hello!", "next"] },
      ]);
    });

    it("lets a drawer edit replace a pending inline edit", async () => {
      const { word } = await openVariables(true);
      axios.post.mockResolvedValue({});
      fireEvent.change(word, { target: { value: "pending" } });
      act(() => context.setVariableData(edited));
      expect(word).toHaveValue("hello");

      await advance(1500);
      expect(context.variableData).toEqual(edited);
      expect(axios.post).toHaveBeenCalledTimes(1);
      expect(axios.post.mock.calls[0][1].variable_names).toEqual(edited);
    });

    it("merges timers that fire together before the next render", async () => {
      const { word, who } = await openVariables(true);
      axios.post.mockResolvedValue({});
      fireEvent.change(word, { target: { value: "hello" } });
      fireEvent.change(who, { target: { value: "world" } });
      act(() => {
        vi.advanceTimersByTime(700);
      });
      await advance(500);
      expect(axios.post).toHaveBeenCalledTimes(1);
      expect(axios.post.mock.calls[0][1].variable_names).toEqual(edited);
    });

    it.each([true, false])(
      "flushes a focused edit once on unmount (existing draft: %s)",
      async (isDraft) => {
        const { word, unmount } = await openVariables(isDraft);
        axios.post.mockResolvedValue(created);
        fireEvent.change(word, { target: { value: "hello" } });
        unmount();
        await advance(1500);
        expect(axios.post).toHaveBeenCalledTimes(1);
        const [, body] = axios.post.mock.calls[0];
        const saved = isDraft ? body : body.new_prompts[0];
        expect(saved.variable_names).toEqual({
          ...original,
          word: edited.word,
        });
      },
    );

    it("saves to the pending draft after unmount", async () => {
      const { word, who, unmount } = await openVariables();
      const draft = deferred();
      axios.post.mockReturnValueOnce(draft.promise).mockResolvedValue({});
      fireEvent.change(word, { target: { value: "hello" } });
      fireEvent.blur(word);
      await advance(0);
      fireEvent.change(who, { target: { value: "world" } });
      unmount();
      await act(async () => draft.resolve(created));
      await advance(1500);
      expect(axios.post).toHaveBeenCalledTimes(2);
      expect(axios.post.mock.calls[1][1]).toMatchObject({
        version: "v2",
        is_run: false,
        variable_names: edited,
      });
      expect(sockets).toHaveLength(0);
    });

    it("retries failed creation before running", async () => {
      const { word } = await openVariables();
      axios.post.mockRejectedValueOnce(new Error("Save unavailable"));
      fireEvent.change(word, { target: { value: "hello" } });
      fireEvent.blur(word);
      await advance(0);
      expect(axios.post).toHaveBeenCalledTimes(1);
      expect(context.selectedVersions[0].version).toBe("v1");
      axios.post.mockResolvedValueOnce(created);
      const { run } = await startRun();
      await advance(0);
      await run;
      expectFirstEdit();
      expect(axios.post.mock.calls[1][1]).toEqual(axios.post.mock.calls[0][1]);
      expect(sentVersions()).toEqual(["v2"]);
    });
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
      expect(sentVersions()).toEqual(["v1"]);
      expect(context.selectedVersions[0].isDraft).toBe(false);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(500);
      });
      expect(axios.post).toHaveBeenCalledTimes(1);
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
    expect(sentVersions()).toEqual(["v1"]);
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
    expect(sentVersions()).toEqual(["v1"]);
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
    expect(sockets).toHaveLength(0);
    expect(mocks.notify).toHaveBeenCalledWith("Save unavailable", {
      variant: "error",
    });
    axios.post.mockResolvedValueOnce({});
    await act(async () => {
      await context.saveAndRun(0);
    });
    expect(axios.post).toHaveBeenCalledTimes(2);
    expect(axios.post.mock.calls[1][1]).toMatchObject({
      is_run: false,
      prompt_config: [{ configuration: { model: "selected" } }],
    });
    expect(sentVersions()).toEqual(["v1"]);
  });

  it("drops a failed autosave once its column holds a committed version", async () => {
    await mount();
    axios.post.mockRejectedValueOnce(new Error("Save unavailable"));
    editModel("selected");
    await act(async () => {
      await context.saveAndRun(0);
    });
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
    expect(sentVersions()).toEqual(["v1"]);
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
    expect(
      axios.post.mock.calls.map(
        ([, payload]) => payload.prompt_config[0].configuration.model,
      ),
    ).toEqual(["selected", "edited-during-wait"]);
    expect(sentVersions()).toEqual(["v1"]);
  });

  it("keeps flushing edits typed during each save until none is left", async () => {
    await mount();
    const saves = Array.from({ length: 7 }, deferred);
    axios.post.mockImplementation(
      () => saves[axios.post.mock.calls.length - 1].promise,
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
    expect(
      axios.post.mock.calls.map(
        ([, payload]) => payload.prompt_config[0].configuration.model,
      ),
    ).toEqual(saves.map((_, edit) => `edit-${edit}`));
    expect(sentVersions()).toEqual(["v1"]);
  });

  it("keeps the run's session between its rows, so Stop always names it", async () => {
    await mount(false);
    await startRun(0);
    sentVersions();
    const receive = (message) =>
      act(async () => {
        sockets[0].onmessage({
          data: JSON.stringify({
            type: "run_prompt",
            version: "v1",
            session_uuid: "session-1",
            num_results: 3,
            ...message,
          }),
        });
        await vi.advanceTimersByTimeAsync(0);
      });
    // Before the server answers there is no session, and never a null one.
    expect(context.getStreamingIds(["v1"])).toEqual([]);

    await receive({ streaming_status: "started", result_index: 0 });
    expect(context.getStreamingIds(["v1"])).toEqual(["session-1"]);
    await receive({ streaming_status: "completed", result_index: 0 });
    // Row 1 of 3 is done; the run is not.
    expect(context.promptGeneratingStatus).toEqual([true]);
    expect(context.getStreamingIds(["v1"])).toEqual(["session-1"]);

    await receive({ streaming_status: "started", result_index: 1 });
    await receive({ streaming_status: "completed", result_index: 1 });
    expect(context.getStreamingIds(["v1"])).toEqual(["session-1"]);
    await receive({ streaming_status: "all_completed" });
    expect(context.promptGeneratingStatus).toEqual([false]);
    expect(context.getStreamingIds(["v1"])).toEqual([]);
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
    expect(sentVersions()).toEqual(["v1"]);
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
    expect(sentVersions()).toEqual(["v1"]);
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
      expect(sentVersions()).toEqual(["v1"]);
    },
  );

  it("runs the stored version over HTTP when the socket is unavailable", async () => {
    await mount(false);
    mocks.streamUrl = null;
    axios.post.mockResolvedValue({});
    axios.get.mockResolvedValue({
      data: {
        result: {
          status: "completed",
          executions_result: { output: ["new answer"] },
        },
      },
    });
    await act(async () => {
      await context.saveAndRun(0);
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(axios.post).toHaveBeenCalledTimes(1);
    const [url, payload] = axios.post.mock.calls[0];
    expect(url).toBe("/prompts/prompt-1/run_template/");
    expect(payload).toMatchObject({ version: "v1", is_run: "prompt" });
    // Sending the configuration of a committed version would run a new draft.
    expect(payload).not.toHaveProperty("prompt_config");
    expect(axios.get).toHaveBeenLastCalledWith(
      "/prompts/prompt-1/get-run-status/",
      { params: { template_version: "v1" } },
    );
    expect(context.results[0].output[0].text).toBe("new answer");
  });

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
        expect(sentVersions()).toEqual(["v1", "v2"]);
      } else {
        expect(sockets).toHaveLength(0);
        expect(context.promptGeneratingStatus).toEqual([false, false]);
        expect(mocks.notify).toHaveBeenCalledWith("Second save failed", {
          variant: "error",
        });
      }
    },
  );

  it("flushes only the requested compare column", async () => {
    await mount(false);
    act(() => context.applyCompare([savedVersion("v2", true)]));
    editModel("pending-other-column", 1);
    await act(async () => {
      await context.saveAndRun(0);
    });
    expect(axios.post).not.toHaveBeenCalled();
    expect(sentVersions()).toEqual(["v1"]);
  });

  it.each([1000, 1006])(
    "settles a compare version whose socket closes with %i before the run finished",
    async (code) => {
      await startCompareRun();
      await act(async () => {
        sockets[0].onclose({ code, reason: "" });
      });
      expect(context.promptGeneratingStatus).toEqual([false, true]);

      // The other version completes, so the compare run settles.
      await completeRun(sockets[1]);
      expect(logger.info).toHaveBeenCalledWith("1 version(s) failed:", [
        { version: "v1", error: "Connection closed before the run finished" },
      ]);
      expect(mocks.authNotify).not.toHaveBeenCalled();
      // Nothing is sent again: no new socket, no HTTP run, one payload each.
      expect(sockets).toHaveLength(2);
      expect(axios.post).not.toHaveBeenCalled();
      expect(sockets[0].send).toHaveBeenCalledTimes(1);
      expect(sockets[1].send).toHaveBeenCalledTimes(1);
    },
  );

  it("settles an auth-fail compare close through the auth-fail path", async () => {
    await startCompareRun();
    await act(async () => {
      sockets[0].onclose({ code: 4003, reason: "no access" });
    });
    expect(context.promptGeneratingStatus).toEqual([false, true]);
    expect(sockets[0].close).toHaveBeenCalled();
    expect(mocks.authNotify).toHaveBeenCalledWith("no access", {
      variant: "error",
    });

    await completeRun(sockets[1]);
    expect(logger.info).toHaveBeenCalledWith("1 version(s) failed:", [
      { version: "v1", error: "no access" },
    ]);
    expect(sockets).toHaveLength(2);
    expect(axios.post).not.toHaveBeenCalled();
  });
});
