import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "src/utils/test-utils";
import { useVoiceSummary } from "src/api/develop/r4";
import MatrixCell from "src/sections/experiment-detail/matrix/MatrixCell";
import MatrixHoverCard from "src/sections/experiment-detail/matrix/MatrixHoverCard";
import { cellHeat } from "src/sections/experiment-detail/matrix/useVoiceMatrix";
import { buildResultColumns } from "src/sections/experiment-detail/results/resultsColumns";
import VoiceSummarySection from "../VoiceSummarySection";
import {
  callStats,
  callTable,
  keptLine,
  regressionsOf,
  sourceChipOf,
  stageLine,
  voiceRunStats,
  voiceVerdict,
  voiceVerdictList,
} from "../voiceSummaryModel";

vi.mock("src/api/develop/r4", () => ({ useVoiceSummary: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/tooltip", () => ({
  default: ({ children, title }) => (
    <span title={typeof title === "string" ? title : undefined}>
      {children}
    </span>
  ),
}));
vi.mock("src/sections/common/ux/oneview/Section", () => ({
  default: ({ children, title, summary }) => (
    <section aria-label={title}>
      {summary && <p>{summary}</p>}
      {children}
    </section>
  ),
}));
vi.mock("src/sections/common/ux/oneview/useColumnLayout", () => ({
  default: ({ columns }) => ({ visibleIds: columns.map((c) => c.id) }),
}));
vi.mock("src/sections/common/ux/oneview/ColumnsMenu", () => ({
  default: () => null,
}));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({ data: null }),
}));
vi.mock("src/sections/common/Trajectory/RunTrajectory", () => ({
  default: () => null,
}));

afterEach(cleanup);

const failedCall = {
  row_id: "row-one",
  row_no: 1,
  trial: 1,
  persona: "quiet",
  call_id: null,
  depth: "full",
  acoustic_available: false,
  trials: ["error"],
  gaps: [],
  barge_in_stops_ms: [],
  wer_words: null,
  wer_edits: null,
  duration_ms: null,
  talk_agent: null,
  recording_status: null,
  latency_source: null,
  cost_usd: { total: 0 },
};
const observedCall = {
  ...failedCall,
  call_id: "observed-call",
  acoustic_available: true,
  trials: [1],
  gaps: [{ ms: 100, stt: 20, llm: 50, tts: 30, tool: false, turn: 1 }],
  barge_in_stops_ms: [1200],
  wer_words: 3,
  wer_edits: 1,
  duration_ms: 5000,
  talk_agent: 0.6,
  recording_status: "ok",
  latency_source: "recording",
};
const failedRun = {
  run_id: "failed",
  label: "#2",
  name: "Failed run",
  voice: true,
  depth: "full",
  provider: "livekit",
  provider_source: { text: "From LiveKit metrics", preview: false },
  tries: { total: 1, by_sha: [] },
  task_completion: { k: 0, n: 1 },
  latency_sources: { recording: 0, provider: 0 },
  interruptions: null,
  stage_p50_ms: null,
  calls: [failedCall],
};
const observedRun = {
  ...failedRun,
  run_id: "observed",
  label: "#1",
  name: "Observed run",
  task_completion: { k: 1, n: 1 },
  latency_sources: { recording: 1, provider: 0 },
  interruptions: {
    caller_barge_ins: 1,
    agent_kept_talking: 1,
    avg_stop_ms: 1200,
  },
  stage_p50_ms: { stt: 20, llm: 50, tts: 30 },
  calls: [observedCall],
};
const summaryOf = (runs) => ({
  dataset_id: "dataset",
  voice: true,
  runs,
  thresholds: { kept_talking_ms: 1000 },
  personas: [{ key: "quiet", label: "Quiet", short: "Quiet" }],
});
const pair = summaryOf([observedRun, failedRun]);
const selection = { baselineId: "observed", candidateId: "failed" };

