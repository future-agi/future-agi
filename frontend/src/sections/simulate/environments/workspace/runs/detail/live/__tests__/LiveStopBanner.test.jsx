import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import { LIVE_RUN_STATUS } from "src/api/simulate-environments/liveRun.constants";
import LiveStopBanner, { LiveStopStatusChip } from "../LiveStopBanner";
import {
  LIVE_STOP_BANNER_VARIANT,
  RUN_STOP_CONFIRMED_BY,
  RUN_STOP_KIND,
  RUN_STOP_STATUS,
  resolveLiveStopChipStatus,
} from "../liveStop.constants";

const REQUESTED_AT = "2026-12-04T10:15:00.000Z";
const CONFIRMED_AT = "2026-12-04T10:15:42.000Z";

const buildStop = (overrides = {}) => ({
  status: RUN_STOP_STATUS.REQUESTED,
  kind: RUN_STOP_KIND.PROVIDER,
  provider: "Vapi",
  requested_at: REQUESTED_AT,
  confirmed_at: null,
  confirmed_by: null,
  reason: null,
  check_window_minutes: 5,
  cleanup_grace_minutes: 10,
  ...overrides,
});

describe("LiveStopBanner", () => {
  it("renders nothing when run.stop is null", () => {
    const { container } = render(
      <LiveStopBanner stop={null} runStatus={LIVE_RUN_STATUS.RUNNING} />,
    );
    expect(container).toBeEmptyDOMElement();
  });

  describe("provider stops (Vapi / Retell)", () => {
    it("renders live stop requested copy waiting for Vapi", () => {
      render(
        <LiveStopBanner
          stop={buildStop({
            kind: RUN_STOP_KIND.PROVIDER,
            provider: "Vapi",
            status: RUN_STOP_STATUS.REQUESTED,
          })}
          runStatus={LIVE_RUN_STATUS.STOP_REQUESTED}
          voice
        />,
      );

      const banner = screen.getByTestId("live-stop-banner");
      expect(banner).toHaveTextContent(
        "Stop requested: waiting for Vapi to confirm the calls in progress ended. No new calls start.",
      );
    });

    it("renders live confirmed copy before hand-off and nothing on results", () => {
      const confirmedStop = buildStop({
        kind: RUN_STOP_KIND.PROVIDER,
        provider: "Vapi",
        status: RUN_STOP_STATUS.CONFIRMED,
        confirmed_at: CONFIRMED_AT,
        confirmed_by: RUN_STOP_CONFIRMED_BY.PROVIDER_CALL_ENDED,
      });

      const { rerender, container } = render(
        <LiveStopBanner
          stop={confirmedStop}
          variant={LIVE_STOP_BANNER_VARIANT.LIVE}
          voice
        />,
      );
      expect(screen.getByTestId("live-stop-banner")).toHaveTextContent(
        "Stopped: Vapi confirmed every call ended. Finished calls are kept.",
      );

      rerender(
        <LiveStopBanner
          stop={confirmedStop}
          runStatus={LIVE_RUN_STATUS.STOPPED}
          voice
        />,
      );
      expect(container).toBeEmptyDOMElement();
    });

    it("renders warning alert for provider unconfirmed (call still open)", () => {
      const unconfirmedStop = buildStop({
        kind: RUN_STOP_KIND.PROVIDER,
        provider: "Vapi",
        status: RUN_STOP_STATUS.UNCONFIRMED,
        confirmed_at: CONFIRMED_AT,
        confirmed_by: RUN_STOP_CONFIRMED_BY.PROVIDER_CALL_OPEN,
      });

      const { rerender } = render(
        <LiveStopBanner
          stop={unconfirmedStop}
          variant={LIVE_STOP_BANNER_VARIANT.LIVE}
          voice
        />,
      );
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Stop not confirmed: Vapi still listed a call as open after 5 minutes. Finished calls are kept.",
      );

      rerender(
        <LiveStopBanner
          stop={unconfirmedStop}
          runStatus={LIVE_RUN_STATUS.STOP_UNCONFIRMED}
          voice
        />,
      );
      const resultsAlert = screen.getByRole("alert");
      expect(resultsAlert).toHaveTextContent(
        /Stop requested at .+ · Vapi didn't confirm/,
      );
      expect(resultsAlert).toHaveTextContent(
        "Vapi still listed a call on this assistant as open after 5 minutes. An open call keeps running and Vapi charges for it, so check your Vapi dashboard. Finished calls are kept.",
      );
    });

    it("renders warning alert for provider unchecked variant", () => {
      const uncheckedStop = buildStop({
        kind: RUN_STOP_KIND.PROVIDER,
        provider: "Retell",
        status: RUN_STOP_STATUS.UNCONFIRMED,
        confirmed_at: CONFIRMED_AT,
        confirmed_by: RUN_STOP_CONFIRMED_BY.PROVIDER_UNCHECKED,
        reason: "no_key",
      });

      const { rerender } = render(
        <LiveStopBanner
          stop={uncheckedStop}
          variant={LIVE_STOP_BANNER_VARIANT.LIVE}
          voice
        />,
      );
      expect(screen.getByRole("alert")).toHaveTextContent(
        "Stop not confirmed: we couldn't verify with Retell that the calls ended. Finished calls are kept.",
      );

      rerender(
        <LiveStopBanner
          stop={uncheckedStop}
          runStatus={LIVE_RUN_STATUS.STOP_UNCONFIRMED}
          voice
        />,
      );
      expect(screen.getByRole("alert")).toHaveTextContent(
        "We couldn't verify with Retell that every call of this run ended.",
      );
    });
  });

  describe("sandbox stops (cleaning / cleaned / cleanup_failed)", () => {
    it("shows waiting for the sandbox to be verified gone while cleaning (live and results)", () => {
      const cleaningStop = buildStop({
        kind: RUN_STOP_KIND.SANDBOX,
        provider: null,
        status: RUN_STOP_STATUS.REQUESTED,
      });

      const { rerender } = render(
        <LiveStopBanner
          stop={cleaningStop}
          runStatus={LIVE_RUN_STATUS.STOP_REQUESTED}
        />,
      );
      expect(screen.getByTestId("live-stop-banner")).toHaveTextContent(
        "Waiting for the sandbox to be verified gone.",
      );

      rerender(
        <LiveStopBanner
          stop={cleaningStop}
          variant={LIVE_STOP_BANNER_VARIANT.RESULTS}
        />,
      );
      const resultsAlert = screen.getByRole("alert");
      expect(resultsAlert).toHaveTextContent(/waiting for confirmation/);
      expect(resultsAlert).toHaveTextContent(
        "Waiting for the sandbox to be verified gone.",
      );
    });

    it("shows cleanup finished in live mode and hides banner on confirmed results", () => {
      const cleanedStop = buildStop({
        kind: RUN_STOP_KIND.SANDBOX,
        provider: null,
        status: RUN_STOP_STATUS.CONFIRMED,
        confirmed_at: CONFIRMED_AT,
        confirmed_by: RUN_STOP_CONFIRMED_BY.SANDBOX_ABSENT,
      });

      const { rerender, container } = render(
        <LiveStopBanner
          stop={cleanedStop}
          variant={LIVE_STOP_BANNER_VARIANT.LIVE}
        />,
      );
      expect(screen.getByTestId("live-stop-banner")).toHaveTextContent(
        "Stopped: cleanup finished. Finished trials are kept.",
      );

      rerender(
        <LiveStopBanner
          stop={cleanedStop}
          runStatus={LIVE_RUN_STATUS.STOPPED}
        />,
      );
      expect(container).toBeEmptyDOMElement();
    });

    it("shows Cleanup failed warning in live and results modes", () => {
      const failedStop = buildStop({
        kind: RUN_STOP_KIND.SANDBOX,
        provider: null,
        status: RUN_STOP_STATUS.CLEANUP_FAILED,
        confirmed_at: CONFIRMED_AT,
        confirmed_by: RUN_STOP_CONFIRMED_BY.CLEANUP_FAILED,
      });

      const { rerender } = render(
        <LiveStopBanner
          stop={failedStop}
          variant={LIVE_STOP_BANNER_VARIANT.LIVE}
        />,
      );
      expect(screen.getByRole("alert")).toHaveTextContent(
        "The stop wasn't confirmed after 10 minutes, so the agent may still be running. Finished trials are kept.",
      );

      rerender(
        <LiveStopBanner
          stop={failedStop}
          runStatus={LIVE_RUN_STATUS.CLEANUP_FAILED}
        />,
      );
      const resultsAlert = screen.getByRole("alert");
      expect(resultsAlert).toHaveTextContent(/cleanup failed/);
      expect(resultsAlert).toHaveTextContent(
        "The stop wasn't confirmed after 10 minutes, so the agent may still be running. Finished trials are kept.",
      );
    });
  });

  describe("endpoint stops (unconfirmable)", () => {
    it("shows endpoint live copy and permanent can't be confirmed note on results", () => {
      const endpointStop = buildStop({
        kind: RUN_STOP_KIND.ENDPOINT,
        provider: null,
        status: RUN_STOP_STATUS.REQUESTED,
      });

      const { rerender } = render(
        <LiveStopBanner
          stop={endpointStop}
          runStatus={LIVE_RUN_STATUS.STOP_REQUESTED}
        />,
      );
      expect(screen.getByTestId("live-stop-banner")).toHaveTextContent(
        "Stop requested: we stopped sending and watching. Your service may still finish what it already received, and we can't see it stop.",
      );

      rerender(
        <LiveStopBanner
          stop={endpointStop}
          runStatus={LIVE_RUN_STATUS.INTERRUPTED}
        />,
      );
      const resultsAlert = screen.getByRole("alert");
      expect(resultsAlert).toHaveTextContent(/can't be confirmed/);
      expect(resultsAlert).toHaveTextContent(
        "This agent runs at its own URL, so we can't see it stop.",
      );
    });
  });
});

