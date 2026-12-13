import React from "react";
import { render, screen } from "@testing-library/react";
import { Box, Drawer, Popper, Portal, Tooltip } from "@mui/material";
import { ThemeProvider, createTheme, useTheme } from "@mui/material/styles";
import { afterEach, describe, expect, it, vi } from "vitest";
import { replayIntegration } from "@sentry-internal/replay";
import InsightsReplayScope from "src/components/insights-replay-scope";
import {
  INSIGHTS_REPLAY_BLOCK_PROPS,
  INSIGHTS_REPLAY_BLOCK_SELECTOR,
  isInsightsContext,
} from "../insights-telemetry";
import { createSentryReplay } from "../sentry-replay";

vi.mock("@sentry-internal/replay", () => ({
  replayIntegration: vi.fn((options) => ({ name: "Replay", options })),
}));

// Replay bundles its DOM recorder without exporting it, so these tests check
// the two halves of blocking: the attribute on each Insights root and portal,
// and the selector in the options Replay is created with.
const title = "zzAcmePricingObjectionsQq";
const appTheme = createTheme({
  palette: { primary: { main: "#123456" } },
  components: { MuiModal: { defaultProps: { disableScrollLock: true } } },
});

afterEach(() => window.history.replaceState(null, "", "/"));

function InsightsPage() {
  return (
    <InsightsReplayScope>
      <Box {...INSIGHTS_REPLAY_BLOCK_PROPS} data-testid="page-root">
        <span title={title}>{title}</span>
        <Drawer open anchor="right">
          <div data-testid="drawer-body">{title}</div>
        </Drawer>
        <Popper open anchorEl={document.body}>
          <div data-testid="popper-body">{title}</div>
        </Popper>
        <Tooltip open title={<span data-testid="tooltip-body">{title}</span>}>
          <button type="button">Open</button>
        </Tooltip>
      </Box>
    </InsightsReplayScope>
  );
}

function replayOptions() {
  createSentryReplay();
  return vi.mocked(replayIntegration).mock.calls.at(-1)[0];
}

describe("Replay blocking on Insights pages", () => {
  it("adds the block selector to the Replay options", () => {
    const options = replayOptions();
    expect(INSIGHTS_REPLAY_BLOCK_SELECTOR).toBe("[data-sentry-block]");
    expect(options.block).toContain(INSIGHTS_REPLAY_BLOCK_SELECTOR);
    expect(options.maskAllText).toBe(true);
    expect(options.blockAllMedia).toBe(true);
  });

  it("blocks the page root and its portalled drawer, popper and tooltip", () => {
    render(
      <ThemeProvider theme={appTheme}>
        <InsightsPage />
      </ThemeProvider>,
    );
    const selector = replayOptions().block.join(",");
    const root = screen.getByTestId("page-root");
    expect(root.matches(selector)).toBe(true);
    for (const id of ["drawer-body", "popper-body", "tooltip-body"]) {
      const body = screen.getByTestId(id);
      // Rendered into document.body, outside the page root...
      expect(root.contains(body)).toBe(false);
      // ...under a portal root that Replay blocks on its own.
      const portal = body.closest(selector);
      expect(portal).not.toBeNull();
      expect(portal).not.toBe(root);
      expect(portal.parentElement).toBe(document.body);
    }
  });

  it("blocks a persistent drawer that a Portal moves out of the page", () => {
    render(
      <ThemeProvider theme={appTheme}>
        <InsightsReplayScope>
          <Box {...INSIGHTS_REPLAY_BLOCK_PROPS} data-testid="page-root">
            <Portal>
              <Drawer open anchor="right" variant="persistent">
                <div data-testid="persistent-drawer-body">{title}</div>
              </Drawer>
            </Portal>
          </Box>
        </InsightsReplayScope>
      </ThemeProvider>,
    );
    const root = screen.getByTestId("page-root");
    const body = screen.getByTestId("persistent-drawer-body");
    expect(root.contains(body)).toBe(false);
    const drawer = body.closest(INSIGHTS_REPLAY_BLOCK_SELECTOR);
    expect(drawer).not.toBeNull();
    expect(drawer).not.toBe(root);
    expect(drawer.parentElement).toBe(document.body);
  });

  it("blocks portals without an app theme above the scope", () => {
    render(<InsightsPage />);
    const drawer = screen.getByTestId("drawer-body");
    expect(drawer.closest(INSIGHTS_REPLAY_BLOCK_SELECTOR)).not.toBeNull();
  });

  it("leaves portals outside an Insights scope unblocked", () => {
    render(
      <ThemeProvider theme={appTheme}>
        <Drawer open anchor="right">
          <div data-testid="other-drawer">{title}</div>
        </Drawer>
      </ThemeProvider>,
    );
    const drawer = screen.getByTestId("other-drawer");
    expect(drawer.closest(INSIGHTS_REPLAY_BLOCK_SELECTOR)).toBeNull();
  });

  it("keeps the app theme and its default props inside the scope", () => {
    const seen = {};
    function Probe() {
      seen.theme = useTheme();
      return null;
    }
    render(
      <ThemeProvider theme={appTheme}>
        <InsightsReplayScope>
          <Probe />
        </InsightsReplayScope>
      </ThemeProvider>,
    );
    expect(seen.theme.palette.primary.main).toBe("#123456");
    expect(seen.theme.components.MuiModal.defaultProps).toEqual({
      disableScrollLock: true,
      ...INSIGHTS_REPLAY_BLOCK_PROPS,
    });
    expect(seen.theme.components.MuiPopper.defaultProps).toEqual(
      INSIGHTS_REPLAY_BLOCK_PROPS,
    );
    expect(seen.theme.components.MuiDrawer.defaultProps).toEqual(
      INSIGHTS_REPLAY_BLOCK_PROPS,
    );
  });

  it("drops every recording frame while an Insights page is open", () => {
    window.history.replaceState(null, "", "/dashboard/insights/p1/reports");
    const { beforeAddRecordingEvent } = replayOptions();
    expect(
      beforeAddRecordingEvent({
        type: 5,
        timestamp: 1,
        data: { tag: "breadcrumb", payload: { category: "ui.click" } },
      }),
    ).toBe(null);
  });

  it("chains the Insights recording scrubber after the SAML one", () => {
    // A click recorded on an Insights page reaches the hook after the user
    // has moved on; the frame's time ties it to the Insights page.
    window.history.replaceState(null, "", "/dashboard/insights/p1/reports");
    isInsightsContext();
    window.history.replaceState(null, "", "/dashboard/projects");
    const { beforeAddRecordingEvent } = replayOptions();
    const result = beforeAddRecordingEvent({
      type: 5,
      timestamp: 1,
      data: {
        tag: "breadcrumb",
        payload: {
          timestamp: 1,
          type: "default",
          category: "ui.click",
          message: `div > button[title="${title}"]`,
          data: {
            nodeId: 3,
            node: {
              id: 3,
              tagName: "button",
              textContent: title,
              attributes: { title },
            },
            url: "https://app.invalid/dashboard?keep=1&saml_code=example",
          },
        },
      },
    });
    expect(JSON.stringify(result)).not.toContain(title);
    expect(JSON.stringify(result)).not.toContain("saml_code");
    expect(result.data.payload.message).toBe("button");
  });
});
