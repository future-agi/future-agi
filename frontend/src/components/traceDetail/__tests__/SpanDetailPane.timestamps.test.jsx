import { describe, expect, it } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, userEvent } from "src/utils/test-utils";
import { formatTraceTimestamp } from "src/utils/format-time";
import SpanDetailPane from "../SpanDetailPane";

const START = "2026-11-27T16:57:10.000Z";
const EVENT = "2026-11-27T16:57:12.000Z";

const renderPane = (startTime = START) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SpanDetailPane
        entry={{
          observation_span: {
            id: "span-1",
            name: "agent run",
            start_time: startTime,
            span_events: [
              { name: "Event from ISO", timestamp: EVENT },
              {
                name: "Event from nanoseconds",
                timestamp: Date.parse(EVENT) * 1e6,
              },
            ],
          },
        }}
        onClose={() => {}}
        readOnly
      />
    </QueryClientProvider>,
  );

describe("SpanDetailPane timestamps", () => {
  it("shows the full start time with year, seconds and zone", () => {
    renderPane();
    const date = new Date(START);
    const chip = screen.getByText(`Start time : ${formatTraceTimestamp(date)}`);
    expect(chip).toBeVisible();
    expect(chip.closest(".MuiChip-root")).toHaveAttribute("title", START);
  });

  it("keeps the pane open when the start time cannot be parsed", () => {
    renderPane("unparseable");
    expect(screen.getByText("Start time : unparseable")).toBeVisible();
  });

  it("uses the same full time format for ISO and nanosecond events", async () => {
    renderPane();
    await userEvent.setup().click(screen.getByRole("tab", { name: "Events" }));
    const times = screen.getAllByText(formatTraceTimestamp(new Date(EVENT)));
    expect(times).toHaveLength(2);
    times.forEach((time) => expect(time).toBeVisible());
  });
});
