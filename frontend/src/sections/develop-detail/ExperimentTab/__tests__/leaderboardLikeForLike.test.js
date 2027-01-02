// IT-R3 G2 P1: the headline answers like for like and says ship or not.
import { describe, expect, it } from "vitest";
import {
  bestLikeForLike,
  coverageOf,
  headlineRank,
  shipLine,
} from "../leaderboardHeadline";
import { defaultPair, waitingNote } from "../LeaderboardAnswer";

const run = (label, rate, extra = {}) => ({
  run_id: `id-${label}`,
  label,
  experiment_id: `e${label[1]}`,
  experiment_ordinal: Number(label[1]),
  status: "Completed",
  dataset_version: { number: Number(label[1]) },
  progress: {
    done: label[1] === "1" ? 24 : 30,
    total: label[1] === "1" ? 24 : 30,
  },
  success_rate: { passed: Math.round(rate * 90), total: 90 },
  metrics: { cost_usd: 1 },
  ...extra,
});
const B = run("#2B", 0.656);
const D = run("#2D", 0.91);
const OLD = run("#1D", 0.915);
const numbers = {
  byRun: Object.fromEntries(
    [B, D, OLD].map((r) => [
      r.run_id,
      { rate: { rate: r.success_rate.passed / 90, n: 90 } },
    ]),
  ),
};

describe("like for like", () => {
  it("a run on another dataset version is partial", () => {
    expect(coverageOf(OLD, B)).toMatchObject({
      sameVersion: false,
      full: false,
      likeForLike: false,
      version: 1,
    });
    expect(coverageOf(D, B).likeForLike).toBe(true);
    expect(headlineRank(D, B, true)).toBe(0);
    expect(headlineRank(OLD, B, true)).toBe(1);
    expect(headlineRank(D, B, false)).toBeNull();
  });

  it("headlines the full-coverage best over a better partial run", () => {
    const pair = defaultPair(numbers, [B, D, OLD], B);
    expect(pair).toMatchObject({ candId: D.run_id, baseId: B.run_id });
  });

  it("follows two or more ticked runs", () => {
    const pair = defaultPair(
      numbers,
      [B, D, OLD],
      B,
      new Set([OLD.run_id, B.run_id]),
    );
    expect(pair).toMatchObject({
      candId: OLD.run_id,
      baseId: B.run_id,
      kind: "selection",
    });
  });
});

describe("ship line (S6 copy)", () => {
  const rowLabel = (n) => `T${n}`;
  const cmp = (rows, deltaPts = 25.4) => ({ rows, deltaPts, partial: null });
  it("names the first task that got worse", () => {
    const s = shipLine(
      cmp([
        { id: "r1", n: 1, change: "better" },
        { id: "r25", n: 25, change: "worse" },
      ]),
      { cand: "#2D Claude Code", base: "#2B", rowLabel },
    );
    expect(s.text).toBe(
      "Don't ship #2D Claude Code yet: it fails T25, which #2B passes.",
    );
    expect(s).toMatchObject({ rowId: "r25", rowText: "Open T25" });
  });
  it("says no task got worse when none did", () => {
    const s = shipLine(cmp([{ id: "r1", n: 1, change: "better" }]), {
      cand: "#2D",
      base: "#2B",
      rowLabel,
    });
    expect(s.text).toBe("No task got worse.");
  });
  it("never says ship for a partial run or a run still going", () => {
    const rows = [
      { id: "r1", n: 1, change: "better" },
      { id: "r30", n: 30, change: "not_run", missing: "candidate" },
    ];
    expect(
      shipLine(cmp(rows), {
        cand: "#1D",
        base: "#2B",
        rowLabel,
        partial: true,
        total: 30,
      }).text,
    ).toBe(
      "No task got worse on the 1 it ran: run it on all 30 before you ship.",
    );
    expect(
      shipLine(
        { ...cmp(rows), partial: { scored: 1, total: 2 } },
        {
          cand: "#1D",
          base: "#2B",
          rowLabel,
        },
      ),
    ).toBeNull();
  });
});

describe("waiting runs (P2)", () => {
  it("says the experiment waits, never a verdict", () => {
    const w = (l) => ({
      run_id: l,
      label: l,
      experiment_id: "e4",
      experiment_ordinal: 4,
      status: "WaitingForResults",
      progress: { done: 0, total: 30 },
    });
    expect(waitingNote([w("#4A"), w("#4B"), w("#4C")])).toBe(
      "#4 waits for your terminal (3 runs).",
    );
    expect(waitingNote([w("#4A")])).toBe("#4A waits for your terminal.");
    expect(waitingNote([B])).toBeNull();
  });
});

