import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { BrowserRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import axios from "src/utils/axios";
import {
  SOURCE,
  traceDetail,
} from "../Playground/__tests__/spanRerunCompare.fixtures";
import PlaygroundSpanCompare from "../Playground/SpanRerunCompare";
import { usePromptWorkbenchContext } from "../WorkbenchContext";
import WorkbenchProvider from "../WorkbenchProvider";
import PromptActions from "../promptActions/PromptActions";

// Rerun and compare follows the Playground run's lifecycle as the real
// provider drives it: a run that fails (a stream error, a backend error
// frame, a run that cannot start) or that the user stops leaves "Running…"
// and says what happened, instead of waiting forever.

const { endpointPath, toast } = vi.hoisted(() => {
  const endpointPath = (path) =>
    new Proxy(() => path, {
      get: (_, key) =>
        typeof key === "symbol" ? undefined : endpointPath(`${path}/${key}`),
    });
  return { endpointPath, toast: vi.fn() };
});

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: endpointPath(""),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { organization_role: "Owner" },
    role: "Owner",
  }),
}));
vi.mock("src/components/snackbar", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: toast,
  useSnackbar: () => ({ enqueueSnackbar: toast }),
}));
vi.mock("src/sections/workbench/createPrompt/hooks/usePromptStreamUrl", () => ({
  usePromptStreamUrl: () => async () => "ws://prompt-stream.test/",
}));
vi.mock("../hooks/use-prompt-versions", () => ({
  usePromptVersions: () => ({
    versions: [{ id: "row-v1", template_version: "v1", is_draft: true }],
    refetch: vi.fn(),
  }),
}));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({
    data: traceDetail,
    isLoading: false,
    isError: false,
  }),
}));

const SESSION = "session-1";

let sockets;
class FakeSocket {
  constructor(url) {
    this.url = url;
    this.sent = [];
    sockets.push(this);
  }

  send(data) {
    this.sent.push(JSON.parse(data));
  }

  close() {
    this.closed = true;
  }
}

const promptConfig = {
  messages: [
    { role: "user", content: [{ type: "text", text: "Capital of France?" }] },
  ],
  configuration: {
    model: "gpt-4o",
    output_format: "string",
    template_format: "jinja",
    model_detail: { model_name: "gpt-4o", providers: "openai" },
  },
};

const latestDraft = () => ({
  name: "Untitled-1",
  version: "v1",
  is_draft: true,
  is_default: true,
  last_saved: "2026-11-11T15:10:00Z",
  variable_names: {},
  prompt_config: [promptConfig],
});

let ctx;
function Probe() {
  ctx = usePromptWorkbenchContext();
  return null;
}

function renderWorkbench() {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <BrowserRouter>
        <Routes>
          <Route
            path="/dashboard/workbench/create/:id"
            element={
              <WorkbenchProvider>
                <PromptActions />
                <PlaygroundSpanCompare />
                <Probe />
              </WorkbenchProvider>
            }
          />
        </Routes>
      </BrowserRouter>
    </QueryClientProvider>,
  );
}

const frame = (fields) => ({
  type: "run_prompt",
  template_id: "prompt-1",
  version: "v1",
  session_uuid: SESSION,
  ...fields,
});

const send = (socket, data) =>
  act(() => {
    socket.onmessage({ data: JSON.stringify(data) });
  });

const newOutput = () => screen.getByRole("region", { name: "New output" });

async function startRun() {
  renderWorkbench();
  await waitFor(() => {
    expect(ctx.selectedVersions[0]?.version).toBe("v1");
    expect(ctx.modelConfig[0]?.model).toBe("gpt-4o");
  });
  fireEvent.click(screen.getByTestId("run-prompt"));
  await waitFor(() => expect(ctx.promptGeneratingStatus[0]).toBe(true));
  await waitFor(() => expect(sockets).toHaveLength(1));
  expect(within(newOutput()).getByText("Running…")).toBeInTheDocument();
  return sockets[0];
}

async function startStream() {
  const socket = await startRun();
  act(() => {
    socket.onopen();
  });
  send(
    socket,
    frame({
      streaming_status: "started",
      result_index: 0,
      num_results: 1,
      output_format: "string",
    }),
  );
  return socket;
}

