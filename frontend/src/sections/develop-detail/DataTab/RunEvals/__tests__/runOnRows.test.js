import { beforeEach, describe, expect, it, vi } from "vitest";

const mocks = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn() }));

vi.mock("src/utils/axios", async () => {
  const actual = await vi.importActual("src/utils/axios");
  return { ...actual, default: { get: mocks.get, post: mocks.post } };
});

import {
  orderByInputs,
  readDatasetColumns,
  startAfterInputs,
  startOnRows,
  startPicked,
  startedMessage,
} from "../runOnRows";

const prompt = {
  content: "Answer",
  field: "prompt-1",
  originType: "run_prompt",
  columnId: "answer",
  columnName: "Answer",
};
const evaluation = {
  content: "Quality",
  field: "eval-1",
  originType: "eval",
  columnId: "quality",
  columnName: "Quality",
};
const tone = {
  content: "Tone",
  field: "tone",
  originType: "classification",
  columnId: "tone",
  columnName: "Tone",
  dependsOn: ["answer"],
};
const route = {
  content: "Route",
  field: "route",
  originType: "conditional",
  columnId: "route",
  columnName: "Route",
  dependsOn: ["tone", "quality", "question"],
};

// What retrieve_run_prompt_column_config answers for a prompt with this text.
const promptSettings = (text) => ({
  data: {
    status: true,
    result: {
      config: {
        name: "Answer",
        model: "gpt-4o-mini",
        messages: [{ role: "user", content: [{ type: "text", text }] }],
        run_prompt_config: { model_type: "llm" },
      },
    },
  },
});
const urls = () => mocks.post.mock.calls.map(([url]) => url);

beforeEach(() => {
  mocks.get.mockReset();
  mocks.get.mockResolvedValue(promptSettings("Answer {{Question}}"));
  mocks.post.mockReset();
  mocks.post.mockResolvedValue({ data: { status: true, result: {} } });
});

