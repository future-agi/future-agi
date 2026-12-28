import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
}));

vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return {
    ...actual,
    default: { ...actual.default, get: mocks.get, post: mocks.post },
  };
});

vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("../hooks/useCompositeEval", () => ({
  useExecuteCompositeEval: () => ({ mutateAsync: vi.fn() }),
  useExecuteCompositeEvalAdhoc: () => ({ mutateAsync: vi.fn() }),
}));
vi.mock("../hooks/useErrorLocalizerPoll", () => ({
  default: () => ({ state: {}, start: vi.fn() }),
}));
vi.mock("./DatasetTestMode", () => ({
  JsonValueTree: () => null,
}));
vi.mock("./EvalResultDisplay", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/RequiredMark", () => ({ default: () => null }));
vi.mock("src/components/custom-audio/CustomAudioPlayer", () => ({
  default: () => null,
}));
vi.mock(
  "src/components/custom-audio/context-provider/AudioPlaybackContext",
  () => ({ AudioPlaybackProvider: ({ children }) => children }),
);
vi.mock("src/components/tooltip/CustomTooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/components/draggable-col-resizer", () => ({
  default: () => null,
}));

import { endpoints } from "src/utils/axios";
import SimulationTestMode from "./SimulationTestMode";

const exactPage = ({
  results,
  total,
  cursor = null,
  loaded,
  at = "2026-08-14T00:00:00Z",
}) => ({
  exact: true,
  results,
  snapshot_total: total,
  loaded_through: loaded,
  has_more: Boolean(cursor),
  complete: !cursor,
  next_cursor: cursor,
  snapshot_at: at,
});

const execution = (id) => ({
  id,
  status: "completed",
  created_at: "2026-08-13T00:00:00Z",
});
const call = (id) => ({
  id,
  status: "completed",
  created_at: "2026-08-13T00:00:00Z",
});

function installInitialResponses() {
  mocks.get.mockImplementation((url, config = {}) => {
    if (url === endpoints.runTests.list) {
      return Promise.resolve({
        data: {
          count: 2,
          results: [
            { id: "run-1", name: "Run one" },
            { id: "run-2", name: "Run two" },
          ],
        },
      });
    }
    if (url === endpoints.runTests.detail("run-1")) {
      return Promise.resolve({ data: { id: "run-1", name: "Run one" } });
    }
    if (url === endpoints.runTests.detail("run-2")) {
      return Promise.resolve({ data: { id: "run-2", name: "Run two" } });
    }
    if (url === endpoints.runTests.previewExecutions("run-1")) {
      if (config.params?.cursor === "execution-next") {
        return Promise.resolve({
          data: exactPage({
            results: [execution("execution-2")],
            total: 2,
            loaded: 2,
          }),
        });
      }
      return Promise.resolve({
        data: exactPage({
          results: [execution("execution-1")],
          total: 2,
          loaded: 1,
          cursor: "execution-next",
        }),
      });
    }
    if (url === endpoints.runTests.previewExecutions("run-2")) {
      return Promise.resolve({
        data: exactPage({
          results: [execution("execution-3")],
          total: 2,
          loaded: 1,
          cursor: "execution-run-2-next",
        }),
      });
    }
    if (url === endpoints.testExecutions.previewCalls("execution-1")) {
      if (config.params?.cursor === "call-next") {
        return Promise.resolve({
          data: exactPage({
            results: [call("call-2")],
            total: 2,
            loaded: 2,
          }),
        });
      }
      return Promise.resolve({
        data: exactPage({
          results: [call("call-1")],
          total: 2,
          loaded: 1,
          cursor: "call-next",
        }),
      });
    }
    if (url === endpoints.testExecutions.previewCalls("execution-2")) {
      return Promise.resolve({
        data: exactPage({
          results: [call("call-3")],
          total: 2,
          loaded: 1,
          cursor: "call-execution-2-next",
        }),
      });
    }
    if (url === endpoints.testExecutions.previewCalls("execution-3")) {
      return Promise.resolve({
        data: exactPage({
          results: [call("call-4")],
          total: 1,
          loaded: 1,
        }),
      });
    }
    if (url === endpoints.runTests.callExecutionDetail("call-1")) {
      return Promise.resolve({
        data: {
          id: "call-1",
          status: "completed",
          simulation_call_type: "text",
          transcript: "user: hi\nassistant: hello",
        },
      });
    }
    if (
      url === endpoints.runTests.callExecutionDetail("call-3") ||
      url === endpoints.runTests.callExecutionDetail("call-4")
    ) {
      return Promise.resolve({
        data: {
          id: url.endsWith("call-3/") ? "call-3" : "call-4",
          status: "completed",
          simulation_call_type: "text",
          transcript: "user: hi\nassistant: hello",
        },
      });
    }
    throw new Error(`Unexpected GET ${url}`);
  });
}

describe("SimulationTestMode exact snapshot pagination", () => {
  beforeEach(() => {
    mocks.get.mockReset();
    mocks.post.mockReset();
    installInitialResponses();
  });

  it.each([
    [
      endpoints.runTests.previewExecutions("run-1"),
      "This simulation has no data",
      "call.assistant_chat_transcript",
      "call.assistant_chat_transcript",
    ],
    [
      endpoints.testExecutions.previewCalls("execution-1"),
      "No calls in this simulation",
      "Expected reply",
      "4202acbe-7de9-4a00-a338-cc1003cf5a21",
    ],
  ])(
    "can map output when %s has no preview rows",
    async (url, emptyState, label, savedKey) => {
      const original = mocks.get.getMockImplementation();
      mocks.get.mockImplementation((path, config) =>
        path === url
          ? Promise.resolve({
              data: exactPage({ results: [], total: 0, loaded: 0 }),
            })
          : original(path, config),
      );
      const ready = vi.fn();
      render(
        <SimulationTestMode
          initialRunTestId="run-1"
          variables={["output"]}
          sourceColumns={[
            { field: "call.assistant_chat_transcript" },
            {
              id: "4202acbe-7de9-4a00-a338-cc1003cf5a21",
              name: "Expected reply",
            },
          ]}
          onReadyChange={ready}
        />,
      );
      await screen.findByText(emptyState);
      expect(ready).toHaveBeenLastCalledWith(false, {});
      fireEvent.mouseDown(screen.getByPlaceholderText("Search field..."));
      fireEvent.click(await screen.findByRole("option", { name: label }));
      expect(ready).toHaveBeenLastCalledWith(true, { output: savedKey });
    },
  );

  const selectedId = "4202acbe-7de9-4a00-a338-cc1003cf5a21";
  const otherId = "4202acbe-7de9-4a00-a338-cc1003cf5a22";
  const columnName = "Expected reply";

  async function goToSecondCall() {
    fireEvent.click(screen.getByRole("button", { name: "Load more calls" }));
    const counter = await screen.findByText("Call 1 · 2 of 2 loaded");
    const [, nextCall] = within(counter.parentElement).getAllByRole("button");
    fireEvent.click(nextCall);
    expect(await screen.findByText("Call 2 · 2 of 2 loaded")).toBeVisible();
  }

  it("keeps the selected scenario column UUID for save while the next call loads", async () => {
    const original = mocks.get.getMockImplementation();
    mocks.get.mockImplementation((url, config) => {
      if (url === endpoints.runTests.callExecutionDetail("call-1")) {
        return Promise.resolve({
          data: {
            ...call("call-1"),
            scenario_columns: {
              [columnName]: {
                column_name: columnName,
                dataset_column_id: selectedId,
                value: "first reply",
              },
            },
          },
        });
      }
      if (url === endpoints.runTests.callExecutionDetail("call-2")) {
        return new Promise(() => {});
      }
      return original(url, config);
    });
    const ready = vi.fn();
    render(
      <SimulationTestMode
        initialRunTestId="run-1"
        variables={["output"]}
        onReadyChange={ready}
      />,
    );
    fireEvent.mouseDown(await screen.findByPlaceholderText("Search field..."));
    fireEvent.click(
      await screen.findByRole("option", {
        name: `scenario.columns.${columnName}`,
      }),
    );
    expect(ready).toHaveBeenLastCalledWith(true, { output: selectedId });

    await goToSecondCall();
    expect(
      await screen.findByPlaceholderText("Loading columns..."),
    ).toBeDisabled();
    expect(ready).toHaveBeenLastCalledWith(true, { output: selectedId });
  });

  it("keeps a cleared variable empty when the next call loads", async () => {
    const variable = `scenario.columns.${columnName}`;
    const column = (name, id) => ({
      [name]: { column_name: name, dataset_column_id: id, value: name },
    });
    const columnsByCall = {
      "call-1": column(columnName, selectedId),
      "call-2": {
        ...column(columnName, selectedId),
        ...column("Second call only", otherId),
      },
    };
    const original = mocks.get.getMockImplementation();
    mocks.get.mockImplementation((url, config) => {
      const id = Object.keys(columnsByCall).find(
        (callId) => url === endpoints.runTests.callExecutionDetail(callId),
      );
      return id
        ? Promise.resolve({
            data: { ...call(id), scenario_columns: columnsByCall[id] },
          })
        : original(url, config);
    });
    const ready = vi.fn();
    render(
      <SimulationTestMode
        initialRunTestId="run-1"
        variables={[variable]}
        onReadyChange={ready}
      />,
    );
    await waitFor(() =>
      expect(ready).toHaveBeenLastCalledWith(true, { [variable]: selectedId }),
    );

    fireEvent.change(screen.getByPlaceholderText("Search field..."), {
      target: { value: "" },
    });
    expect(ready).toHaveBeenLastCalledWith(false, { [variable]: "" });

    await goToSecondCall();
    await waitFor(() =>
      expect(
        mocks.get.mock.calls.some(
          ([url]) => url === endpoints.runTests.callExecutionDetail("call-2"),
        ),
      ).toBe(true),
    );
    const input = await screen.findByPlaceholderText("Search field...");
    fireEvent.mouseDown(input);
    expect(
      await screen.findByRole("option", {
        name: "scenario.columns.Second call only",
      }),
    ).toBeVisible();
    expect(input).toHaveValue("");
    expect(ready).toHaveBeenLastCalledWith(false, { [variable]: "" });
  });

  const dottedPath = "scenario.columns.profile.name";

  function mockDottedScenarioColumns({ firstMissing = false } = {}) {
    const literal = {
      "profile.name": {
        column_name: "profile.name",
        dataset_column_id: selectedId,
        value: "Literal name",
      },
    };
    const columnsByCall = {
      "call-1": firstMissing ? {} : literal,
      "call-2": firstMissing
        ? literal
        : {
            profile: {
              column_name: "profile",
              dataset_column_id: otherId,
              value: { name: "Nested name" },
            },
          },
    };
    const original = mocks.get.getMockImplementation();
    mocks.get.mockImplementation((url, config) => {
      for (const [id, columns] of Object.entries(columnsByCall)) {
        if (url === endpoints.runTests.callExecutionDetail(id)) {
          return Promise.resolve({
            data: { ...call(id), scenario_columns: columns },
          });
        }
      }
      return original(url, config);
    });
  }

  it("does not reuse a dotted column's UUID for a new nested field selection on the next call", async () => {
    mockDottedScenarioColumns();
    const ready = vi.fn();
    render(
      <SimulationTestMode
        initialRunTestId="run-1"
        variables={["first", "second"]}
        onReadyChange={ready}
      />,
    );

    await screen.findByText('"Literal name"');
    fireEvent.mouseDown(screen.getAllByPlaceholderText("Search field...")[0]);
    fireEvent.click(await screen.findByRole("option", { name: dottedPath }));
    expect(ready).toHaveBeenLastCalledWith(false, { first: selectedId });

    await goToSecondCall();
    await screen.findByText('"Nested name"');
    fireEvent.mouseDown(screen.getAllByPlaceholderText("Search field...")[1]);
    fireEvent.click(await screen.findByRole("option", { name: dottedPath }));
    expect(ready).toHaveBeenLastCalledWith(
      true,
      expect.objectContaining({
        second: "scenario_columns.profile.value.name",
      }),
    );
  });

  it.each(["row action", "dropdown"])(
    "saves the nested field after a same-path reassignment through the %s",
    async (control) => {
      mockDottedScenarioColumns();
      const ready = vi.fn();
      render(
        <SimulationTestMode
          initialRunTestId="run-1"
          variables={["first"]}
          onReadyChange={ready}
        />,
      );

      await screen.findByText('"Literal name"');
      fireEvent.mouseDown(screen.getByPlaceholderText("Search field..."));
      fireEvent.click(await screen.findByRole("option", { name: dottedPath }));
      expect(ready).toHaveBeenLastCalledWith(true, { first: selectedId });

      await goToSecondCall();
      const nestedName = await screen.findByText('"Nested name"');
      expect(ready).toHaveBeenLastCalledWith(true, { first: selectedId });
      if (control === "row action") {
        const row = nestedName.parentElement.parentElement;
        fireEvent.click(
          within(row).getByRole("button", { name: "Map to first" }),
        );
      } else {
        fireEvent.mouseDown(screen.getByPlaceholderText("Search field..."));
        fireEvent.click(
          await screen.findByRole("option", { name: dottedPath }),
        );
      }
      expect(ready).toHaveBeenLastCalledWith(true, {
        first: "scenario_columns.profile.value.name",
      });
    },
  );

  it("keeps the nested save key when navigating back to a literal column with the same path", async () => {
    mockDottedScenarioColumns();
    const ready = vi.fn();
    render(
      <SimulationTestMode
        initialRunTestId="run-1"
        variables={["first"]}
        onReadyChange={ready}
      />,
    );

    await screen.findByText('"Literal name"');
    await goToSecondCall();
    await screen.findByText('"Nested name"');
    fireEvent.mouseDown(screen.getByPlaceholderText("Search field..."));
    fireEvent.click(await screen.findByRole("option", { name: dottedPath }));
    const nestedMapping = { first: "scenario_columns.profile.value.name" };
    expect(ready).toHaveBeenLastCalledWith(true, nestedMapping);

    const counter = screen.getByText("Call 2 · 2 of 2 loaded");
    const [previousCall] = within(counter.parentElement).getAllByRole("button");
    fireEvent.click(previousCall);
    await screen.findByText('"Literal name"');
    expect(ready).toHaveBeenLastCalledWith(true, nestedMapping);
  });

  it("resolves a seeded field when it first appears on a later call", async () => {
    mockDottedScenarioColumns({ firstMissing: true });
    const ready = vi.fn();
    render(
      <SimulationTestMode
        initialRunTestId="run-1"
        initialMapping={{ first: dottedPath }}
        variables={["first"]}
        onReadyChange={ready}
      />,
    );

    await screen.findByPlaceholderText("Search field...");
    await goToSecondCall();
    await screen.findByText('"Literal name"');
    expect(ready).toHaveBeenLastCalledWith(true, { first: selectedId });
  });

  it("does not test a nested value in place of a saved literal UUID", async () => {
    mockDottedScenarioColumns();
    mocks.post.mockResolvedValue({ data: { status: true, result: {} } });
    const ref = React.createRef();
    const onTestResult = vi.fn();
    render(
      <SimulationTestMode
        ref={ref}
        templateId="test-template"
        initialRunTestId="run-1"
        variables={["first"]}
        onTestResult={onTestResult}
      />,
    );

    await screen.findByText('"Literal name"');
    fireEvent.mouseDown(screen.getByPlaceholderText("Search field..."));
    fireEvent.click(await screen.findByRole("option", { name: dottedPath }));
    await goToSecondCall();
    await screen.findByText('"Nested name"');
    act(() => ref.current.runTest());
    await waitFor(() =>
      expect(onTestResult).toHaveBeenCalledWith(
        false,
        "The mapped field for first is not available on this call.",
      ),
    );
    expect(mocks.post).not.toHaveBeenCalled();
  });

  function mockEmptyFirstExecution(scenarioColumns = {}) {
    const original = mocks.get.getMockImplementation();
    mocks.get.mockImplementation((url, config) => {
      if (url === endpoints.testExecutions.previewCalls("execution-1")) {
        return Promise.resolve({
          data: exactPage({ results: [], total: 0, loaded: 0 }),
        });
      }
      if (url === endpoints.runTests.callExecutionDetail("call-3")) {
        return Promise.resolve({
          data: {
            ...call("call-3"),
            simulation_call_type: "text",
            transcript: "assistant: Populated preview",
            scenario_columns: scenarioColumns,
          },
        });
      }
      return original(url, config);
    });
  }

  async function runWithEmptyPreviewMapping(
    scenarioColumns,
    {
      sourceColumns = [{ id: selectedId, name: columnName }],
      optionName = columnName,
      savedKey = selectedId,
    } = {},
  ) {
    mockEmptyFirstExecution(scenarioColumns);
    mocks.post.mockResolvedValue({ data: { status: true, result: {} } });
    const ref = React.createRef();
    const ready = vi.fn();
    const onTestResult = vi.fn();
    render(
      <SimulationTestMode
        ref={ref}
        templateId="test-template"
        initialRunTestId="run-1"
        variables={["output"]}
        sourceColumns={sourceColumns}
        onReadyChange={ready}
        onTestResult={onTestResult}
      />,
    );
    await screen.findByText("No calls in this simulation");
    fireEvent.mouseDown(screen.getByPlaceholderText("Search field..."));
    fireEvent.click(await screen.findByRole("option", { name: optionName }));
    expect(ready).toHaveBeenLastCalledWith(true, { output: savedKey });

    fireEvent.click(screen.getByRole("button", { name: "Load more runs" }));
    fireEvent.mouseDown(await screen.findByText(/Run 1 — completed/));
    fireEvent.click(await screen.findByRole("option", { name: /Run 2/ }));
    await screen.findByText('"Populated preview"');
    act(() => ref.current.runTest());
    await waitFor(() => expect(onTestResult).toHaveBeenCalled());
    expect(ready).toHaveBeenLastCalledWith(true, { output: savedKey });
    return onTestResult;
  }

  it("runs Test Evaluation with the live path of a declared built-in field", async () => {
    const field = "call.assistant_chat_transcript";
    const onTestResult = await runWithEmptyPreviewMapping(undefined, {
      sourceColumns: [
        { field, headerName: field, dataType: "text" },
        { id: selectedId, name: columnName },
      ],
      optionName: field,
      savedKey: field,
    });
    expect(onTestResult).toHaveBeenLastCalledWith(true, {});
    expect(mocks.post).toHaveBeenCalledWith(
      endpoints.develop.eval.evalPlayground,
      expect.objectContaining({
        call_id: "call-3",
        config: expect.objectContaining({
          mapping: { output: "Populated preview" },
        }),
      }),
    );
  });

  it("runs Test Evaluation with the live value of the UUID selected before any calls", async () => {
    await runWithEmptyPreviewMapping({
      [columnName]: {
        column_name: columnName,
        dataset_column_id: selectedId,
        value: "live reply",
      },
    });
    expect(mocks.post).toHaveBeenCalledWith(
      endpoints.develop.eval.evalPlayground,
      expect.objectContaining({
        call_id: "call-3",
        config: expect.objectContaining({ mapping: { output: "live reply" } }),
      }),
    );
  });

  it.each([
    ["a different UUID", { dataset_column_id: otherId }],
    ["no UUID", {}],
  ])("does not run with a same-name column bearing %s", async (_, identity) => {
    await runWithEmptyPreviewMapping({
      [columnName]: {
        column_name: columnName,
        ...identity,
        value: "wrong reply",
      },
    });
    expect(mocks.post).not.toHaveBeenCalledWith(
      endpoints.develop.eval.evalPlayground,
      expect.objectContaining({
        config: expect.objectContaining({
          mapping: expect.objectContaining({ output: "wrong reply" }),
        }),
      }),
    );
  });

  it("distinguishes same-name columns in both the options and selected labels", async () => {
    mockEmptyFirstExecution();
    const ids = [selectedId, otherId];
    const ready = vi.fn();
    render(
      <SimulationTestMode
        initialRunTestId="run-1"
        variables={["first", "second"]}
        sourceColumns={ids.map((id) => ({ id, name: columnName }))}
        onReadyChange={ready}
      />,
    );
    await screen.findByText("No calls in this simulation");
    const inputs = screen.getAllByPlaceholderText("Search field...");
    for (const [index, id] of ids.entries()) {
      fireEvent.mouseDown(inputs[index]);
      const options = await screen.findAllByRole("option");
      const option = options.find((item) => item.textContent.includes(id));
      expect(option).toBeDefined();
      expect(option).toHaveTextContent(columnName);
      fireEvent.click(option);
      expect(inputs[index].value).toContain(columnName);
      expect(inputs[index].value).toContain(id);
    }
    expect(ready).toHaveBeenLastCalledWith(true, {
      first: selectedId,
      second: otherId,
    });
  });

  it("shows a retryable bounded error instead of publishing an empty simulation list", async () => {
    const originalImplementation = mocks.get.getMockImplementation();
    let listAttempts = 0;
    mocks.get.mockImplementation((url, config = {}) => {
      if (url === endpoints.runTests.list && listAttempts++ === 0) {
        return Promise.reject({ code: "ECONNABORTED" });
      }
      return originalImplementation(url, config);
    });

    render(<SimulationTestMode variables={[]} />);

    expect(await screen.findByRole("alert")).toHaveTextContent(
      "Simulation loading timed out.",
    );
    expect(screen.queryByText("No simulations")).not.toBeInTheDocument();
    const firstListConfig = mocks.get.mock.calls.find(
      ([url]) => url === endpoints.runTests.list,
    )[1];
    expect(firstListConfig.timeout).toBe(30_000);
    expect(firstListConfig.signal).toBeInstanceOf(AbortSignal);
    expect(firstListConfig.params).toEqual({
      page: 1,
      limit: 50,
      summary: true,
    });

    fireEvent.click(screen.getByRole("button", { name: "Retry simulations" }));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
    const input = screen.getByPlaceholderText("Search simulations...");
    fireEvent.mouseDown(input);
    expect(
      await screen.findByRole("option", { name: /Run one/ }),
    ).toBeVisible();
  });

  it("omits the model override when the Code playground supplies no model", async () => {
    mocks.post.mockResolvedValueOnce({
      data: { status: true, result: { output: 1 } },
    });
    const ref = React.createRef();
    const ready = vi.fn();
    render(
      <SimulationTestMode
        ref={ref}
        templateId="code-eval"
        model=""
        initialRunTestId="run-1"
        variables={[]}
        onReadyChange={ready}
      />,
    );
    await waitFor(() =>
      expect(ready).toHaveBeenLastCalledWith(true, expect.anything()),
    );
    await act(async () => {
      ref.current.runTest();
    });
    await waitFor(() => expect(mocks.post).toHaveBeenCalled());
    expect(mocks.post.mock.calls[0][1]).not.toHaveProperty("model");
  });

  it("uses explicit read-more for executions and calls with a 9s request wall", async () => {
    render(<SimulationTestMode initialRunTestId="run-1" variables={[]} />);

    expect(
      await screen.findByText("1 of 2 execution runs loaded"),
    ).toBeInTheDocument();
    expect(await screen.findByText(/1 of 2 loaded/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Load more runs" }));
    expect(
      await screen.findByText("2 of 2 execution runs loaded"),
    ).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Load more calls" }));
    expect(await screen.findByText(/2 of 2 loaded/)).toBeInTheDocument();

    const previewRequests = mocks.get.mock.calls.filter(
      ([url]) =>
        url === endpoints.runTests.previewExecutions("run-1") ||
        url === endpoints.testExecutions.previewCalls("execution-1"),
    );
    expect(previewRequests).toHaveLength(4);
    for (const [, config] of previewRequests) {
      expect(config.timeout).toBe(30_000);
    }
    const callRequests = previewRequests.filter(
      ([url]) => url === endpoints.testExecutions.previewCalls("execution-1"),
    );
    expect(callRequests).toHaveLength(2);
    for (const [, config] of callRequests) {
      expect(config.params.run_test_id).toBe("run-1");
    }
  });

  it("keeps loaded call rows and requires restart after a 409 drift", async () => {
    const originalImplementation = mocks.get.getMockImplementation();
    mocks.get.mockImplementation((url, config = {}) => {
      if (
        url === endpoints.testExecutions.previewCalls("execution-1") &&
        config.params?.cursor === "call-next"
      ) {
        return Promise.reject({
          response: {
            status: 409,
            data: {
              code: "simulation_preview_snapshot_changed",
              restart_required: true,
            },
          },
        });
      }
      return originalImplementation(url, config);
    });

    render(<SimulationTestMode initialRunTestId="run-1" variables={[]} />);
    expect(await screen.findByText(/1 of 2 loaded/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load more calls" }));

    expect(
      await screen.findByRole("button", { name: "Restart list" }),
    ).toBeInTheDocument();
    expect(screen.getByText(/1 of 2 loaded/)).toBeInTheDocument();
    expect(
      screen.queryByText("No calls in this simulation"),
    ).not.toBeInTheDocument();
    await waitFor(() => {
      expect(
        screen.queryByRole("button", { name: "Load more calls" }),
      ).not.toBeInTheDocument();
    });
  });

  it("clears a stale execution load-more spinner when the simulation changes", async () => {
    const originalImplementation = mocks.get.getMockImplementation();
    let resolveOldPage;
    const oldPage = new Promise((resolve) => {
      resolveOldPage = resolve;
    });
    mocks.get.mockImplementation((url, config = {}) => {
      if (
        url === endpoints.runTests.previewExecutions("run-1") &&
        config.params?.cursor === "execution-next"
      ) {
        return oldPage;
      }
      return originalImplementation(url, config);
    });

    render(<SimulationTestMode variables={[]} />);
    const input = await screen.findByPlaceholderText("Search simulations...");
    fireEvent.mouseDown(input);
    fireEvent.change(input, { target: { value: "Run one" } });
    fireEvent.click(await screen.findByRole("option", { name: /Run one/ }));

    expect(
      await screen.findByText("1 of 2 execution runs loaded"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Load more runs" }));
    expect(screen.getByRole("button", { name: "Loading…" })).toBeDisabled();

    const clearButton = input
      .closest(".MuiAutocomplete-root")
      .querySelector('button[title="Clear"]');
    fireEvent.click(clearButton);
    await waitFor(() => expect(input).toHaveValue(""));
    fireEvent.mouseDown(input);
    fireEvent.change(input, { target: { value: "Run two" } });
    fireEvent.click(await screen.findByRole("option", { name: /Run two/ }));

    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: "Load more runs" }),
      ).toBeEnabled();
    });

    await act(async () => {
      resolveOldPage({
        data: exactPage({
          results: [execution("execution-2")],
          total: 2,
          loaded: 2,
        }),
      });
      await Promise.resolve();
    });
    expect(
      screen.getByRole("button", { name: "Load more runs" }),
    ).toBeEnabled();
  });

  it("clears a stale call load-more spinner when the execution changes", async () => {
    render(<SimulationTestMode initialRunTestId="run-1" variables={[]} />);
    expect(await screen.findByText(/1 of 2 loaded/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Load more runs" }));
    expect(
      await screen.findByText("2 of 2 execution runs loaded"),
    ).toBeInTheDocument();

    const originalImplementation = mocks.get.getMockImplementation();
    let resolveOldPage;
    const oldPage = new Promise((resolve) => {
      resolveOldPage = resolve;
    });
    mocks.get.mockImplementation((url, config = {}) => {
      if (
        url === endpoints.testExecutions.previewCalls("execution-1") &&
        config.params?.cursor === "call-next"
      ) {
        return oldPage;
      }
      return originalImplementation(url, config);
    });

    fireEvent.click(screen.getByRole("button", { name: "Load more calls" }));
    expect(screen.getByRole("button", { name: "Loading…" })).toBeDisabled();

    const comboBoxes = screen.getAllByRole("combobox");
    fireEvent.mouseDown(comboBoxes[1]);
    fireEvent.click(await screen.findByRole("option", { name: /Run 2/ }));

    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: "Load more calls" }),
      ).toBeEnabled();
    });

    await act(async () => {
      resolveOldPage({
        data: exactPage({
          results: [call("call-2")],
          total: 2,
          loaded: 2,
        }),
      });
      await Promise.resolve();
    });
    expect(
      screen.getByRole("button", { name: "Load more calls" }),
    ).toBeEnabled();
  });
});