describe("LiveStopStatusChip and resolveLiveStopChipStatus", () => {
  it("shows Stopped chip ONLY after confirmed non-endpoint stop", () => {
    const confirmedProvider = buildStop({
      status: RUN_STOP_STATUS.CONFIRMED,
      kind: RUN_STOP_KIND.PROVIDER,
      provider: "Vapi",
      confirmed_at: CONFIRMED_AT,
      confirmed_by: RUN_STOP_CONFIRMED_BY.PROVIDER_CALL_ENDED,
    });
    const confirmedSandbox = buildStop({
      status: RUN_STOP_STATUS.CONFIRMED,
      kind: RUN_STOP_KIND.SANDBOX,
      provider: null,
      confirmed_at: CONFIRMED_AT,
      confirmed_by: RUN_STOP_CONFIRMED_BY.SANDBOX_ABSENT,
    });

    expect(
      resolveLiveStopChipStatus(LIVE_RUN_STATUS.STOPPED, confirmedProvider),
    ).toBe(LIVE_RUN_STATUS.STOPPED);
    expect(
      resolveLiveStopChipStatus(LIVE_RUN_STATUS.STOPPED, confirmedSandbox),
    ).toBe(LIVE_RUN_STATUS.STOPPED);

    render(
      <LiveStopStatusChip
        runStatus={LIVE_RUN_STATUS.STOPPED}
        stop={confirmedProvider}
      />,
    );
    expect(screen.getByText("Stopped")).toBeInTheDocument();
  });

  it("never shows Stopped on stop_requested, stop_unconfirmed, cleanup_failed, or endpoint", () => {
    const cases = [
      {
        runStatus: LIVE_RUN_STATUS.STOP_REQUESTED,
        stop: buildStop({ status: RUN_STOP_STATUS.REQUESTED }),
        expectedLabel: "Stop requested",
      },
      {
        runStatus: LIVE_RUN_STATUS.STOP_UNCONFIRMED,
        stop: buildStop({
          status: RUN_STOP_STATUS.UNCONFIRMED,
          confirmed_by: RUN_STOP_CONFIRMED_BY.PROVIDER_CALL_OPEN,
        }),
        expectedLabel: "Stop not confirmed",
      },
      {
        runStatus: LIVE_RUN_STATUS.CLEANUP_FAILED,
        stop: buildStop({
          kind: RUN_STOP_KIND.SANDBOX,
          provider: null,
          status: RUN_STOP_STATUS.CLEANUP_FAILED,
          confirmed_by: RUN_STOP_CONFIRMED_BY.CLEANUP_FAILED,
        }),
        expectedLabel: "Cleanup failed",
      },
      {
        runStatus: LIVE_RUN_STATUS.STOPPED,
        stop: buildStop({
          kind: RUN_STOP_KIND.ENDPOINT,
          provider: null,
          status: RUN_STOP_STATUS.REQUESTED,
        }),
        expectedLabel: "Stop requested",
      },
      {
        // Defensive: even if status says stopped while stop record is unconfirmed.
        runStatus: LIVE_RUN_STATUS.STOPPED,
        stop: buildStop({ status: RUN_STOP_STATUS.UNCONFIRMED }),
        expectedLabel: "Stop not confirmed",
      },
    ];

    for (const testCase of cases) {
      const { unmount } = render(
        <LiveStopStatusChip
          runStatus={testCase.runStatus}
          stop={testCase.stop}
        />,
      );
      expect(screen.getByText(testCase.expectedLabel)).toBeInTheDocument();
      expect(screen.queryByText("Stopped")).not.toBeInTheDocument();
      unmount();
    }
  });

  it("preserves Completed/Running status when a resumed run carries historical stop metadata", () => {
    const oldStop = buildStop({
      status: RUN_STOP_STATUS.CONFIRMED,
      confirmed_at: CONFIRMED_AT,
      confirmed_by: RUN_STOP_CONFIRMED_BY.PROVIDER_CALL_ENDED,
    });
    expect(resolveLiveStopChipStatus(LIVE_RUN_STATUS.COMPLETED, oldStop)).toBe(
      LIVE_RUN_STATUS.COMPLETED,
    );
    expect(resolveLiveStopChipStatus(LIVE_RUN_STATUS.RUNNING, oldStop)).toBe(
      LIVE_RUN_STATUS.RUNNING,
    );
  });

  it("uses warning role (amber dot) for stop_requested status chip", async () => {
    const { STATUS_META } = await import("../../../runs.constants");
    expect(STATUS_META.stop_requested.role).toBe("warning");

    render(
      <LiveStopStatusChip
        runStatus={LIVE_RUN_STATUS.STOP_REQUESTED}
        stop={buildStop({ status: RUN_STOP_STATUS.REQUESTED })}
      />,
    );
    expect(screen.getByText("Stop requested")).toBeInTheDocument();
  });
});
