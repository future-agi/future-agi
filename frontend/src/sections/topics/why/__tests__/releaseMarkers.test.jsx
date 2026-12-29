import React from "react";
import { renderHook, waitFor } from "@testing-library/react";
import {
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { createTheme } from "@mui/material/styles";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

// Only the transport is mocked: paths go through the real apiPath.
vi.mock("src/utils/axios", () => ({ default: { get: vi.fn() } }));
// The app's query error toast is watched here.
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));

import { enqueueSnackbar } from "notistack";
import axios from "src/utils/axios";
import { handleError } from "src/utils/queryErrorHandler";
import { setTopicsTabOverride } from "../../topicsTabFlag";
import { setWhyExplainerOverride } from "../whyExplainerFlag";
import {
  markersInWindow,
  onDailyChart,
  releaseAnnotations,
  releaseLabel,
  releasesText,
  useReleaseMarkers,
  windowBounds,
} from "../releaseMarkers";

const theme = createTheme({ palette: palette("light") });

const marker = (id, name, at) => ({
  id,
  project_id: "p1",
  kind: "release",
  name,
  at,
  source: "api",
  metadata: {},
  created_at: at,
});

const MARKERS = [
  marker("m2", "v1.5.0", "2026-12-05T09:00:00+00:00"),
  marker("m1", "v1.4.2", "2026-11-28T10:00:00+00:00"),
  marker("m0", "v1.3.0", "2026-11-20T08:30:00+00:00"),
];

const WINDOW = {
  start: "2026-11-18T00:00:00+00:00",
  end: "2026-12-02T00:00:00+00:00",
};

function renderMarkers(window = WINDOW, options = undefined) {
  const client = new QueryClient({
    defaultOptions: { queries: { retryDelay: 0 } },
  });
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook(() => useReleaseMarkers("p1", window, options), {
    wrapper,
  });
}

// Lets a read that was started settle before asserting it changed nothing.
const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

beforeEach(() => {
  setTopicsTabOverride(true);
  setWhyExplainerOverride(true);
  vi.mocked(axios.get).mockReset();
  vi.mocked(enqueueSnackbar).mockClear();
});

// What every read of the list sends besides its parameters: the signal, and
// that a licence refusal is said in place rather than in the app's toast.
const READ = { signal: expect.anything(), upgradeRefusalHandled: true };

afterEach(() => {
  setTopicsTabOverride(null);
  setWhyExplainerOverride(null);
});

