import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { createTheme } from "@mui/material/styles";

import { palette } from "src/theme/palette";

import RequestVolumeStrip from "../RequestVolumeStrip";
import { volumeSeries } from "../requestVolume";

// A request the gateway refused (a denied tool call, the viewer's budget or
// rate limit) is its own bucket: the volume API counts it in refused_count
// and leaves it out of error_count, and the strip stacks it as Refused, never
// as an error. A window with no refusals reads as before.

const usage = vi.hoisted(() => ({
  result: { isLoading: false, isError: false, data: undefined },
}));
vi.mock("../../shell/page-status", async (importOriginal) => ({
  ...(await importOriginal()),
  isGatewayControlHidden: () => false,
}));
vi.mock("../hooks/useRequestLogs", async (importOriginal) => ({
  ...(await importOriginal()),
  useOldestRequestTime: () => ({
    isLoading: false,
    data: "2026-10-20T09:38:06.404Z",
  }),
  useRequestVolume: () => usage.result,
}));
const charts = vi.hoisted(() => ({ props: null }));
vi.mock("react-apexcharts", () => ({
  default: (props) => {
    charts.props = props;
    return <div data-testid="chart" />;
  },
}));

const LIGHT = createTheme({ palette: palette("light") });

const SERIES = [
  {
    bucket: "2026-10-21T08:00:00Z",
    request_count: 10,
    error_count: 2,
    refused_count: 3,
  },
  {
    bucket: "2026-10-21T09:00:00Z",
    request_count: 5,
    error_count: 0,
    refused_count: 1,
  },
];

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["Date"] });
  vi.setSystemTime(new Date("2026-10-22T08:00:00.000Z"));
  usage.result = {
    isLoading: false,
    isError: false,
    data: { granularity: "hour", series: SERIES },
  };
  charts.props = null;
});
afterEach(() => {
  vi.useRealTimers();
});

describe("refused requests in the volume series", () => {
  it("counts refusals in their own bucket, apart from errors and OK", () => {
    const volume = volumeSeries(SERIES);
    expect(volume.ok.map((p) => p.y)).toEqual([5, 4]);
    expect(volume.errors.map((p) => p.y)).toEqual([2, 0]);
    expect(volume.refused.map((p) => p.y)).toEqual([3, 1]);
    expect(volume).toMatchObject({ requests: 15, failed: 2, refusedTotal: 4 });
  });

  it("never lets errors and refusals add up past the bucket's requests", () => {
    const volume = volumeSeries([
      {
        bucket: "2026-10-21T08:00:00Z",
        request_count: 4,
        error_count: 3,
        refused_count: 6,
      },
    ]);
    expect(volume.refused[0].y).toBe(4);
    expect(volume.errors[0].y).toBe(0);
    expect(volume.ok[0].y).toBe(0);
  });

  it("reads an answer without refused_count as no refusals", () => {
    const volume = volumeSeries([
      { bucket: "2026-10-21T08:00:00Z", request_count: 4, error_count: 1 },
    ]);
    expect(volume).toMatchObject({ requests: 4, failed: 1, refusedTotal: 0 });
    expect(volume.ok[0].y).toBe(3);
  });
});

describe("the Logs volume strip with refused requests", () => {
  it("stacks Refused as its own series, in the warning colour, never in Errors", () => {
    render(<RequestVolumeStrip filters={{}} />);
    expect(charts.props.series.map((s) => s.name)).toEqual([
      "OK",
      "Errors",
      "Refused",
    ]);
    expect(charts.props.series[0].data.map((p) => p.y)).toEqual([5, 4]);
    expect(charts.props.series[1].data.map((p) => p.y)).toEqual([2, 0]);
    expect(charts.props.series[2].data.map((p) => p.y)).toEqual([3, 1]);
    expect(charts.props.options.colors).toEqual([
      LIGHT.palette.info.main,
      LIGHT.palette.error.main,
      LIGHT.palette.warning.main,
    ]);
    expect(screen.getByText("Refused")).toBeInTheDocument();
    expect(
      screen.getByRole("img", {
        name: /: 15 requests, 2 errors, 4 refused\.$/,
      }),
    ).toBeInTheDocument();
  });

  it("reads as before when the window has no refusals", () => {
    usage.result.data = {
      granularity: "hour",
      series: SERIES.map((p) => ({ ...p, refused_count: 0 })),
    };
    render(<RequestVolumeStrip filters={{}} />);
    expect(charts.props.series.map((s) => s.name)).toEqual(["OK", "Errors"]);
    expect(screen.queryByText("Refused")).toBeNull();
    expect(
      screen.getByRole("img", { name: /: 15 requests, 2 errors\.$/ }),
    ).toBeInTheDocument();
  });
});
