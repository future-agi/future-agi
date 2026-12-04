import { describe, it, expect } from "vitest";

import {
  RUNNING_POLL_MS,
  askPollInterval,
  asksPollInterval,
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