function renderSummary(runs) {
  vi.mocked(useVoiceSummary).mockReturnValue({ data: summaryOf(runs) });
  return render(
    <VoiceSummarySection
      datasetId="dataset"
      runIds={runs.map((r) => r.run_id)}
      baselineId={runs[0].run_id}
    />,
  );
}

describe("voice acoustic evidence", () => {
  it("retains failed completion without turning missing observations into zero", () => {
    const call = callStats(failedCall);
    expect(call.textOnly).toBe(false);
    expect(call.acousticAvailable).toBe(false);
    expect(call.kept).toBeNull();
    expect(call.bargeIns).toBeNull();
    expect(call.latencySource).toBeNull();
    const stats = voiceRunStats(failedRun, pair);
    expect(stats.completion).toMatchObject({ k: 0, n: 1, rate: 0 });
    expect(stats.acousticAvailable).toBe(false);
    for (const key of ["p50", "p90", "p99", "kept", "bargeIns", "stages"])
      expect(stats[key]).toBeNull();
    expect(sourceChipOf(stats)).toBeNull();
    expect(stageLine([stats])).toBeNull();
  });

  it("never claims an acoustic improvement against an observed run", () => {
    const base = voiceRunStats(observedRun, pair);
    const cand = voiceRunStats(failedRun, pair);
    expect(base.kept).toBe(1);
    expect(base.bargeIns).toBe(1);
    expect(keptLine(base, cand)).toBeNull();
    expect(keptLine(cand, base)).toBeNull();
    expect(regressionsOf(base, cand).map((m) => m.key)).toEqual(["completion"]);
    expect(regressionsOf(cand, base)).toEqual([]);
    const verdict = voiceVerdict(pair, selection);
    expect(verdict.comparable).toBe(false);
    expect(verdict.fasterButWorse).toBe(false);
    expect(verdict.sentence).not.toMatch(/latency|talks over|Faster/);
    expect(
      voiceVerdictList(pair, {
        baselineId: "observed",
        candidateIds: ["failed"],
      }).map((line) => line.key),
    ).toEqual(["verdict:failed"]);
    expect(stageLine([cand, base])).toBe(
      "LLM is the slowest stage on #1 · 0.05 s p50",
    );
    expect(sourceChipOf(base)).toEqual({
      text: "Estimated from the recording",
      preview: true,
    });
  });

  it("keeps observed zeros distinct from missing facts and configuration", () => {
    const call = {
      ...observedCall,
      barge_in_stops_ms: [],
      latency_source: null,
    };
    const run = { ...observedRun, calls: [call, failedCall] };
    const stats = voiceRunStats(run, pair);
    expect(callStats(call).kept).toBe(0);
    expect(stats.kept).toBe(0);
    expect(stats.bargeIns).toBe(0);
    expect(stats.stages).toEqual({ stt: 20, llm: 50, tts: 30 });
    expect(stats.completion).toMatchObject({ k: 1, n: 2, rate: 0.5 });
    expect(sourceChipOf(stats)).toBeNull();
    const provider = voiceRunStats(
      { ...run, calls: [{ ...call, latency_source: "provider" }] },
      pair,
    );
    expect(sourceChipOf(provider)).toEqual({
      text: "From LiveKit metrics",
      preview: false,
    });
    const noStages = voiceRunStats(
      { ...run, calls: [{ ...call, gaps: [{ ms: 100 }] }] },
      pair,
    );
    expect(noStages.stages).toBeNull();
    expect(stageLine([noStages])).toBeNull();
  });

  it("supports legacy observed facts without trusting configured full depth", () => {
    const observed = { ...observedCall };
    const failed = { ...failedCall };
    delete observed.acoustic_available;
    delete failed.acoustic_available;
    expect(callStats(observed).kept).toBe(1);
    expect(callStats(failed).kept).toBeNull();
    expect(
      callStats({ ...observedCall, acoustic_available: false }).kept,
    ).toBeNull();
    expect(callStats({ ...observedCall, depth: "text_only" }).kept).toBeNull();
  });
});

