import { describe, expect, it } from "vitest";
import { allRunsToCsv } from "../allRunsModel";

describe("allRunsToCsv", () => {
  const evals = [
    {
      key: "accuracy",
      name: "Accuracy",
      per_run: [
        { run_id: "r1", value: 0.92 },
        { run_id: "r2", value: 0.75 },
      ],
    },
  ];

  const rows = [
    {
      run_id: "r1",
      name: "gpt-4o, baseline",
      rank: 1,
      success_rate: 0.9,
      reliable_rate: 0.85,
      cost_per_row: 0.012,
      latency_p50_ms: 420,
      pass_rate: 0.88,
      errored_rows: 0,
      latency_p99_ms: 910,
      avg_tokens: 512,
      cost_total: 1.2,
    },
    {
      run_id: "r2",
      name: "=CMD|' /C calc'!A0",
      rank: 2,
      success_rate: 0.7,
      reliable_rate: 0.6,
      cost_per_row: 0.008,
      latency_p50_ms: 300,
      pass_rate: 0.65,
      errored_rows: 2,
      latency_p99_ms: 700,
      avg_tokens: 400,
      cost_total: 0.8,
    },
  ];

  it("produces RFC 4180 CSV with headers, eval columns, and CRLF line breaks", () => {
    const csv = allRunsToCsv(rows, evals, { hasRank: true, maxTrials: 3 });
    const lines = csv.trimEnd().split("\r\n");

    expect(lines).toHaveLength(3);
    expect(lines[0]).toBe(
      "Run,Ranking,Success rate,Reliable on all 3 tries,Cost per task,Time per task (ms),Passes every eval,Errors,Accuracy,Time p99 (ms),Tokens per task,Total cost",
    );
    expect(lines[1]).toBe(
      '"gpt-4o, baseline",1,0.9,0.85,0.012,420,0.88,0,0.92,910,512,1.2',
    );
  });

  it("neutralizes spreadsheet formula-injection prefixes in run names", () => {
    const csv = allRunsToCsv(rows, evals);
    const lines = csv.trimEnd().split("\r\n");

    expect(lines[2].startsWith("'=CMD|' /C calc'!A0,")).toBe(true);
  });

  it("omits optional rank and multi-trial columns when not applicable", () => {
    const csv = allRunsToCsv(rows.slice(0, 1), [], {
      hasRank: false,
      maxTrials: 1,
    });
    const [header] = csv.trimEnd().split("\r\n");

    expect(header).not.toContain("Ranking");
    expect(header).not.toContain("Reliable on all");
  });
});
