import { describe, it, expect } from "vitest";

import {
  RUNNING_POLL_MS,
  askPollInterval,
  asksPollInterval,
  launchBodyOf,
  stillLanding,
} from "../runAsks";

// An ask's summary and detail both carry `pending`: rows not yet closed, over
// every question. A stopped ask's claimed rows still land, so the page reads
// until `pending` is 0, not until the status leaves running.
describe("stillLanding", () => {
  it("holds while the ask answers", () => {
    expect(stillLanding({ status: "running", pending: 3 })).toBe(true);
    expect(stillLanding({ status: "running", pending: 0 })).toBe(true);
  });

  it("holds for a stopped ask whose claimed rows are still pending", () => {
    expect(stillLanding({ status: "stopped", pending: 2 })).toBe(true);
  });

  it("ends once nothing is pending and the ask no longer answers", () => {
    expect(stillLanding({ status: "stopped", pending: 0 })).toBe(false);
    expect(stillLanding({ status: "finished", pending: 0 })).toBe(false);
    expect(stillLanding(undefined)).toBe(false);
  });
});

describe("askPollInterval", () => {
  it("reads a stopped ask again while rows are pending, and stops after", () => {
    expect(askPollInterval({ status: "stopped", pending: 2 })).toBe(
      RUNNING_POLL_MS,
    );
    expect(askPollInterval({ status: "stopped", pending: 0 })).toBe(false);
    expect(askPollInterval(undefined)).toBe(false);
  });
});

describe("asksPollInterval", () => {
  const page = (...results) => ({ results });

  it("reads the list again while any shown ask has rows to land", () => {
    expect(
      asksPollInterval({
        pages: [
          page({ status: "finished", pending: 0 }),
          page({ status: "stopped", pending: 1 }),
        ],
      }),
    ).toBe(RUNNING_POLL_MS);
  });

  it("stops when every shown ask is settled, or nothing is loaded", () => {
    expect(
      asksPollInterval({
        pages: [page({ status: "stopped", pending: 0 })],
      }),
    ).toBe(false);
    expect(asksPollInterval(undefined)).toBe(false);
  });
});

describe("launchBodyOf", () => {
  const body = { selection: { kind: "runs" }, questions: [] };
  const check = {
    requested: 4,
    answers: 3,
    credits_estimate: 0.5,
    priced_by_use: [],
    launchKey: "key-1",
  };

  it("holds a typed ask to the check's trials and price", () => {
    expect(launchBodyOf(body, check)).toEqual({
      ...body,
      accepted: { requested: 4, credits_estimate: 0.5 },
      launch_key: "key-1",
    });
  });

  // A question priced by use has no price before it runs, so the launch is
  // held to the number of answers the check showed.
  it("holds an ask priced by use to the check's number of answers", () => {
    expect(
      launchBodyOf(body, {
        ...check,
        credits_estimate: null,
        priced_by_use: ["Task success v2"],
      }).accepted,
    ).toEqual({ requested: 4, credits_estimate: null, answers: 3 });
  });

  // The server refuses a launch of one of the run's own evals unless it gets
  // back each question's digest from the check.
  it("returns the check's digests for one of the run's own evals", () => {
    const own = {
      ...body,
      questions: [{ configured_eval: { name: "Tone", eval_config_id: "c1" } }],
    };
    expect(
      launchBodyOf(own, { ...check, questions: [{ fingerprint: "f1" }] })
        .accepted,
    ).toEqual({ requested: 4, credits_estimate: 0.5, fingerprints: ["f1"] });
  });

  // Without a digest for each question the launch goes without any, so the
  // server answers fingerprints_required and the page checks again.
  it.each([
    ["no questions", {}],
    ["a question with no digest", { questions: [{ name: "Tone" }] }],
    ["an empty digest", { questions: [{ fingerprint: "" }] }],
  ])("sends no digests when the check has %s", (_, shown) => {
    const own = {
      ...body,
      questions: [{ configured_eval: { name: "Tone", eval_config_id: "c1" } }],
    };
    expect(launchBodyOf(own, { ...check, ...shown }).accepted).toStrictEqual({
      requested: 4,
      credits_estimate: 0.5,
    });
  });

  it("sends no digests for a platform eval", () => {
    const platform = {
      ...body,
      questions: [{ configured_eval: { name: "Tone" } }],
    };
    expect(
      launchBodyOf(platform, { ...check, questions: [{ fingerprint: "f1" }] })
        .accepted,
    ).toEqual({ requested: 4, credits_estimate: 0.5 });
  });
});