describe("rendered voice evidence", () => {
  it("renders an all-failed summary without counts, stage bars or source claims", () => {
    renderSummary([failedRun]);
    const row = screen.getByTestId("voice-run-row");
    const cells = within(row).getAllByRole("cell");
    expect(cells[5].textContent).toBe("—");
    expect(cells[6].textContent).toBe("—");
    expect(cells[10].textContent).toBe("—");
    expect(screen.queryByTestId("stage-split-bar")).not.toBeInTheDocument();
    expect(screen.queryByText(/slowest stage/)).not.toBeInTheDocument();
    expect(screen.queryByText("From LiveKit metrics")).not.toBeInTheDocument();
    expect(
      screen.queryByText("Reported by the provider"),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByText(/null · avg stop|0 · avg stop/),
    ).not.toBeInTheDocument();
  });

  it("renders only the observed run's stage and source in a comparison", () => {
    renderSummary([observedRun, failedRun]);
    const [observed, failed] = screen.getAllByTestId("voice-run-row");
    expect(
      within(observed).getByText("Estimated from the recording"),
    ).toBeInTheDocument();
    expect(within(failed).getAllByRole("cell")[5].textContent).toBe("—");
    expect(within(failed).getAllByRole("cell")[10].textContent).toBe("—");
    expect(screen.getAllByTestId("stage-split-bar")).toHaveLength(1);
    expect(
      screen.getByText("LLM is the slowest stage on #1 · 0.05 s p50"),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(/talks over callers less|slowest stage on both/),
    ).not.toBeInTheDocument();
  });

  it.each(["latency", "interruptions"])(
    "leaves missing %s heat unmeasured",
    (heat) => {
      const call = callStats(failedCall);
      expect(cellHeat(heat, { call })).toBeNull();
      render(
        <MatrixCell
          cell={{ trials: ["error"] }}
          call={call}
          runLabel="#2"
          rowLabel="T1"
          heat={heat}
          dense
        />,
      );
      expect(
        screen.getByRole("gridcell", {
          name: `#2 T1: acoustic evidence unavailable, no ${heat}`,
        }).textContent,
      ).toBe("—");
      expect(
        screen.getByTitle(
          "Acoustic evidence unavailable. Task completion: 0/1.",
        ),
      ).toBeInTheDocument();
    },
  );

  it("retains failed completion in result cells without a zero-interruption chip", () => {
    render(
      <MatrixCell
        cell={{ trials: ["error"] }}
        call={callStats(failedCall)}
        runLabel="#2"
        rowLabel="T1"
        dense
      />,
    );
    expect(screen.getByRole("gridcell")).toHaveTextContent("0/1");
    expect(screen.getByText("No acoustic evidence")).toBeInTheDocument();
    expect(screen.queryByTestId("matrix-call-chip")).not.toBeInTheDocument();
  });

  it("explains unavailable acoustic facts in the hover card", () => {
    render(<button type="button">Anchor</button>);
    render(
      <MatrixHoverCard
        open
        anchorEl={screen.getByRole("button")}
        row={{ row_id: "row-one", label: "T1", title: "Call" }}
        runLabel="#2"
        cell={{ trials: ["error"] }}
        call={callStats(failedCall)}
      />,
    );
    expect(
      screen.getByText("Acoustic evidence unavailable"),
    ).toBeInTheDocument();
    expect(screen.queryByText("0 of 0 barge-ins")).not.toBeInTheDocument();
    expect(
      screen.queryByText(/latency reported by the provider/),
    ).not.toBeInTheDocument();
  });

  it("keeps Results interruption cells empty and explains missing evidence", () => {
    const columns = buildResultColumns({
      summary: pair,
      voice: callTable(pair),
    });
    const kept = columns.find((c) => c.groupId === "voice:kept");
    const [observed, failed] = kept.children;
    const params = { data: { example_id: "row-one" } };
    expect(observed.valueGetter(params)).toBe(1);
    expect(failed.valueGetter(params)).toBeNull();
    expect(failed.valueFormatter({ value: null })).toBe("—");
    expect(failed.tooltipValueGetter(params)).toBe(
      "Acoustic evidence unavailable",
    );
  });
});
