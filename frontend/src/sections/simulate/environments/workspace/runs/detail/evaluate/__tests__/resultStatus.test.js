import { describe, expect, it } from "vitest";

import {
  RESULT_STATUS,
  RESULT_STATUS_LABEL,
  resultStatusOf,
  statusDotOf,
} from "../resultStatus";
import { ERROR_ANSWER } from "src/sections/projects/LLMTracing/InstantEval/instantEvalAnswers";

import { leftUnreadRow, markOfRow, statusLineOf, tallyOf } from "../askModel";

const label = (ask, read) => RESULT_STATUS_LABEL[resultStatusOf(ask, read)];

describe("resultStatusOf", () => {
  it("reads a running ask as Answering", () => {
    expect(label({ status: "running" })).toBe("Answering");
  });

  it("reads a finished ask as Completed, even with mixed answers", () => {
    expect(
      label({ status: "finished", results: [] }, { read: 47, errors: 3 }),
    ).toBe("Completed");
  });

  it("reads an ask the person stopped as Stopped", () => {
    expect(label({ status: "stopped", stop_cause: "person" })).toBe("Stopped");
  });

  // The system's causes (ask_engine `_stop` and `_close_unrun`): credits ran
  // out, usage was denied, or the job was cut off.
  it.each(["credits", "denied", "job_ended", "queue_refused", "not_run", ""])(
    "reads an ask stopped on %j as Interrupted",
    (cause) => {
      expect(label({ status: "stopped", stop_cause: cause })).toBe(
        "Interrupted",
      );
    },
  );

  it("reads a finished ask whose every read trial errored as Failed", () => {
    expect(
      label({ status: "finished", results: [] }, { read: 4, errors: 4 }),
    ).toBe("Failed");
  });

  it("pulses blue while answering and greys every settled state", () => {
    expect(statusDotOf(RESULT_STATUS.ANSWERING)).toEqual({
      status: "running",
      role: "info",
    });
    expect(statusDotOf(RESULT_STATUS.COMPLETED).role).toBe("neutral");
    expect(statusDotOf(RESULT_STATUS.STOPPED).role).toBe("neutral");
    expect(statusDotOf(RESULT_STATUS.INTERRUPTED).role).toBe("neutral");
  });
});

describe("statusLineOf", () => {
  // 54 requested: 7 with nothing to read, 18 read so far.
  const tally = tallyOf({
    requested: 54,
    answered: 17,
    grading_error: 1,
    unmeasured: 7,
    pending: 29,
    rate: { answered: 17, labels: {} },
  });

  it("counts the trials read out of those there is something to read in", () => {
    expect(statusLineOf(RESULT_STATUS.ANSWERING, tally)).toBe(
      "Answering… 18 of 47 trials",
    );
    expect(statusLineOf(RESULT_STATUS.STOPPED, tally)).toBe(
      "Stopped · 18 of 47 trials read",
    );
    expect(statusLineOf(RESULT_STATUS.INTERRUPTED, tally)).toBe(
      "Interrupted · 18 of 47 trials read",
    );
  });

  it("says how long a completed ask took", () => {
    expect(statusLineOf(RESULT_STATUS.COMPLETED, tally, 28000)).toBe(
      "Completed · 18 trials read in 28 s",
    );
  });
});

describe("rows the system cut off", () => {
  // 10 requested: 6 answered, 1 judge error, 1 lost worker, 2 closed unread
  // when the job ended.
  const counts = {
    requested: 10,
    answered: 6,
    grading_error: 1,
    infrastructure_error: 3,
    rate: { answered: 6, labels: {} },
  };
  const rows = [
    ...Array.from({ length: 6 }, () => ({ state: "answered", answer: "Yes" })),
    { state: "grading_error", cause: "" },
    { state: "infrastructure_error", cause: "worker_died" },
    { state: "infrastructure_error", cause: "job_ended" },
    { state: "infrastructure_error", cause: "job_ended" },
  ];

  it("counts them as left unread, not as grading errors", () => {
    const tally = tallyOf(counts, rows);
    expect(tally.errors).toBe(2);
    expect(tally.cancelled).toBe(2);
    expect(tally.done).toBe(8);
  });

  it("keeps the server's counts when no rows are given", () => {
    const tally = tallyOf(counts);
    expect(tally.errors).toBe(4);
    expect(tally.cancelled).toBe(0);
  });

  it("marks them as unread squares, and a lost worker's row as an error", () => {
    expect(markOfRow(rows[8])).toBeNull();
    expect(leftUnreadRow(rows[8])).toBe(true);
    expect(markOfRow(rows[7])).toBe(ERROR_ANSWER);
    expect(leftUnreadRow(rows[7])).toBe(false);
    expect(leftUnreadRow({ state: "cancelled" })).toBe(true);
  });
});