describe("release lines", () => {
  it("labels a release with its name and UTC day", () => {
    const [release] = markersInWindow([MARKERS[1]]);
    expect(releaseLabel(release)).toBe("v1.4.2 · Nov 28");
  });

  it("keeps the releases in the window, oldest first", () => {
    expect(markersInWindow(MARKERS, WINDOW).map((m) => m.name)).toEqual([
      "v1.3.0",
      "v1.4.2",
    ]);
    expect(
      markersInWindow(MARKERS, [WINDOW.start, "2026-12-31T00:00:00Z"]).map(
        (m) => m.id,
      ),
    ).toEqual(["m0", "m1", "m2"]);
    expect(markersInWindow(MARKERS).map((m) => m.id)).toEqual([
      "m0",
      "m1",
      "m2",
    ]);
  });

  it("keeps a window's start and leaves its end out", () => {
    // A run's window ends where the next one starts.
    const window = [MARKERS[2].at, MARKERS[1].at];
    expect(markersInWindow(MARKERS, window).map((m) => m.id)).toEqual(["m0"]);
  });

  it("names the releases drawn for screen readers", () => {
    const releases = markersInWindow(MARKERS, WINDOW);
    expect(releasesText(releases)).toBe(
      "Releases: v1.3.0 on Nov 20, v1.4.2 on Nov 28",
    );
    expect(releasesText([])).toBe("");
  });

  it("drops a release with no name or no time, and any for a bad window", () => {
    expect(
      markersInWindow([
        marker("a", "  ", "2026-11-28T10:00:00Z"),
        marker("b", "v2", "not a time"),
        null,
      ]),
    ).toEqual([]);
    expect(markersInWindow(MARKERS, { start: "x", end: WINDOW.end })).toEqual(
      [],
    );
    expect(windowBounds({ start: WINDOW.end, end: WINDOW.start })).toBeNull();
  });

  it("turns releases into dashed, labelled x-axis annotations", () => {
    const annotations = releaseAnnotations(
      markersInWindow(MARKERS, WINDOW),
      theme,
    );
    expect(annotations.map((a) => a.label.text)).toEqual([
      "v1.3.0 · Nov 20",
      "v1.4.2 · Nov 28",
    ]);
    expect(annotations[1].x).toBe(Date.parse("2026-11-28T10:00:00Z"));
    expect(annotations[1].strokeDashArray).toBeGreaterThan(0);
    expect(annotations[1].x2).toBeUndefined();
    expect(releaseAnnotations([], theme)).toEqual([]);
    expect(releaseAnnotations(null, theme)).toEqual([]);
  });

  it("draws the release the change shows from on the onset's midnight on a daily chart, and names that day", () => {
    const HOUR = 3600 * 1000;
    // The change shows from Nov 29.
    const onset = Date.parse("2026-11-29T00:00:00Z");
    // A minute before that midnight, as a CI release often lands; one on
    // the midnight itself; one early on Nov 29; and one days before.
    const late = { id: "m1", name: "v1.4.2", t: onset - 60 * 1000 };
    const onTime = { id: "m2", name: "v1.5.0", t: onset };
    const early = { id: "m3", name: "v1.5.1", t: onset + 6 * HOUR };
    const away = { id: "m0", name: "v1.3.0", t: onset - 3 * 24 * HOUR };
    const drawn = onDailyChart([away, late, onTime, early], onset);
    expect(drawn).toEqual([
      away,
      { ...late, t: onset, moved: true },
      onTime,
      { ...early, t: onset, moved: true },
    ]);
    // Any other release stays at its own time, where its dot is.
    expect(drawn[0]).toBe(away);
    expect(drawn[2]).toBe(onTime);
    expect(drawn.map((release) => releaseLabel(release))).toEqual([
      "v1.3.0 · Nov 26",
      "v1.4.2 · from Nov 29",
      "v1.5.0 · Nov 29",
      "v1.5.1 · from Nov 29",
    ]);
    expect(releasesText(drawn.slice(1, 3))).toBe(
      "Releases: v1.4.2 from Nov 29, v1.5.0 on Nov 29",
    );
    expect(releaseAnnotations(drawn, theme).map((a) => a.x)).toEqual([
      away.t,
      onset,
      onset,
      onset,
    ]);
    // Half a day or more away it is another release.
    const apart = { id: "m4", name: "v1.6.0", t: onset - 12 * HOUR };
    expect(onDailyChart([apart], onset)).toEqual([apart]);
    expect(onDailyChart(null, onset)).toEqual([]);
    expect(onDailyChart([late], null)).toEqual([late]);
  });

  it("draws the release a comparison was read around on the onset's midnight, however far into its day", () => {
    // Released early on Nov 28: the comparison leaves that day out, and its
    // after days start on Nov 29.
    const onset = Date.parse("2026-11-29T00:00:00Z");
    const found = Date.parse("2026-11-28T06:00:00Z");
    const compared = { id: "m1", name: "v1.4.2", t: found };
    expect(onDailyChart([compared], onset, found)).toEqual([
      { ...compared, t: onset, moved: true },
    ]);
    // The same release, with the change found elsewhere, stays.
    expect(onDailyChart([compared], onset)).toEqual([compared]);
  });
});

