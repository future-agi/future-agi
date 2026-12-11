import React from "react";
import { render, screen } from "@testing-library/react";
import { Typography } from "@mui/material";
import { describe, expect, it, vi } from "vitest";
import { replayIntegration } from "@sentry-internal/replay";
import {
  REPLAY_BLOCK_ATTRIBUTE,
  REPLAY_BLOCK_LINKS_PROPS,
  REPLAY_BLOCK_SELECTOR,
  replayBlockProps,
} from "../replay-block";
import { REPLAY_BLOCK_CLASS } from "../sessionReplayPolicy";
import { createSentryReplay } from "../sentry-replay";

vi.mock("@sentry-internal/replay", () => ({
  replayIntegration: vi.fn((options) => ({ name: "Replay", options })),
}));

// Replay bundles its DOM recorder without exporting it, so these tests check
// the marks on each element and the selectors Replay is created with. Both
// recorders record a matching element as a blocked box.
const sentryBlockSelector = () => {
  createSentryReplay();
  return vi.mocked(replayIntegration).mock.calls.at(-1)[0].block.join(",");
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
    const selector = sentryBlockSelector();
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

describe("PDF link layer in Sentry Replay", () => {
  it("blocks links in the preview container, not a # anchor or a link elsewhere", () => {
    render(
      <>
        <div {...REPLAY_BLOCK_LINKS_PROPS}>
          <section>
            <a href={signed}>outgoing</a>
            <a href="#">in-page</a>
          </section>
        </div>
        <a href={signed}>elsewhere</a>
      </>,
    );
    const selector = sentryBlockSelector();
    expect(screen.getByText("outgoing").matches(selector)).toBe(true);
    expect(screen.getByText("in-page").matches(selector)).toBe(false);
    expect(screen.getByText("elsewhere").matches(selector)).toBe(false);
  });
});
