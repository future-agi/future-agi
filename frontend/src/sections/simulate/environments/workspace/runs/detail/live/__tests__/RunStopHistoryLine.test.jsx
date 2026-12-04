import { describe, expect, it } from "vitest";
import { fireEvent, render, screen } from "@testing-library/react";
import RunStopHistoryLine from "../RunStopHistoryLine";
import {
  RUN_STOP_CONFIRMED_BY,
  RUN_STOP_KIND,
  RUN_STOP_STATUS,
} from "../liveStop.constants";

const makeStop = (overrides = {}) => ({
  status: RUN_STOP_STATUS.CONFIRMED,
  kind: RUN_STOP_KIND.SANDBOX,
  provider: null,
  requested_at: "2026-12-04T10:15:00.000Z",
  confirmed_at: "2026-12-04T10:15:30.000Z",
  confirmed_by: RUN_STOP_CONFIRMED_BY.SANDBOX_ABSENT,
  reason: null,
  check_window_minutes: 5,
  cleanup_grace_minutes: 10,
  ...overrides,
});

describe("RunStopHistoryLine", () => {
  it("renders nothing when stops is empty or missing", () => {
    const { container, rerender } = render(<RunStopHistoryLine stops={[]} />);
    expect(container).toBeEmptyDOMElement();

    rerender(<RunStopHistoryLine stops={null} />);
    expect(container).toBeEmptyDOMElement();

    rerender(<RunStopHistoryLine />);
    expect(container).toBeEmptyDOMElement();
  });

  it("renders a single confirmed provider stop concisely", () => {
    render(
      <RunStopHistoryLine
        stops={[
          makeStop({
            kind: RUN_STOP_KIND.PROVIDER,
            provider: "Vapi",
            confirmed_by: RUN_STOP_CONFIRMED_BY.PROVIDER_CALL_ENDED,
          }),
        ]}
      />,
    );

    expect(screen.getByTestId("run-stop-history-line")).toHaveTextContent(
      "Stop history",
    );
    const items = screen.getAllByTestId("run-stop-history-item");
    expect(items).toHaveLength(1);
    expect(items[0]).toHaveTextContent(
      /^Stopped at .+ \(Vapi confirmed at .+\)$/,
    );
  });

  it("renders LiveKit room verification and never uses Stopped for unconfirmed/cleanup_failed/endpoint", () => {
    const stops = [
      makeStop({
        status: RUN_STOP_STATUS.CLEANUP_FAILED,
        kind: RUN_STOP_KIND.SANDBOX,
        provider: null,
        requested_at: "2026-12-04T10:30:00.000Z",
        confirmed_at: null,
        confirmed_by: RUN_STOP_CONFIRMED_BY.CLEANUP_FAILED,
      }),
      makeStop({
        status: RUN_STOP_STATUS.UNCONFIRMED,
        kind: RUN_STOP_KIND.PROVIDER,
        provider: "Vapi",
        requested_at: "2026-12-04T10:20:00.000Z",
        confirmed_at: null,
        confirmed_by: RUN_STOP_CONFIRMED_BY.PROVIDER_CALL_OPEN,
      }),
      makeStop({
        status: RUN_STOP_STATUS.REQUESTED,
        kind: RUN_STOP_KIND.ENDPOINT,
        provider: null,
        requested_at: "2026-12-04T10:10:00.000Z",
        confirmed_at: null,
        confirmed_by: null,
      }),
    ];

    render(<RunStopHistoryLine stops={stops} />);

    const items = screen.getAllByTestId("run-stop-history-item");
    expect(items).toHaveLength(3);
    expect(items[0]).toHaveTextContent(/^Cleanup failed at .+$/);
    expect(items[0].textContent).not.toContain("Stopped");
    expect(items[1]).toHaveTextContent(
      /^Stop not confirmed at .+ \(Vapi didn't confirm\)$/,
    );
    expect(items[1].textContent).not.toContain("Stopped");
    expect(items[2]).toHaveTextContent(
      /^Stop requested at .+ \(can't be confirmed\)$/,
    );
    expect(items[2].textContent).not.toContain("Stopped");
  });

  it("renders multiple stops newest first when a run was resumed and stopped again", () => {
    const newestStop = makeStop({
      status: RUN_STOP_STATUS.CONFIRMED,
      kind: RUN_STOP_KIND.SANDBOX,
      provider: null,
      requested_at: "2026-12-04T11:05:00.000Z",
      confirmed_at: "2026-12-04T11:05:25.000Z",
      confirmed_by: RUN_STOP_CONFIRMED_BY.SANDBOX_ABSENT,
    });
    const earlierStop = makeStop({
      status: RUN_STOP_STATUS.UNCONFIRMED,
      kind: RUN_STOP_KIND.PROVIDER,
      provider: "Retell",
      requested_at: "2026-12-04T10:12:00.000Z",
      confirmed_at: null,
      confirmed_by: RUN_STOP_CONFIRMED_BY.PROVIDER_CALL_OPEN,
    });

    render(<RunStopHistoryLine stops={[newestStop, earlierStop]} />);

    expect(screen.getByTestId("run-stop-history-line")).toHaveTextContent(
      "Stop history (2 · newest first)",
    );
    const items = screen.getAllByTestId("run-stop-history-item");
    expect(items).toHaveLength(2);
    expect(items[0]).toHaveTextContent(
      /^Stopped at .+ \(sandbox verified gone at .+\)$/,
    );
    expect(items[1]).toHaveTextContent(
      /^Stop not confirmed at .+ \(Retell didn't confirm\)$/,
    );
  });

  it("collapses stops beyond maxVisible and expands on click", () => {
    const stops = [
      makeStop({
        requested_at: "2026-12-04T12:00:00.000Z",
        confirmed_at: "2026-12-04T12:00:10.000Z",
        kind: RUN_STOP_KIND.PROVIDER,
        provider: "Vapi",
        confirmed_by: RUN_STOP_CONFIRMED_BY.PROVIDER_CALL_ENDED,
      }),
      makeStop({
        requested_at: "2026-12-04T11:30:00.000Z",
        confirmed_at: "2026-12-04T11:30:10.000Z",
        kind: RUN_STOP_KIND.SANDBOX,
        provider: "LiveKit",
        confirmed_by: RUN_STOP_CONFIRMED_BY.PROVIDER_CALL_ENDED,
      }),
      makeStop({
        requested_at: "2026-12-04T11:00:00.000Z",
        confirmed_at: "2026-12-04T11:00:10.000Z",
      }),
      makeStop({
        requested_at: "2026-12-04T10:00:00.000Z",
        status: RUN_STOP_STATUS.CLEANUP_FAILED,
        confirmed_at: null,
        confirmed_by: RUN_STOP_CONFIRMED_BY.CLEANUP_FAILED,
      }),
    ];

    render(<RunStopHistoryLine stops={stops} />);

    expect(screen.getAllByTestId("run-stop-history-item")).toHaveLength(3);
    const showButton = screen.getByRole("button", { name: "Show 1 earlier" });
    fireEvent.click(showButton);

    const expandedItems = screen.getAllByTestId("run-stop-history-item");
    expect(expandedItems).toHaveLength(4);
    expect(expandedItems[1]).toHaveTextContent(/LiveKit room verified gone/);
    expect(expandedItems[3]).toHaveTextContent(/^Cleanup failed at .+$/);

    fireEvent.click(screen.getByRole("button", { name: "Show fewer" }));
    expect(screen.getAllByTestId("run-stop-history-item")).toHaveLength(3);
  });
});
