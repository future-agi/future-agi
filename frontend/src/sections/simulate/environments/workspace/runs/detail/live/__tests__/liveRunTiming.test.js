import { describe, expect, it } from "vitest";

import {
  LIVE_RUN_STATUS,
  LIVE_TRIAL_STATE,
} from "src/api/simulate-environments/liveRun.constants";
import {
  computeElapsedSeconds,
  computeEstimatedServerNowMs,
  computePauseCountdownSeconds,
  computeStalledState,
  formatElapsedSeconds,
  normalizeLiveCounts,
  parseIsoMs,
  pickDefaultTrial,
} from "../liveRunTiming";

describe("liveRunTiming", () => {
  describe("parseIsoMs", () => {
    it("parses valid ISO timestamps and returns null for invalid input", () => {
      expect(parseIsoMs("2026-12-04T10:15:30.000Z")).toBe(
        Date.parse("2026-12-04T10:15:30.000Z"),
      );
      expect(parseIsoMs(null)).toBeNull();
      expect(parseIsoMs("")).toBeNull();
      expect(parseIsoMs("not-a-date")).toBeNull();
    });
  });

  describe("normalizeLiveCounts", () => {
    it("enforces done === passed + failed + not_scored and remaining === total - done", () => {
      const normalized = normalizeLiveCounts({
        total: 52,
        queued: 20,
        running: 4,
        grading: 1,
        done: 99,
        passed: 18,
        failed: 6,
        not_scored: 3,
        interrupted: 0,
        not_started: 0,
      });

      expect(normalized.done).toBe(27);
      expect(
        normalized.passed + normalized.failed + normalized.not_scored,
      ).toBe(normalized.done);
      expect(normalized.total).toBe(52);
      expect(normalized.remaining).toBe(25);
    });

    it("clamps negative and missing values safely", () => {
      const normalized = normalizeLiveCounts({
        total: -1,
        passed: -4,
        failed: Number.NaN,
        not_scored: undefined,
      });

      expect(normalized).toMatchObject({
        total: 0,
        done: 0,
        passed: 0,
        failed: 0,
        not_scored: 0,
        remaining: 0,
      });
    });
  });

  describe("formatElapsedSeconds", () => {
    it("formats whole seconds as m:ss and clamps negative inputs to 0:00", () => {
      expect(formatElapsedSeconds(0)).toBe("0:00");
      expect(formatElapsedSeconds(4)).toBe("0:04");
      expect(formatElapsedSeconds(46)).toBe("0:46");
      expect(formatElapsedSeconds(210)).toBe("3:30");
      expect(formatElapsedSeconds(3665)).toBe("61:05");
      expect(formatElapsedSeconds(-12)).toBe("0:00");
      expect(formatElapsedSeconds(Number.NaN)).toBe("0:00");
    });
  });

  describe("computeEstimatedServerNowMs & computeElapsedSeconds", () => {
    it("preserves server clock offset even when client clock is skewed", () => {
      const serverAnchor = Date.parse("2026-12-04T10:15:30.000Z");
      const clientAnchor = Date.parse("2026-12-04T10:25:30.000Z");
      const estimated = computeEstimatedServerNowMs({
        serverNow: "2026-12-04T10:15:30.000Z",
        anchorServerMs: serverAnchor,
        anchorClientMs: clientAnchor,
        clientNowMs: clientAnchor + 16_000,
      });

      expect(estimated).toBe(serverAnchor + 16_000);
      expect(
        computeElapsedSeconds({
          startedAt: "2026-12-04T10:12:00.000Z",
          endedAt: null,
          estimatedServerNowMs: estimated,
        }),
      ).toBe(226);
    });

    it("freezes elapsed seconds at ended_at once set", () => {
      expect(
        computeElapsedSeconds({
          startedAt: "2026-12-04T10:12:00.000Z",
          endedAt: "2026-12-04T10:14:05.000Z",
          estimatedServerNowMs: Date.parse("2026-12-04T10:30:00.000Z"),
        }),
      ).toBe(125);
    });
  });

  describe("computeStalledState (T15)", () => {
    const lastEventAt = "2026-12-04T10:15:00.000Z";
    const lastEventMs = Date.parse(lastEventAt);

    it("is not stalled at exactly 15s and becomes stalled strictly past 15s", () => {
      expect(
        computeStalledState({
          status: LIVE_RUN_STATUS.RUNNING,
          lastEventAt,
          estimatedServerNowMs: lastEventMs + 15_000,
        }),
      ).toEqual({ isStalled: false, silenceSeconds: 15 });

      expect(
        computeStalledState({
          status: LIVE_RUN_STATUS.RUNNING,
          lastEventAt,
          estimatedServerNowMs: lastEventMs + 16_000,
        }),
      ).toEqual({ isStalled: true, silenceSeconds: 16 });
    });

    it("never reports stalled for non-running statuses or null last_event_at", () => {
      for (const nonRunningStatus of [
        LIVE_RUN_STATUS.QUEUED,
        LIVE_RUN_STATUS.STOP_REQUESTED,
        LIVE_RUN_STATUS.STOPPED,
        LIVE_RUN_STATUS.COMPLETED,
      ]) {
        expect(
          computeStalledState({
            status: nonRunningStatus,
            lastEventAt,
            estimatedServerNowMs: lastEventMs + 45_000,
          }),
        ).toEqual({ isStalled: false, silenceSeconds: 0 });
      }

      expect(
        computeStalledState({
          status: LIVE_RUN_STATUS.RUNNING,
          lastEventAt: null,
          estimatedServerNowMs: lastEventMs + 45_000,
        }),
      ).toEqual({ isStalled: false, silenceSeconds: 0 });
    });
  });

  describe("computePauseCountdownSeconds (T14)", () => {
    it("counts down relative to pause.since and clamps at 0", () => {
      const pause = {
        provider: "vapi",
        status_code: 429,
        retry_after_s: 30,
        since: "2026-12-04T10:15:50.000Z",
      };

      expect(
        computePauseCountdownSeconds({
          pause,
          estimatedServerNowMs: Date.parse("2026-12-04T10:16:00.000Z"),
        }),
      ).toBe(20);

      expect(
        computePauseCountdownSeconds({
          pause,
          estimatedServerNowMs: Date.parse("2026-12-04T10:16:40.000Z"),
        }),
      ).toBe(0);
    });

    it("uses fallbackElapsedSeconds when pause.since is absent and returns null when unpaused", () => {
      expect(
        computePauseCountdownSeconds({
          pause: { provider: "retell", status_code: 429, retry_after_s: 15 },
          estimatedServerNowMs: Date.parse("2026-12-04T10:16:00.000Z"),
          fallbackElapsedSeconds: 4,
        }),
      ).toBe(11);

      expect(
        computePauseCountdownSeconds({
          pause: null,
          estimatedServerNowMs: Date.parse("2026-12-04T10:16:00.000Z"),
        }),
      ).toBeNull();
    });
  });

  describe("pickDefaultTrial", () => {
    it("prefers running, then grading, then last done, then first trial", () => {
      expect(
        pickDefaultTrial([
          { call_execution_id: "c1", state: LIVE_TRIAL_STATE.DONE },
          { call_execution_id: "c2", state: LIVE_TRIAL_STATE.RUNNING },
          { call_execution_id: "c3", state: LIVE_TRIAL_STATE.QUEUED },
        ])?.call_execution_id,
      ).toBe("c2");

      expect(
        pickDefaultTrial([
          { call_execution_id: "c1", state: LIVE_TRIAL_STATE.DONE },
          { call_execution_id: "c2", state: LIVE_TRIAL_STATE.GRADING },
        ])?.call_execution_id,
      ).toBe("c2");

      expect(
        pickDefaultTrial([
          { call_execution_id: "c1", state: LIVE_TRIAL_STATE.DONE },
          { call_execution_id: "c2", state: LIVE_TRIAL_STATE.DONE },
          { call_execution_id: "c3", state: LIVE_TRIAL_STATE.QUEUED },
        ])?.call_execution_id,
      ).toBe("c2");

      expect(pickDefaultTrial([])).toBeNull();
    });
  });
});
