import { describe, expect, it } from "vitest";
import {
  assignCompetitionRanks,
  competitionRank,
  rankOnMetric,
  TIE_RANKING_ALGORITHM,
} from "../boardStats";
import { rankRows } from "../leaderboardModel";
import { normalizeBoardRanks } from "../useLeaderboards";

describe("leaderboard tie ranking parity (board vs run drawer)", () => {
  it("documents competition ranking as the single canonical algorithm", () => {
    expect(TIE_RANKING_ALGORITHM).toBe("competition");
  });

  it("assigns identical competition ranks for descending metrics with ties", () => {
    const def = { key: "accuracy", higher_is_better: true };
    const input = [
      { run_id: "r1", label: "#1", dataset: "ds", values: { accuracy: 0.9 } },
      { run_id: "r2", label: "#2", dataset: "ds", values: { accuracy: 0.9 } },
      { run_id: "r3", label: "#3", dataset: "ds", values: { accuracy: 0.75 } },
      { run_id: "r4", label: "#4", dataset: "ds", values: { accuracy: 0.75 } },
      { run_id: "r5", label: "#5", dataset: "ds", values: { accuracy: 0.5 } },
    ];
    const { rows } = rankRows(input, { column: "accuracy", dir: "desc" });
    expect(rows.map((r) => [r.run_id, r.rank])).toEqual([
      ["r1", 1],
      ["r2", 1],
      ["r3", 3],
      ["r4", 3],
      ["r5", 5],
    ]);

    const values = rows.map((r) => r.values.accuracy);
    for (const row of rows) {
      expect(row.rank).toBe(rankOnMetric(def, row.values.accuracy, values));
    }
  });

  it("assigns identical competition ranks for ascending (lower-is-better) metrics with ties", () => {
    const def = { key: "latency_ms", higher_is_better: false };
    const input = [
      { run_id: "a", label: "#1", dataset: "ds", values: { latency_ms: 120 } },
      { run_id: "b", label: "#2", dataset: "ds", values: { latency_ms: 120 } },
      { run_id: "c", label: "#3", dataset: "ds", values: { latency_ms: 200 } },
      { run_id: "d", label: "#4", dataset: "ds", values: { latency_ms: 350 } },
    ];
    const { rows } = rankRows(input, { column: "latency_ms", dir: "asc" });
    expect(rows.map((r) => [r.run_id, r.rank])).toEqual([
      ["a", 1],
      ["b", 1],
      ["c", 3],
      ["d", 4],
    ]);

    const values = rows.map((r) => r.values.latency_ms);
    for (const row of rows) {
      expect(row.rank).toBe(rankOnMetric(def, row.values.latency_ms, values));
    }
  });

  it("normalizes sequential server ranks on read so board and drawer never disagree on ties", () => {
    const serverPayload = {
      definition: { sort: { column: "tone", dir: "desc" } },
      columns: [{ key: "tone", higher_is_better: true }],
      rows: [
        { run_id: "r1", rank: 1, values: { tone: 0.85 } },
        { run_id: "r2", rank: 2, values: { tone: 0.85 } },
        { run_id: "r3", rank: 3, values: { tone: 0.7 } },
      ],
    };

    const normalized = normalizeBoardRanks(serverPayload);
    expect(normalized.rows.map((r) => r.rank)).toEqual([1, 1, 3]);

    const values = normalized.rows.map((r) => r.values.tone);
    expect(
      rankOnMetric(
        serverPayload.columns[0],
        normalized.rows[1].values.tone,
        values,
      ),
    ).toBe(normalized.rows[1].rank);
  });

  it("handles null/non-finite values safely", () => {
    expect(competitionRank(null, [1, 2], "desc")).toBeNull();
    const out = assignCompetitionRanks(
      [
        { run_id: "r1", values: { s: 1 } },
        { run_id: "r2", values: { s: null } },
      ],
      { column: "s", dir: "desc" },
    );
    expect(out[0].rank).toBe(1);
    expect(out[1].rank).toBeUndefined();
  });
});