const expectEnded = async (text) => {
  await waitFor(() => expect(ctx.promptGeneratingStatus[0]).toBe(false), {
    timeout: 3000,
  });
  await waitFor(() =>
    expect(within(newOutput()).getByText(text)).toBeInTheDocument(),
  );
  expect(within(newOutput()).queryByText("Running…")).toBeNull();
};

describe("Rerun and compare follows the Playground run to its end", () => {
  let eventDescriptor;

  beforeEach(() => {
    ctx = null;
    sockets = [];
    toast.mockReset();
    window.history.replaceState(
      null,
      "",
      `/dashboard/workbench/create/prompt-1?tab=Playground&compareSpan=${SOURCE.spanId}&compareTrace=${SOURCE.traceId}&compareProject=${SOURCE.projectId}`,
    );
    eventDescriptor = Object.getOwnPropertyDescriptor(window, "event");
    Object.defineProperty(window, "event", {
      configurable: true,
      get: () => undefined,
    });
    vi.stubGlobal("WebSocket", FakeSocket);
    axios.get.mockReset();
    axios.post.mockReset();
    axios.post.mockImplementation((path) =>
      String(path).endsWith("/runTemplatePrompt")
        ? Promise.resolve({ data: { status: true, result: {} } })
        : new Promise(() => {}),
    );
    axios.get.mockImplementation((path) => {
      if (String(path).endsWith("/getPrompt"))
        return Promise.resolve({ data: latestDraft() });
      if (String(path).endsWith("/stopGenerating"))
        return Promise.resolve({ data: { status: true } });
      return new Promise(() => {});
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    if (eventDescriptor)
      Object.defineProperty(window, "event", eventDescriptor);
    else delete window.event;
  });

  it("a stream error frame shows the run as failed", async () => {
    const socket = await startStream();
    send(
      socket,
      frame({
        streaming_status: "error",
        error: "Rate limit reached for gpt-4o",
        result_index: 0,
        num_results: 1,
      }),
    );
    await expectEnded("Run failed: Rate limit reached for gpt-4o");
  });

  it("a backend error frame shows the run as failed", async () => {
    const socket = await startStream();
    send(socket, {
      type: "error",
      message: "Prompt run quota exceeded",
      session_uuid: SESSION,
    });
    await expectEnded("Run failed: Prompt run quota exceeded");
  });

  it("a run that cannot start shows the run as failed", async () => {
    axios.post.mockImplementation((path, body) => {
      if (!String(path).endsWith("/runTemplatePrompt"))
        return new Promise(() => {});
      if (body?.is_run === "prompt")
        return Promise.reject(new Error("Model provider unavailable"));
      return Promise.resolve({ data: { status: true, result: {} } });
    });
    const socket = await startRun();
    // The stream cannot open; the HTTP run that replaces it is refused.
    act(() => {
      socket.onerror(new Event("error"));
    });
    await expectEnded("Run failed: Model provider unavailable");
  });

  it("a stopped run says it stopped, not its partial text", async () => {
    const socket = await startStream();
    send(
      socket,
      frame({
        streaming_status: "running",
        chunk: "Par",
        result_index: 0,
        num_results: 1,
      }),
    );
    fireEvent.click(screen.getByText("Stop Generating"));
    await expectEnded("Run stopped before it finished.");
    expect(within(newOutput()).queryByText("Par")).toBeNull();
  });

  it("after a run ends with no output, a version's saved output is not taken as the rerun", async () => {
    await startStream();
    fireEvent.click(screen.getByText("Stop Generating"));
    await expectEnded("Run stopped before it finished.");
    act(() => {
      ctx.onRestoreVersion({
        template_version: "v2",
        is_draft: false,
        output: ["Saved v2 answer."],
        metadata: [{ response_time: 300, response_time_unit: "ms" }],
        prompt_config_snapshot: promptConfig,
      });
    });
    await waitFor(() => expect(ctx.results[0].output).toHaveLength(1));
    expect(within(newOutput()).queryByText("Saved v2 answer.")).toBeNull();
    expect(
      within(newOutput()).getByText("Run the prompt to compare."),
    ).toBeInTheDocument();
  });
});
