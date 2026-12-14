import React from "react";
import { render, screen } from "@testing-library/react";
import { Typography } from "@mui/material";
import { describe, expect, it, vi } from "vitest";
import { replayIntegration } from "@sentry-internal/replay";
import {
  REPLAY_BLOCK_ATTRIBUTE,
  REPLAY_BLOCK_SELECTOR,
  replayBlockProps,
} from "../replay-block";
import { REPLAY_BLOCK_CLASS } from "../sessionReplayPolicy";
import { createSentryReplay, REPLAY_MASK_ATTRIBUTES } from "../sentry-replay";

vi.mock("@sentry-internal/replay", () => ({
  replayIntegration: vi.fn((options) => ({ name: "Replay", options })),
}));

// Replay bundles its DOM recorder without exporting it, so these tests check
// the marks on each element and the options Replay is created with. Both
// recorders record a marked element as a blocked box.
const replayOptions = () => {
  createSentryReplay();
  return vi.mocked(replayIntegration).mock.calls.at(-1)[0];
};

// Synthetic signed document URL.
const signed = "https://files.example.test/doc/report?sig=synthetic-sig";

describe("replayBlockProps", () => {
  it("returns the Sentry block attribute and the PostHog block class", () => {
    expect(REPLAY_BLOCK_CLASS).toBe("ph-no-capture");
    expect(replayBlockProps()).toEqual({
      "data-sentry-block": "",
      className: "ph-no-capture",
    });
  });

  it("keeps the element's own class", () => {
    expect(replayBlockProps("row-hover-action")).toEqual({
      "data-sentry-block": "",
      className: "row-hover-action ph-no-capture",
    });
  });

  it("marks a rendered element for both recorders", () => {
    render(
      <>
        <Typography {...replayBlockProps()}>{signed}</Typography>
        <Typography>Invoices</Typography>
      </>,
    );
    const selector = replayOptions().block.join(",");
    expect(selector.split(",")).toContain(REPLAY_BLOCK_SELECTOR);
    const link = screen.getByText(signed);
    expect(link).toHaveAttribute(REPLAY_BLOCK_ATTRIBUTE, "");
    expect(link).toHaveClass(REPLAY_BLOCK_CLASS);
    expect(link.matches(selector)).toBe(true);
    // An element without the props stays recorded.
    const other = screen.getByText("Invoices");
    expect(other.matches(selector)).toBe(false);
    expect(other).not.toHaveClass(REPLAY_BLOCK_CLASS);
  });
});

describe("Sentry Replay attribute masking", () => {
  it("masks the listed attributes, URL-valued ones included", () => {
    const options = replayOptions();
    expect(options.maskAttributes).toBe(REPLAY_MASK_ATTRIBUTES);
    expect(REPLAY_MASK_ATTRIBUTES).toEqual([
      "title",
      "placeholder",
      "aria-label",
      "href",
      "src",
      "action",
      "formaction",
      "cite",
      "longdesc",
      "poster",
      "ping",
    ]);
    // Replay applies the list only with maskAllText.
    expect(options.maskAllText).toBe(true);
  });
});