describe("startOnRows", () => {
  it("never sends a run without rows: that would be the whole column", async () => {
    expect(await startOnRows([tone, prompt, evaluation], [])).toEqual({
      started: [],
      refused: [],
    });
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it("names the rows in every request", async () => {
    await startOnRows([tone, route, prompt, evaluation], ["r1"]);

    expect(mocks.post).toHaveBeenCalledTimes(4);
    mocks.post.mock.calls.forEach(([, body]) =>
      expect(body.row_ids).toEqual(["r1"]),
    );
  });
});

describe("orderByInputs", () => {
  it("puts a column after the picked columns it reads", () => {
    expect(orderByInputs([route, tone, prompt, evaluation])).toEqual({
      first: [prompt, evaluation],
      later: [
        { item: tone, inputs: [prompt] },
        { item: route, inputs: [tone, evaluation] },
      ],
    });
  });

  it("does not wait for a column that is not picked", () => {
    expect(orderByInputs([tone, route])).toEqual({
      first: [tone],
      later: [{ item: route, inputs: [tone] }],
    });
  });

  it("still runs columns that read each other or themselves", () => {
    const a = { ...tone, columnId: "a", dependsOn: ["b"] };
    const b = { ...tone, columnId: "b", dependsOn: ["a", "b"] };
    expect(orderByInputs([a, b])).toEqual({
      first: [a],
      later: [{ item: b, inputs: [a] }],
    });
  });

  it("lets no two columns wait for each other, also behind a third", () => {
    const a = { ...tone, columnId: "a", dependsOn: ["answer", "b"] };
    const b = { ...tone, columnId: "b", dependsOn: ["a"] };
    expect(orderByInputs([a, b, prompt])).toEqual({
      first: [prompt],
      later: [
        { item: a, inputs: [prompt] },
        { item: b, inputs: [a] },
      ],
    });
  });

  it("puts a column that reads an eval's reasons after that eval", () => {
    const quality = { ...evaluation, reasonColumnId: "quality-reason" };
    const topic = { ...tone, dependsOn: ["quality-reason", "quality"] };
    expect(orderByInputs([topic, quality])).toEqual({
      first: [quality],
      later: [{ item: topic, inputs: [quality] }],
    });
  });

  it("starts an eval of the whole row before what reads that eval", () => {
    const quality = { ...evaluation, dependsOn: ["tone"], surelyReads: [] };
    const topic = { ...tone, dependsOn: ["quality"] };
    const safety = {
      ...evaluation,
      field: "eval-2",
      columnId: "safety",
      dependsOn: ["tone"],
    };
    expect(orderByInputs([safety, topic, quality])).toEqual({
      first: [quality],
      later: [
        { item: topic, inputs: [quality] },
        { item: safety, inputs: [topic] },
      ],
    });
  });

  it("puts an eval of the whole row after a column that does not read it", () => {
    const quality = { ...evaluation, dependsOn: ["tone"], surelyReads: [] };
    const topic = { ...tone, dependsOn: ["question"] };
    expect(orderByInputs([quality, topic])).toEqual({
      first: [topic],
      later: [{ item: quality, inputs: [topic] }],
    });
  });

  it("holds back what reads one of two columns that read each other", () => {
    const a = { ...tone, columnId: "a", dependsOn: ["b"] };
    const b = { ...tone, columnId: "b", dependsOn: ["a"] };
    const reader = { ...evaluation, dependsOn: ["a"] };
    expect(orderByInputs([reader, a, b])).toEqual({
      first: [a],
      later: [
        { item: reader, inputs: [a] },
        { item: b, inputs: [a] },
      ],
    });
  });
});

describe("startPicked", () => {
  const readsAnswer = { ...evaluation, dependsOn: ["answer"] };
  const category = { ...tone, dependsOn: ["question"] };

  it("holds an eval back until the prompt it scores has its answers", async () => {
    const { started, refused, later } = await startPicked(
      [readsAnswer, prompt],
      ["r1"],
    );

    expect(urls()).toEqual(["/model-hub/run-prompt-for-rows/"]);
    expect(started[0].items).toEqual([
      { ...prompt, dependsOn: [], surelyReads: [] },
    ]);
    expect(refused).toEqual([]);
    expect(later.map(({ item }) => item)).toEqual([readsAnswer]);
  });

  it("runs a prompt before its eval, whatever a longer tag is called", async () => {
    mocks.get.mockResolvedValue(promptSettings("Reach {{Expected Quality}}"));

    const { later } = await startPicked([readsAnswer, prompt], ["r1"]);

    expect(urls()).toEqual(["/model-hub/run-prompt-for-rows/"]);
    expect(later.map(({ item }) => item)).toEqual([readsAnswer]);
  });

  it("holds a prompt back until the column in its text is computed", async () => {
    mocks.get.mockResolvedValue(
      promptSettings("Write a reply for a {{ Tone | lower }} ticket"),
    );

    const { later } = await startPicked([prompt, category], ["r1"]);

    expect(mocks.get.mock.calls).toEqual([
      [
        "/model-hub/develops/retrieve_run_prompt_column_config/",
        { params: { column_id: "answer" } },
      ],
    ]);
    expect(urls()).toEqual(["/model-hub/columns/tone/rerun-operation/"]);
    expect(
      later.map(({ item, inputs }) => [
        item.content,
        inputs.map((input) => input.content),
      ]),
    ).toEqual([["Answer", ["Tone"]]]);
  });

  it("holds a prompt back until the reasons in its text are written", async () => {
    mocks.get.mockResolvedValue(promptSettings("Shorten {{Why it failed}}"));
    const quality = {
      ...evaluation,
      reasonColumnId: "quality-reason",
      reasonColumnName: "Why it failed",
    };

    const { later } = await startPicked([prompt, quality], ["r1"]);

    expect(urls()).toEqual(["/model-hub/evaluate-rows/"]);
    expect(later.map(({ inputs }) => inputs)).toEqual([[quality]]);
  });

  it("asks for no settings when nothing else could be the input", async () => {
    await startPicked([prompt], ["r1"]);

    expect(mocks.get).not.toHaveBeenCalled();
    expect(urls()).toEqual(["/model-hub/run-prompt-for-rows/"]);
  });

  it("runs neither a prompt it can't read nor what reads that prompt", async () => {
    const error = { statusCode: 500, result: "Something went wrong" };
    mocks.get.mockRejectedValue(error);

    const { started, refused, later } = await startPicked(
      [prompt, category, readsAnswer],
      ["r1"],
    );

    expect(urls()).toEqual(["/model-hub/columns/tone/rerun-operation/"]);
    expect(started.map(({ items }) => items)).toEqual([[category]]);
    expect(later).toEqual([]);
    expect(refused[0]).toEqual({ items: [prompt], error });
    expect(refused[1].items).toEqual([readsAnswer]);
    expect(refused[1].error.message).toBe("Answer did not start.");
  });

  it("refuses what reads a column the server refused, also further down", async () => {
    mocks.post.mockImplementation((url) =>
      url === "/model-hub/run-prompt-for-rows/"
        ? Promise.reject({ statusCode: 400, result: "Model not available" })
        : Promise.resolve({ data: { status: true, result: {} } }),
    );
    const other = { ...evaluation, field: "eval-2", columnId: "other" };

    const { started, refused, later } = await startPicked(
      [prompt, tone, readsAnswer, { ...route, dependsOn: ["tone"] }, other],
      ["r1"],
    );

    expect(started.map(({ items }) => items)).toEqual([[other]]);
    expect(later).toEqual([]);
    expect(refused).toHaveLength(2);
    expect(refused[1].items.map((item) => item.content)).toEqual([
      "Tone",
      "Quality",
      "Route",
    ]);
    expect(refused[1].error.message).toBe("Answer did not start.");
  });
});

describe("startAfterInputs", () => {
  const run = async (statuses, later = [{ item: tone, inputs: [prompt] }]) => {
    const seen = [...statuses];
    const answers = [];
    const readColumns = vi.fn(async () => {
      const status = seen.length > 1 ? seen.shift() : seen[0];
      if (status instanceof Error) throw status;
      return [
        { id: "answer", status },
        { id: "other", status: "Running" },
      ];
    });
    await startAfterInputs({
      later,
      rowIds: ["r1"],
      readColumns,
      onAnswer: (answer) => answers.push(answer),
      wait: async () => {},
    });
    return { answers, reads: readColumns.mock.calls.length };
  };

  it("starts once the column it reads has stopped, also when cells failed", async () => {
    const { answers, reads } = await run([
      "Running",
      "Queued",
      "PartialCompleted",
    ]);

    expect(reads).toBe(3);
    expect(mocks.post).toHaveBeenCalledTimes(1);
    expect(answers[0].started[0].items).toEqual([tone]);
  });

  it("gives a run that has not begun yet time to show", async () => {
    const { reads } = await run([
      "Completed",
      "Completed",
      "Running",
      "Completed",
    ]);

    expect(reads).toBe(4);
    expect(mocks.post).toHaveBeenCalledTimes(1);
  });

  it("starts what is ready at the same time together", async () => {
    const second = { ...evaluation, content: "Safety", field: "eval-2" };
    const { answers, reads } = await run(
      ["Running", "Completed"],
      [
        { item: evaluation, inputs: [prompt] },
        { item: second, inputs: [prompt] },
        { item: tone, inputs: [prompt] },
      ],
    );

    expect(reads).toBe(2);
    expect(answers).toHaveLength(1);
    expect(mocks.post.mock.calls).toEqual([
      [
        "/model-hub/evaluate-rows/",
        {
          user_eval_metric_ids: ["eval-1", "eval-2"],
          row_ids: ["r1"],
          selected_all_rows: false,
        },
      ],
      [
        "/model-hub/columns/tone/rerun-operation/",
        { operation_type: "classify", row_ids: ["r1"] },
      ],
    ]);
  });

  it("waits for a column it started itself before the next one", async () => {
    const statuses = [
      { answer: "Running" },
      { answer: "Completed" },
      { answer: "Completed", tone: "Running" },
      { answer: "Completed", tone: "Running" },
      { answer: "Completed", tone: "Completed" },
    ];
    const startedAt = [];
    let reads = 0;
    await startAfterInputs({
      later: [
        { item: tone, inputs: [prompt] },
        { item: route, inputs: [tone] },
      ],
      rowIds: ["r1"],
      readColumns: async () => {
        reads += 1;
        return Object.entries(statuses[reads - 1]).map(([id, status]) => ({
          id,
          status,
        }));
      },
      onAnswer: ({ started }) =>
        startedAt.push([started[0].items[0].content, reads]),
      wait: async () => {},
    });

    expect(startedAt).toEqual([
      ["Tone", 2],
      ["Route", 5],
    ]);
  });

  it("goes on after one failed read, and stops after several", async () => {
    const offline = new Error("offline");
    const once = await run([offline, "Running", "Completed"]);
    expect(once.answers[0].started[0].items).toEqual([tone]);

    mocks.post.mockClear();
    const often = await run([offline]);
    expect(often.reads).toBe(3);
    expect(often.answers).toEqual([
      { started: [], refused: [{ items: [tone], error: offline }] },
    ]);
    expect(mocks.post).not.toHaveBeenCalled();
  });

  it("does not run what reads a column that was refused", async () => {
    const error = { statusCode: 404, result: "Row not found" };
    mocks.post.mockRejectedValue(error);
    const { answers } = await run(
      ["Running", "Completed"],
      [
        { item: tone, inputs: [prompt] },
        { item: route, inputs: [tone] },
      ],
    );

    expect(answers).toHaveLength(1);
    expect(answers[0].refused[0]).toEqual({ items: [tone], error });
    expect(answers[0].refused[1].items).toEqual([route]);
    expect(answers[0].refused[1].error.message).toBe("Tone did not start.");
    expect(mocks.post).toHaveBeenCalledTimes(1);
  });

  it("gives up on a column that never stops, without running its reader", async () => {
    const { answers } = await run(["Running"]);

    expect(answers).toHaveLength(1);
    expect(answers[0].refused[0].items).toEqual([tone]);
    expect(answers[0].refused[0].error.message).toBe(
      "Answer is still running.",
    );
    expect(mocks.post).not.toHaveBeenCalled();
  });
});

describe("readDatasetColumns", () => {
  it("reads two rows: the server counts the dataset for each one-row read", async () => {
    const columns = [{ id: "answer", status: "Running" }];
    mocks.get.mockResolvedValue({
      data: { status: true, result: { column_config: columns } },
    });

    expect(await readDatasetColumns("d1")).toEqual(columns);
    expect(mocks.get.mock.calls[0][1].params).toMatchObject({
      current_page_index: 0,
      page_size: 2,
    });
  });
});

describe("startedMessage", () => {
  const started = (...results) => results.map((result) => ({ result }));

  it("counts cells only when every answer names them", () => {
    const rerun = { column_id: "tone", rows: 2 };
    expect(startedMessage(started(rerun), 2)).toBe("Running 2 cells");
    expect(
      startedMessage(started(rerun, { ...rerun, column_id: "route" }), 2),
    ).toBe("Running 4 cells");
    // evaluate-rows and run-prompt-for-rows answer no number.
    expect(startedMessage(started(rerun, { success: "queued" }), 2)).toBe(
      "Running on 2 rows",
    );
    expect(startedMessage(started({ success: "queued" }), 1)).toBe(
      "Running on 1 row",
    );
  });

  it("counts a prompt's evals that were also picked once", () => {
    expect(
      startedMessage(
        started(
          { columns: ["answer", "quality"], rows: 3, cells: 6 },
          { columns: ["quality"], rows: 3, cells: 3 },
        ),
        3,
      ),
    ).toBe("Running 6 cells");
  });
});
