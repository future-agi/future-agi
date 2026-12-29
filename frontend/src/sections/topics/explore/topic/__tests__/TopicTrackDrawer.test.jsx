import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { enqueueSnackbar } from "notistack";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";
import TopicTrackDrawer from "../TopicTrackDrawer";

const h = vi.hoisted(() => ({
  alerts: vi.fn(),
  save: vi.fn(),
  remove: vi.fn(),
  chart: vi.fn(),
}));

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ user: { id: "u1", email: "me@example.com" } }),
}));
vi.mock("../../TopicsOverview", () => ({ SampleLabel: () => null }));
vi.mock("../../api/alertsApi", () => ({
  useTopicAlerts: (...args) => h.alerts(...args),
  useSaveTopicAlert: () => ({ mutateAsync: h.save }),
  useDeleteTopicAlert: () => ({ mutateAsync: h.remove }),
}));
vi.mock("../../TopicDetailSummary", () => ({
  DetailChart: (props) => {
    h.chart(props);
    return <section aria-label="Resolution rate, last 14 days" />;
  },
}));

const theme = createTheme({ palette: palette("light") });
const topic = { id: "t1", name: "Refund status", sessions: 12480 };
const series = [
  { day: "2026-12-05", sessions: 900, resolution: 0.9 },
  { day: "2026-12-06", sessions: 910, resolution: 0.62 },
];

function mount(props = {}) {
  const onClose = vi.fn();
  render(
    <ThemeProvider theme={theme}>
      <TopicTrackDrawer
        projectId="p1"
        topic={topic}
        lens="want"
        now={0.62}
        goal={0.88}
        series={series}
        onClose={onClose}
        {...props}
      />
    </ThemeProvider>,
  );
  return onClose;
}

beforeEach(() => {
  vi.clearAllMocks();
  h.alerts.mockReturnValue({ data: { alerts: [] } });
  h.save.mockResolvedValue({ alert: { id: "new" } });
  h.remove.mockResolvedValue({ deleted: true });
});

describe("the Track drawer", () => {
  it("creates one alert per condition and says where it went", async () => {
    const onClose = mount();
    expect(
      screen.getByRole("dialog", { name: "Alert me on Refund status" }),
    ).toBeInTheDocument();
    // The line being set is drawn on the 14 days.
    expect(h.chart.mock.calls.at(-1)[0].threshold).toEqual({
      value: 0.57,
      label: "Alert below 57%",
    });
    expect(screen.getByText("now 62%")).toBeInTheDocument();
    expect(screen.getByText("the goal")).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Create alert" }));

    await waitFor(() => expect(h.save).toHaveBeenCalledTimes(3));
    expect(h.save.mock.calls.map(([call]) => call.body.kind)).toEqual([
      "measure_below",
      "measure_above",
      "volume_jump",
    ]);
    expect(h.save.mock.calls[0][0].body).toMatchObject({
      topic_id: "t1",
      threshold: 0.57,
      emails: ["me@example.com"],
    });
    expect(onClose).toHaveBeenCalled();
    expect(enqueueSnackbar.mock.calls[0][0]).toBe(
      "Alert created · Refund status → me@example.com",
    );
  });

  it("warns when the line is one the rate already crossed", () => {
    mount();
    fireEvent.change(
      screen.getByRole("spinbutton", {
        name: "Resolution rate drops below (%)",
      }),
      { target: { value: "95" } },
    );
    expect(
      screen.getByText("It is past this line already: 62% now"),
    ).toBeVisible();
    expect(h.chart.mock.calls.at(-1)[0].threshold.label).toBe(
      "Alert below 95%",
    );
  });

  it("titles the chart with the topic's own measure", () => {
    mount({ measure: "ended_badly", measureLabel: "Ended badly" });
    expect(h.chart.mock.calls.at(-1)[0].title).toBe("Ended badly over time");
  });

  it("needs a condition before it can be created", () => {
    mount();
    for (const name of [
      "Resolution rate drops below",
      "Resolution rate is back above",
      "Sessions grow more than",
    ]) {
      fireEvent.click(screen.getByRole("checkbox", { name }));
    }
    expect(screen.getByText("Pick at least one condition.")).toBeVisible();
    expect(screen.getByRole("button", { name: "Create alert" })).toBeDisabled();
  });

  it("edits the topic's alerts in place and stops tracking", async () => {
    h.alerts.mockReturnValue({
      data: {
        alerts: [
          {
            id: "a1",
            kind: "measure_below",
            measure: "resolution_rate",
            threshold: 0.5,
            send_to: { emails: ["ops@example.com"], slack: true },
          },
          { id: "a2", kind: "volume_jump", threshold: 50 },
        ],
      },
    });
    const onClose = mount();
    expect(
      screen.getByRole("dialog", { name: "Alert on Refund status" }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("checkbox", { name: "Resolution rate is back above" }),
    ).not.toBeChecked();

    fireEvent.click(screen.getByRole("button", { name: "Stop tracking" }));

    await waitFor(() => expect(h.remove).toHaveBeenCalledTimes(2));
    expect(h.remove.mock.calls.map(([call]) => call.alertId)).toEqual([
      "a1",
      "a2",
    ]);
    expect(onClose).toHaveBeenCalled();
    expect(enqueueSnackbar.mock.calls[0][0]).toBe(
      "Stopped tracking Refund status. The alert was removed from Alerts.",
    );
  });
});
