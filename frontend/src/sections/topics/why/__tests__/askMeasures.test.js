import { describe, expect, it } from "vitest";
import { askMeasureRequest, askMeasures } from "../askMeasures";
import { explanation } from "./whyFixtures";

const run = (taskId, items) => ({ taskId, items });
const item = (configId, question, labels) => ({ configId, question, labels });

describe("askMeasures", () => {
  it("lists each recent question once, by its No or else its first answer", () => {
    const runs = [
      run("t2", [
        item("c1", "Did the agent resolve it?", ["Yes", "No"]),
        item("c2", "Which plan?", ["Free", "Pro"]),
      ]),
      // An older run of the same question is not listed again.
      run("t1", [item("c3", "Did the agent resolve it?", ["Yes", "No"])]),
    ];
    expect(askMeasures(runs)).toEqual([
      {
        type: "ask_answer",
        id: "t2:c1:No",
        taskId: "t2",
        configId: "c1",
        answer: "No",
        label: "“Did the agent resolve it?” · No",
        days: null,
        rows: null,
      },
      {
        type: "ask_answer",
        id: "t2:c2:Free",
        taskId: "t2",
        configId: "c2",
        answer: "Free",
        label: "“Which plan?” · Free",
        days: null,
        rows: null,
      },
    ]);
  });

  it("keeps to the newest few, and leaves out a question with no answer", () => {
    const runs = [
      run("t1", [item("c0", "No answers yet", [])]),
      ...[1, 2, 3, 4, 5].map((i) =>
        run(`t${i + 1}`, [item(`c${i}`, `Question ${i}`, ["Yes", "No"])]),
      ),
    ];
    const found = askMeasures(runs);
    expect(found).toHaveLength(4);
    expect(found.map((measure) => measure.label)).not.toContain(
      "“No answers yet” · ",
    );
    expect(askMeasures(null)).toEqual([]);
  });

  it("asks the answer's share over the days its run read", () => {
    // A topic's explanation of Dec 3–17 would miss a run whose rows sit on
    // Dec 12–18: the question is asked over the run's own days.
    const saved = explanation();
    const [measure] = askMeasures([
      {
        ...run("t9", [item("c9", "Was it resolved?", ["Yes", "No"])]),
        window: {
          from: "2026-12-12T00:30:00Z",
          to: "2026-12-18T23:10:00Z",
        },
      },
    ]);
    expect(measure.days).toEqual({
      from: Date.parse("2026-12-12T00:30:00Z"),
      to: Date.parse("2026-12-18T23:10:00Z"),
    });
    expect(askMeasureRequest(saved, measure)).toEqual({
      project_id: "p1",
      metric: {
        type: "ask_answer",
        task_id: "t9",
        config_id: "c9",
        label: "No",
      },
      start: "2026-12-12T00:00:00.000Z",
      end: "2026-12-19T00:00:00.000Z",
      bucket: "hour",
    });
  });

  it("reads a question answered a few times an hour by whole days", () => {
    // 200 answers over 13 days are one to three an hour: hourly shares
    // jump from 0% to 50%, and a five-row first hour reads as a "rise".
    const saved = explanation();
    const [sparse] = askMeasures([
      {
        ...run("t5", [item("c5", "Was it resolved?", ["Yes", "No"])]),
        counts: { c5: { Yes: 170, No: 30, __error: 4 } },
        window: {
          from: "2026-12-06T10:20:00Z",
          to: "2026-12-19T18:00:00Z",
        },
      },
    ]);
    expect(sparse.rows).toBe(200);
    expect(askMeasureRequest(saved, sparse)).toMatchObject({
      start: "2026-12-06T00:00:00.000Z",
      end: "2026-12-20T00:00:00.000Z",
      bucket: "day",
    });
    // About 1,000 answers over a week are six an hour: still by the hour.
    const [busy] = askMeasures([
      {
        ...run("t6", [item("c6", "Was it resolved?", ["Yes", "No"])]),
        answered: 1000,
        window: {
          from: "2026-12-12T17:00:00Z",
          to: "2026-12-19T18:00:00Z",
        },
      },
    ]);
    expect(busy.rows).toBe(1000);
    expect(askMeasureRequest(saved, busy)).toMatchObject({
      start: "2026-12-12T17:00:00.000Z",
      end: "2026-12-19T18:00:00.000Z",
      bucket: "hour",
    });
  });

  it("asks the answer's share over the explanation's own days", () => {
    const saved = explanation();
    const [measure] = askMeasures([
      run("t9", [item("c9", "Was it resolved?", ["Yes", "No"])]),
    ]);
    expect(askMeasureRequest(saved, measure)).toEqual({
      project_id: "p1",
      metric: {
        type: "ask_answer",
        task_id: "t9",
        config_id: "c9",
        label: "No",
      },
      start: "2026-11-18T00:00:00+00:00",
      end: "2026-12-02T00:00:00+00:00",
      bucket: "hour",
    });
  });
});
