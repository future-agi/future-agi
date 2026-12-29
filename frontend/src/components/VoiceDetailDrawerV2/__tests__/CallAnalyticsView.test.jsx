import { describe, expect, it } from "vitest";
import { render, screen } from "src/utils/test-utils";
import CallAnalyticsView from "../CallAnalyticsView";
import { fmtWpm } from "../formatters";

describe("fmtWpm", () => {
  it("rounds precise WPM metrics for display", () => {
    expect(fmtWpm(259.30878424)).toBe("259");
    expect(fmtWpm(176.81041613388277)).toBe("177");
  });

  it("preserves the empty metric placeholder", () => {
    expect(fmtWpm(null)).toBe("—");
  });
});

describe("CallAnalyticsView TTFW", () => {
  it("prefers server ttfwMs over transcript turn timestamps", () => {
    render(
      <CallAnalyticsView
        transcript={[
          { role: "user", content: "Hello?", start: 2.0, end: 3.0 },
          {
            role: "assistant",
            content: "Hi, thanks for calling.",
            start: 46.6,
            end: 49.0,
          },
        ]}
        apiMetrics={{ ttfwMs: 1500, mediaConnectedOffsetMs: 45_100 }}
      />,
    );

    const ttfwLabel = screen.getByText("TTFW");
    expect(ttfwLabel.parentElement).toHaveTextContent("1500ms");
    expect(ttfwLabel.parentElement).not.toHaveTextContent("46600ms");
    expect(ttfwLabel.parentElement).not.toHaveTextContent("2000ms");
  });

  it("falls back to first assistant turn minus mediaConnectedOffsetMs, ignoring earlier user turns", () => {
    render(
      <CallAnalyticsView
        transcript={[
          { role: "user", content: "Anyone there?", start: 4.0, end: 5.0 },
          {
            role: "assistant",
            content: "Welcome to Quillbase.",
            start: 13.5,
            end: 15.0,
          },
        ]}
        apiMetrics={{ mediaConnectedOffsetMs: 12_000 }}
      />,
    );

    const ttfwLabel = screen.getByText("TTFW");
    expect(ttfwLabel.parentElement).toHaveTextContent("1500ms");
  });

  it("falls back to first assistant turn start when mediaConnectedOffsetMs is absent", () => {
    render(
      <CallAnalyticsView
        transcript={[
          { role: "user", content: "Hello?", start: 1.0, end: 2.0 },
          { role: "assistant", content: "Hi there.", start: 4.5, end: 6.0 },
        ]}
      />,
    );

    const ttfwLabel = screen.getByText("TTFW");
    expect(ttfwLabel.parentElement).toHaveTextContent("4500ms");
  });

  it("renders empty placeholder when only user turns exist and server ttfwMs is absent", () => {
    render(
      <CallAnalyticsView
        transcript={[{ role: "user", content: "Hello?", start: 2.0, end: 3.0 }]}
      />,
    );

    const ttfwLabel = screen.getByText("TTFW");
    expect(ttfwLabel.parentElement).toHaveTextContent("—");
  });

  it("renders empty state when only mediaConnectedOffsetMs is present with an empty transcript", () => {
    render(
      <CallAnalyticsView
        transcript={[]}
        apiMetrics={{ mediaConnectedOffsetMs: 12_000 }}
      />,
    );

    expect(
      screen.getByText("No call analytics data available"),
    ).toBeInTheDocument();
  });
});
