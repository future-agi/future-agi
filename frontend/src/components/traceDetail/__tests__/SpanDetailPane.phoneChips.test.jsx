import React from "react";
import { describe, it, expect } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "src/utils/test-utils";
import SpanDetailPane from "../SpanDetailPane";
import { cssAtWidth } from "./phoneWidth.helpers";

const START = "2026-11-26T03:25:37.000Z";
const span = {
  id: "span-1",
  trace: "trace-1",
  name: "llm-call-5",
  observation_type: "llm",
  status: "OK",
  start_time: START,
  latency_ms: 50,
  prompt_tokens: 125,
  completion_tokens: 45,
  total_tokens: 170,
};

const renderPane = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <SpanDetailPane
        entry={{ observation_span: span }}
        allSpans={[{ observation_span: span, children: [] }]}
        traceStartTime={START}
        projectId="project-1"
        onClose={() => {}}
      />
    </QueryClientProvider>,
  );

const chipOf = (text) => screen.getByText(text).closest(".MuiChip-root");
const labelOf = (text) => screen.getByText(text);

describe("span detail chips at phone width", () => {
  it("wraps a long chip onto more lines instead of cutting it off", () => {
    renderPane();
    const text = /^Start time : /;
    expect(cssAtWidth(labelOf(text), "white-space", 390)).toBe("normal");
    expect(cssAtWidth(chipOf(text), "height", 390)).toBe("auto");
    expect(cssAtWidth(labelOf("Prompt tokens : 125"), "white-space", 390)).toBe(
      "normal",
    );
  });

  it("wraps the start time rather than clipping the zone in a narrow desktop split", () => {
    renderPane();
    const text = /^Start time : /;
    expect(cssAtWidth(labelOf(text), "white-space", 675)).toBe("normal");
    expect(cssAtWidth(chipOf(text), "height", 675)).toBe("auto");
    expect(cssAtWidth(chipOf(text), "max-width", 675)).toBe("100%");
  });

  it("keeps the other desktop chips on one line as before", () => {
    renderPane();
    const text = "Prompt tokens : 125";
    expect(cssAtWidth(labelOf(text), "white-space", 1440)).toBe("nowrap");
    expect(cssAtWidth(chipOf(text), "height", 1440)).not.toBe("auto");
  });
});