describe("SimulationTestMode transcript values", () => {
  beforeEach(() => {
    mocks.get.mockReset();
    mocks.post.mockReset();
    installInitialResponses();
    const original = mocks.get.getMockImplementation();
    mocks.get.mockImplementation((url, config) =>
      url === endpoints.runTests.callExecutionDetail("call-1")
        ? Promise.resolve({
            data: {
              ...call("call-1"),
              simulation_call_type: "text",
              transcript: [
                {
                  role: "user",
                  content: "Where is order 2?\nIt was due Monday.",
                },
                { role: "assistant", content: "Order 2 ships today." },
                { role: "user", content: "Thanks." },
              ],
            },
          })
        : original(url, config),
    );
  });

  it("keeps the joined value, and shows each message on its own with no tooltip when expanded", async () => {
    render(
      <SimulationTestMode initialRunTestId="run-1" variables={["output"]} />,
    );
    const row = (await screen.findByText("call.user_chat_transcript"))
      .parentElement;
    const cell = within(row).getByText(
      '"Where is order 2? It was due Monday. Thanks."',
    );

    fireEvent.click(cell);

    expect(
      within(row).getByText("Where is order 2? It was due Monday."),
    ).toBeInTheDocument();
    expect(within(row).getByText("Thanks.")).toBeInTheDocument();

    fireEvent.mouseOver(cell);
    await new Promise((resolve) => setTimeout(resolve, 400));
    expect(screen.queryByRole("tooltip")).toBeNull();
  });
});
