import { describe, expect, it } from "vitest";

import {
  CALL_LANE_ID,
  CALL_MARKER_KIND,
  CALL_PLAYER_COPY,
  CALL_TIMELINE_LAYOUT,
  LIVE_TOOL_CALL_STATUS,
  LIVE_TURN_ROLE,
} from "../callPlayer.constants";
import {
  buildCallTimeline,
  buildTurnBars,
  deterministicHash,
  findActiveTurnAtTime,
  formatCallTime,
} from "../callTimeline";

describe("callTimeline pure helpers", () => {
  it("formats call seconds as m:ss and clamps invalid or negative values", () => {
    expect(formatCallTime(0)).toBe("0:00");
    expect(formatCallTime(4.9)).toBe("0:04");
    expect(formatCallTime(66)).toBe("1:06");
    expect(formatCallTime(-5)).toBe("0:00");
    expect(formatCallTime(Number.NaN)).toBe("0:00");
  });

  it("handles empty or missing turn arrays with default caller and agent lanes", () => {
    const emptyTimeline = buildCallTimeline([]);
    expect(emptyTimeline.turns).toEqual([]);
    expect(emptyTimeline.markers).toEqual([]);
    expect(emptyTimeline.navigableFlags).toEqual([]);
    expect(emptyTimeline.errorFlagCount).toBe(0);
    expect(emptyTimeline.total).toBe(0);
    expect(emptyTimeline.lanes.map((lane) => lane.id)).toEqual([
      CALL_LANE_ID.CALLER,
      CALL_LANE_ID.AGENT,
    ]);

    expect(buildCallTimeline(null).turns).toEqual([]);
  });

  it("uses real start_ms/end_ms timestamps and sorts out-of-order turns without mutating input", () => {
    const input = [
      {
        scenario_key: "refund__t1",
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 4200,
        end_ms: 8900,
        text: "Let me look that up for you.",
        truncated: false,
        interrupted: false,
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "refund__t1",
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        participant: "Margaret Whitaker",
        start_ms: 0,
        end_ms: 3800,
        text: "Hi, I need a refund.",
        truncated: false,
        interrupted: false,
        tool_calls: [],
        handoff: null,
      },
    ];

    const timeline = buildCallTimeline(input);

    expect(input[0].turn).toBe(1);
    expect(timeline.turns.map((turn) => turn.turn)).toEqual([0, 1]);
    expect(timeline.turns[0].start).toBe(0);
    expect(timeline.turns[0].end).toBe(3.8);
    expect(timeline.turns[1].start).toBe(4.2);
    expect(timeline.turns[1].end).toBe(8.9);
    expect(timeline.total).toBe(8.9);
    expect(timeline.lanes[0].label).toBe("Margaret Whitaker");
    expect(timeline.lanes[1].label).toBe("Front desk");
  });

  it("extends total timeline length to recordingDurationMs when longer than turn timestamps", () => {
    const timeline = buildCallTimeline(
      [
        {
          scenario_key: "refund__t1",
          turn: 0,
          role: LIVE_TURN_ROLE.CALLER,
          participant: "Caller",
          start_ms: 0,
          end_ms: 3100,
          text: "Can I get a refund?",
          truncated: false,
          interrupted: false,
          tool_calls: [],
          handoff: null,
        },
      ],
      { recordingDurationMs: 66000 },
    );

    expect(timeline.total).toBe(66);
  });

  it("caps estimated end_ms safely when end_ms is null before the next turn", () => {
    const timeline = buildCallTimeline([
      {
        scenario_key: "live__t1",
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        participant: "Caller",
        start_ms: 1000,
        end_ms: null,
        text: "A very long sentence that would otherwise estimate beyond the next turn start.",
        truncated: false,
        interrupted: false,
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "live__t1",
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Agent",
        start_ms: 2500,
        end_ms: null,
        text: "Sure thing.",
        truncated: false,
        interrupted: false,
        tool_calls: [],
        handoff: null,
      },
    ]);

    expect(timeline.turns[0].end).toBe(2.5);
    expect(timeline.turns[1].end).toBeGreaterThan(2.5);
  });

  it("emits real pause, cutin, tool, flag, handoff, and return markers plus worker/system lanes", () => {
    const timeline = buildCallTimeline([
      {
        scenario_key: "multi__t1",
        turn: 0,
        role: LIVE_TURN_ROLE.CALLER,
        participant: "Tyler Brooks",
        start_ms: 0,
        end_ms: 3000,
        text: "My invoice was overcharged.",
        truncated: false,
        interrupted: false,
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "multi__t1",
        turn: 1,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 6000,
        end_ms: 10000,
        text: "Checking your account now.",
        truncated: false,
        interrupted: false,
        tool_calls: [
          {
            id: "tc-ok",
            name: "lookup_invoice",
            status: LIVE_TOOL_CALL_STATUS.OK,
            latency_ms: 140,
            args_preview: "{}",
            result_preview: "{}",
          },
          {
            id: "tc-err",
            name: "apply_credit",
            status: LIVE_TOOL_CALL_STATUS.ERROR,
            latency_ms: 320,
            args_preview: "{}",
            result_preview: "500 error",
          },
        ],
        handoff: null,
      },
      {
        scenario_key: "multi__t1",
        turn: 2,
        role: LIVE_TURN_ROLE.WORKER,
        participant: "Billing Specialist",
        start_ms: 10500,
        end_ms: 14000,
        text: "Taking over to issue a credit.",
        truncated: false,
        interrupted: true,
        tool_calls: [
          {
            id: "tc-worker",
            name: "refund_stripe",
            status: LIVE_TOOL_CALL_STATUS.PENDING,
            latency_ms: null,
            args_preview: "{}",
            result_preview: "",
          },
        ],
        handoff: { from: "Front desk", to: "Billing Specialist" },
      },
      {
        scenario_key: "multi__t1",
        turn: 3,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Front desk",
        start_ms: 14500,
        end_ms: 17000,
        text: "Billing confirmed your refund.",
        truncated: false,
        interrupted: false,
        tool_calls: [],
        handoff: { from: "Billing Specialist", to: "Front desk" },
      },
      {
        scenario_key: "multi__t1",
        turn: 4,
        role: LIVE_TURN_ROLE.SYSTEM,
        participant: "System",
        start_ms: 17200,
        end_ms: 18000,
        text: "Call recording finalized.",
        truncated: false,
        interrupted: false,
        tool_calls: [],
        handoff: null,
      },
    ]);

    expect(timeline.lanes.map((lane) => lane.role)).toEqual([
      LIVE_TURN_ROLE.CALLER,
      LIVE_TURN_ROLE.AGENT,
      LIVE_TURN_ROLE.WORKER,
      LIVE_TURN_ROLE.SYSTEM,
    ]);
    expect(timeline.workers).toHaveLength(1);
    expect(timeline.workers[0].name).toBe("Billing Specialist");
    expect(timeline.workers[0].ticks).toHaveLength(1);

    const markerKinds = timeline.markers.map((marker) => marker.kind);
    expect(markerKinds).toContain(CALL_MARKER_KIND.PAUSE);
    expect(markerKinds).toContain(CALL_MARKER_KIND.TOOL);
    expect(markerKinds).toContain(CALL_MARKER_KIND.FLAG);
    expect(markerKinds).toContain(CALL_MARKER_KIND.CUTIN);
    expect(markerKinds).toContain(CALL_MARKER_KIND.HANDOFF);
    expect(markerKinds).toContain(CALL_MARKER_KIND.RETURN);

    const pauseMarker = timeline.markers.find(
      (marker) => marker.kind === CALL_MARKER_KIND.PAUSE,
    );
    expect(pauseMarker.label).toBe(CALL_PLAYER_COPY.pauseMarkerLabel(3));

    expect(timeline.errorFlagCount).toBe(1);
    expect(timeline.navigableFlags.map((marker) => marker.kind)).toEqual([
      CALL_MARKER_KIND.PAUSE,
      CALL_MARKER_KIND.FLAG,
      CALL_MARKER_KIND.CUTIN,
    ]);
  });

  it("detects acoustic caller overlap cut-in without duplicating adjacent interrupted turns", () => {
    const acousticOverlapTimeline = buildCallTimeline([
      {
        scenario_key: "barge__t1",
        turn: 0,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Agent",
        start_ms: 0,
        end_ms: 5000,
        text: "Let me explain the full terms...",
        truncated: false,
        interrupted: false,
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "barge__t1",
        turn: 1,
        role: LIVE_TURN_ROLE.CALLER,
        participant: "Caller",
        start_ms: 4200,
        end_ms: 6000,
        text: "Wait, stop right there.",
        truncated: false,
        interrupted: false,
        tool_calls: [],
        handoff: null,
      },
    ]);

    const cutins = acousticOverlapTimeline.markers.filter(
      (marker) => marker.kind === CALL_MARKER_KIND.CUTIN,
    );
    expect(cutins).toHaveLength(1);
    expect(cutins[0].at).toBe(4.2);

    const bothFlaggedTimeline = buildCallTimeline([
      {
        scenario_key: "barge__t2",
        turn: 0,
        role: LIVE_TURN_ROLE.AGENT,
        participant: "Agent",
        start_ms: 0,
        end_ms: 5000,
        text: "Speaking...",
        truncated: false,
        interrupted: true,
        tool_calls: [],
        handoff: null,
      },
      {
        scenario_key: "barge__t2",
        turn: 1,
        role: LIVE_TURN_ROLE.CALLER,
        participant: "Caller",
        start_ms: 4800,
        end_ms: 6500,
        text: "Interrupting!",
        truncated: false,
        interrupted: true,
        tool_calls: [],
        handoff: null,
      },
    ]);

    const dedupedCutins = bothFlaggedTimeline.markers.filter(
      (marker) => marker.kind === CALL_MARKER_KIND.CUTIN,
    );
    expect(dedupedCutins).toHaveLength(1);
  });

  it("produces deterministic bounded waveform bars and resolves active turn by timestamp", () => {
    const turn = { id: "turn-0", start: 1, end: 4, role: LIVE_TURN_ROLE.AGENT };
    const first = buildTurnBars(turn);
    const second = buildTurnBars(turn);

    expect(deterministicHash("seed-a")).toBe(deterministicHash("seed-a"));
    expect(first).toEqual(second);
    expect(first.length).toBeGreaterThanOrEqual(3);
    first.forEach((value) => {
      expect(value).toBeGreaterThanOrEqual(0.15);
      expect(value).toBeLessThanOrEqual(1);
    });

    const turns = [
      { id: "t0", start: 0, end: 3 },
      { id: "t1", start: 3.5, end: 7 },
    ];
    expect(findActiveTurnAtTime(turns, 1.2)?.id).toBe("t0");
    expect(findActiveTurnAtTime(turns, 5.0)?.id).toBe("t1");
    expect(findActiveTurnAtTime([], 1.0)).toBeNull();
  });

  it("scales turn waveform bar count to rendered turn width deterministically across short and long calls", () => {
    const turn = {
      id: "turn-density",
      start: 0,
      end: 1.65,
      role: LIVE_TURN_ROLE.AGENT,
    };

    const shortCallWidth = 550;
    const shortCallBars = buildTurnBars(turn, { turnWidth: shortCallWidth });
    const shortCallRepeat = buildTurnBars(turn, { turnWidth: shortCallWidth });
    expect(shortCallBars).toEqual(shortCallRepeat);
    expect(shortCallBars).toHaveLength(
      Math.round(shortCallWidth / CALL_TIMELINE_LAYOUT.WAVEFORM_BAR_PITCH),
    );
    expect(shortCallWidth / shortCallBars.length).toBeGreaterThanOrEqual(4);
    expect(shortCallWidth / shortCallBars.length).toBeLessThanOrEqual(5);

    const longCallWidth = 66.7;
    const longCallBars = buildTurnBars(turn, { turnWidth: longCallWidth });
    expect(longCallBars).toHaveLength(
      Math.round(longCallWidth / CALL_TIMELINE_LAYOUT.WAVEFORM_BAR_PITCH),
    );
    expect(longCallWidth / longCallBars.length).toBeGreaterThanOrEqual(4);
    expect(longCallWidth / longCallBars.length).toBeLessThanOrEqual(5);

    const tinyWidthBars = buildTurnBars(turn, { turnWidth: 4 });
    expect(tinyWidthBars).toHaveLength(1);

    [...shortCallBars, ...longCallBars, ...tinyWidthBars].forEach((ratio) => {
      expect(ratio).toBeGreaterThanOrEqual(0.15);
      expect(ratio).toBeLessThanOrEqual(1);
    });
  });
});