describe("SDK upload content-equivalent dataset versions", () => {
  it("treats distinct version numbers with matching content_hash as sameVersion and likeForLike", () => {
    const hash = "a".repeat(64);
    const uploadV1 = run("#1", 0.8, {
      dataset_version: { id: "ver-1", number: 1, content_hash: hash },
    });
    const uploadV2 = run("#2", 0.9, {
      dataset_version: { id: "ver-2", number: 2, content_hash: hash },
    });
    const editedV3 = run("#3", 0.95, {
      dataset_version: { id: "ver-3", number: 3, content_hash: "b".repeat(64) },
    });

    expect(coverageOf(uploadV2, uploadV1)).toMatchObject({
      sameVersion: true,
      full: true,
      likeForLike: true,
    });
    expect(coverageOf(editedV3, uploadV1)).toMatchObject({
      sameVersion: false,
      likeForLike: false,
    });
  });

  it("treats differing content_hash without version numbers as distinct versions and protects baseline-compatible runs", () => {
    const base = run("#1", 0.6, {
      dataset_version: { id: "ver-a", content_hash: "c".repeat(64) },
      progress: { done: 10, total: 10 },
      success_rate: { passed: 6, total: 10 },
    });
    const sameHashBetter = run("#2", 0.8, {
      dataset_version: { id: "ver-b", content_hash: "c".repeat(64) },
      progress: { done: 10, total: 10 },
      success_rate: { passed: 8, total: 10 },
    });
    const diffHashHigher = run("#3", 1.0, {
      dataset_version: { id: "ver-other", content_hash: "d".repeat(64) },
      progress: { done: 10, total: 10 },
      success_rate: { passed: 10, total: 10 },
    });
    const rateOf = (r) =>
      r.success_rate
        ? {
            rate: r.success_rate.passed / r.success_rate.total,
            passed: r.success_rate.passed,
            total: r.success_rate.total,
          }
        : null;

    expect(coverageOf(diffHashHigher, base)).toMatchObject({
      sameVersion: false,
      likeForLike: false,
    });
    expect(coverageOf(sameHashBetter, base)).toMatchObject({
      sameVersion: true,
      likeForLike: true,
    });
    expect(
      bestLikeForLike([base, sameHashBetter, diffHashHigher], rateOf, base)
        ?.label,
    ).toBe("#2");
  });
});

describe("bestLikeForLike ranking", () => {
  const rateFromSuccess = (r) =>
    r.success_rate
      ? {
          rate: r.success_rate.passed / r.success_rate.total,
          passed: r.success_rate.passed,
          total: r.success_rate.total,
        }
      : null;

  it("lets a partly scored 90% run (99/100) beat a fully scored 10% run (100/100)", () => {
    const hash = "e".repeat(64);
    const partlyScored = run("#1", 0.9, {
      dataset_version: { id: "ver-1", number: 1, content_hash: hash },
      progress: { done: 100, total: 100 },
      success_rate: { passed: 89, total: 99 },
    });
    const fullyScored = run("#2", 0.1, {
      dataset_version: { id: "ver-1", number: 1, content_hash: hash },
      progress: { done: 100, total: 100 },
      success_rate: { passed: 10, total: 100 },
    });
    const rateOf = (r) =>
      r.run_id === partlyScored.run_id
        ? { rate: 0.9, n: 99, total: 99 }
        : { rate: 0.1, n: 100, total: 100 };

    expect(
      bestLikeForLike([partlyScored, fullyScored], rateOf, null),
    ).toMatchObject({ label: "#1", rate: 0.9 });
    expect(
      bestLikeForLike([partlyScored, fullyScored], rateOf, fullyScored),
    ).toMatchObject({ label: "#1", rate: 0.9 });
  });

  it("lets full 12-row runs beat a later 5-row sample run when no baseline is pinned", () => {
    const fullBest = run("#1", 0.92, {
      ordinal: 1,
      dataset_version: {
        id: "ver-full",
        number: 1,
        content_hash: "f".repeat(64),
      },
      progress: { done: 12, total: 12 },
      success_rate: { passed: 11, total: 12 },
    });
    const fullOther = run("#2", 0.58, {
      ordinal: 2,
      dataset_version: {
        id: "ver-full",
        number: 1,
        content_hash: "f".repeat(64),
      },
      progress: { done: 12, total: 12 },
      success_rate: { passed: 7, total: 12 },
    });
    const laterSample = run("#3", 0.2, {
      ordinal: 3,
      dataset_version: {
        id: "ver-sample",
        number: 2,
        content_hash: "1".repeat(64),
      },
      progress: { done: 5, total: 5 },
      success_rate: { passed: 1, total: 5 },
    });

    const best = bestLikeForLike(
      [fullBest, fullOther, laterSample],
      rateFromSuccess,
      null,
    );
    expect(best?.label).toBe("#1");
    expect(best?.rule).toBe(
      "Best = the highest success rate among finished runs.",
    );
  });

  it("keeps a completed native run scored via rateOf eligible when catalog success_rate is null", () => {
    const hash = "2".repeat(64);
    const nativeMatrixScored = run("#1", 0.9, {
      dataset_version: { id: "ver-cur", number: 1, content_hash: hash },
      progress: { done: 10, total: 10 },
      success_rate: null,
    });
    const catalogLow = run("#2", 0.1, {
      dataset_version: { id: "ver-cur", number: 1, content_hash: hash },
      progress: { done: 10, total: 10 },
      success_rate: { passed: 1, total: 10 },
    });
    const rateOf = (r) =>
      r.run_id === nativeMatrixScored.run_id
        ? { rate: 0.9, passed: 9, total: 10 }
        : rateFromSuccess(r);

    expect(
      bestLikeForLike([nativeMatrixScored, catalogLow], rateOf, null)?.label,
    ).toBe("#1");
    expect(
      bestLikeForLike([nativeMatrixScored, catalogLow], rateOf, catalogLow)
        ?.label,
    ).toBe("#1");
  });
});
