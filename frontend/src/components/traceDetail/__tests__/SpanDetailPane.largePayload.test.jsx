import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import {
  MAX_HIGHLIGHT,
  PREVIEW_CHARS,
} from "src/sections/common/Values/CodeBlock";

const jsonViewCalls = vi.hoisted(() => []);

vi.mock("react-json-view-lite", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    JsonView: (props) => {
      jsonViewCalls.push(props);
      return <div data-testid="mock-json-view" />;
    },
  };
});

import {
  ContentCard,
  JsonPreviewBlock,
  collapseLargeNodes,
} from "../SpanDetailPane";

describe("SpanDetailPane large payload guards", () => {
  it("clamps large Raw payloads via CodeBlock preview with Show all toggle", () => {
    const huge = JSON.stringify({
      vectors: "x".repeat(MAX_HIGHLIGHT + 5000),
    });

    render(<ContentCard title="Output" content={huge} viewMode="json" />);

    const showAllBtn = screen.getByRole("button", {
      name: new RegExp(`Show all \\(${huge.length.toLocaleString("en-US")} chars\\)`),
    });
    expect(showAllBtn).toBeInTheDocument();

    const pre = document.querySelector("pre");
    expect(pre).not.toBeNull();
    expect(pre.textContent.length).toBeLessThanOrEqual(PREVIEW_CHARS + 5);

    fireEvent.click(showAllBtn);
    expect(screen.getByRole("button", { name: "Show less" })).toBeInTheDocument();
    // Above MAX_HIGHLIGHT, CodeBlock renders plain text without token spans.
    expect(pre.querySelectorAll("span").length).toBe(0);
    expect(pre.textContent.length).toBe(huge.length);
  });

  it("collapses nested JSON nodes by default for large payloads in JsonPreviewBlock", () => {
    jsonViewCalls.length = 0;
    const hugeOutput = { payload: "a".repeat(MAX_HIGHLIGHT + 1000) };

    render(
      <JsonPreviewBlock
        span={{ name: "embedding" }}
        output={hugeOutput}
        attributes={{}}
      />,
    );

    expect(jsonViewCalls.length).toBeGreaterThan(0);
    const lastProps = jsonViewCalls[jsonViewCalls.length - 1];
    expect(lastProps.shouldExpandNode).toBe(collapseLargeNodes);
    expect(collapseLargeNodes(0)).toBe(true);
    expect(collapseLargeNodes(1)).toBe(false);
    expect(collapseLargeNodes(2)).toBe(false);
  });

  it("keeps small JSON payloads expanded in JsonPreviewBlock", () => {
    jsonViewCalls.length = 0;

    render(
      <JsonPreviewBlock
        span={{ name: "small" }}
        output={{ ok: true }}
        attributes={{}}
      />,
    );

    const lastProps = jsonViewCalls[jsonViewCalls.length - 1];
    expect(lastProps.shouldExpandNode).not.toBe(collapseLargeNodes);
    expect(lastProps.shouldExpandNode(1)).toBe(true);
  });
});