describe("useReleaseMarkers", () => {
  it("reads the project's releases and keeps those in the window", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: MARKERS } },
    });
    const { result } = renderMarkers();
    await waitFor(() => expect(result.current).toHaveLength(2));
    expect(result.current.map((m) => m.name)).toEqual(["v1.3.0", "v1.4.2"]);
    // The server takes the window before its limit on how many it lists, so
    // newer releases never crowd out an older chart's.
    expect(axios.get).toHaveBeenCalledWith("/tracer/why/markers/", {
      params: {
        project_id: "p1",
        start: "2026-11-18T00:00:00.000Z",
        end: "2026-12-02T00:00:00.000Z",
      },
      ...READ,
    });
  });

  it("keeps the lines while a live run's moving window end loads", async () => {
    vi.mocked(axios.get)
      .mockResolvedValueOnce({ data: { result: { markers: MARKERS } } })
      .mockReturnValueOnce(new Promise(() => {}));
    const client = new QueryClient();
    const wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { result, rerender } = renderHook(
      ({ window }) => useReleaseMarkers("p1", window),
      { wrapper, initialProps: { window: WINDOW } },
    );
    await waitFor(() => expect(result.current).toHaveLength(2));
    // A few seconds later: the same hour asks the server nothing new.
    rerender({ window: { ...WINDOW, end: "2026-12-01T23:59:58+00:00" } });
    await tick();
    expect(axios.get).toHaveBeenCalledTimes(1);
    // Past the hour it asks again, and draws what it has meanwhile.
    rerender({ window: { ...WINDOW, end: "2026-12-02T00:00:05+00:00" } });
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));
    expect(axios.get).toHaveBeenLastCalledWith("/tracer/why/markers/", {
      params: {
        project_id: "p1",
        start: "2026-11-18T00:00:00.000Z",
        end: "2026-12-02T01:00:00.000Z",
      },
      ...READ,
    });
    expect(result.current.map((m) => m.name)).toEqual(["v1.3.0", "v1.4.2"]);
  });

  it("reads once an hour for a live run whose window starts at now", async () => {
    // A live run with no rows yet: its window starts at now and ends a
    // minute later, both moving with each poll.
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: MARKERS } },
    });
    const client = new QueryClient();
    const wrapper = ({ children }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    );
    const { rerender } = renderHook(
      ({ window }) => useReleaseMarkers("p1", window),
      {
        wrapper,
        initialProps: {
          window: {
            start: "2026-12-05T14:23:05+00:00",
            end: "2026-12-05T14:24:05+00:00",
          },
        },
      },
    );
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(1));
    expect(axios.get).toHaveBeenCalledWith("/tracer/why/markers/", {
      params: {
        project_id: "p1",
        start: "2026-12-05T14:00:00.000Z",
        end: "2026-12-05T15:00:00.000Z",
      },
      ...READ,
    });
    // The next poll, seconds later, asks the server nothing new.
    rerender({
      window: {
        start: "2026-12-05T14:23:10+00:00",
        end: "2026-12-05T14:24:10+00:00",
      },
    });
    await tick();
    expect(axios.get).toHaveBeenCalledTimes(1);
  });

  it("reads the newest releases with no window", async () => {
    vi.mocked(axios.get).mockResolvedValue({
      data: { result: { markers: MARKERS } },
    });
    const { result } = renderMarkers(null);
    await waitFor(() => expect(result.current).toHaveLength(3));
    expect(axios.get).toHaveBeenCalledWith("/tracer/why/markers/", {
      params: { project_id: "p1" },
      ...READ,
    });
  });

  it("draws none when the list is refused with 404", async () => {
    vi.mocked(axios.get).mockRejectedValue({ statusCode: 404 });
    const { result } = renderMarkers();
    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(1));
    await tick();
    expect(result.current).toEqual([]);
    // A refusal is final: no retry.
    expect(axios.get).toHaveBeenCalledTimes(1);
  });

  it.each([404, 402])(
    "raises no app toast when the list is refused with %s",
    async (statusCode) => {
      vi.mocked(axios.get).mockRejectedValue({
        statusCode,
        result: "Not available.",
      });
      // The app's own query error handler, which toasts a failed read
      // unless the read says it reports the failure itself.
      const client = new QueryClient({
        queryCache: new QueryCache({ onError: handleError }),
      });
      const wrapper = ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      );
      const { result } = renderHook(() => useReleaseMarkers("p1", WINDOW), {
        wrapper,
      });
      await waitFor(() =>
        expect(client.getQueryCache().getAll()[0]?.state.status).toBe("error"),
      );
      expect(result.current).toEqual([]);
      expect(enqueueSnackbar).not.toHaveBeenCalled();
    },
  );

  it("reads nothing and draws none with the explainer flag off", async () => {
    setWhyExplainerOverride(false);
    const { result } = renderMarkers();
    await tick();
    expect(result.current).toEqual([]);
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("reads nothing and draws none with the Topics flag off", async () => {
    setTopicsTabOverride(false);
    const { result } = renderMarkers();
    await tick();
    expect(result.current).toEqual([]);
    expect(axios.get).not.toHaveBeenCalled();
  });

  it("reads nothing while the caller holds it off", async () => {
    const { result } = renderMarkers(WINDOW, { enabled: false });
    await tick();
    expect(result.current).toEqual([]);
    expect(axios.get).not.toHaveBeenCalled();
  });
});
