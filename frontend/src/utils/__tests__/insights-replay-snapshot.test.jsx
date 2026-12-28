import React from "react";
import { cleanup, render, screen } from "@testing-library/react";
import { Box, Drawer, Popper, Portal, Tooltip } from "@mui/material";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, describe, expect, it } from "vitest";
import { replayIntegration } from "@sentry-internal/replay";
import InsightsReplayScope from "src/components/insights-replay-scope";
import { INSIGHTS_REPLAY_BLOCK_PROPS } from "../insights-telemetry";
import { createSentryReplay } from "../sentry-replay";

const PAGE_TEXT = "zzAcmeInsightsPageCustomerTextQq";
const DRAWER_TEXT = "zzAcmeInsightsDrawerCustomerTextQq";
const DRAWER_ATTR = "zzAcmeInsightsDrawerAttrQq";
const PERSISTENT_DRAWER_TEXT = "zzAcmeInsightsPersistentDrawerTextQq";
const POPPER_TEXT = "zzAcmeInsightsPopperCustomerTextQq";
const POPPER_ATTR = "zzAcmeInsightsPopperAttrQq";
const TOOLTIP_TEXT = "zzAcmeInsightsTooltipCustomerTextQq";

const appTheme = createTheme({
  components: { MuiModal: { defaultProps: { disableScrollLock: true } } },
});

const fakeClient = {
  getOptions: () => ({
    replaysSessionSampleRate: 0,
    replaysOnErrorSampleRate: 0,
  }),
  getIntegrationByName: () => undefined,
};

let activeReplay = null;

async function captureFullSnapshot(replay) {
  activeReplay = replay;
  // In Vitest jsdom, @sentry/core's isBrowser() is false because process is
  // defined, so afterAllSetup() returns early before creating _replay.
  // Calling _setup() directly initializes the real bundled rrweb recorder.
  replay._setup(fakeClient);
  replay.startBuffering();
  const raw = await replay._replay.eventBuffer.finish();
  const events = JSON.parse(raw);
  const fullSnapshot = events.find((event) => event.type === 2);
  expect(fullSnapshot).toBeDefined();
  return JSON.stringify(fullSnapshot);
}

afterEach(async () => {
  if (activeReplay) {
    await activeReplay.stop();
    activeReplay._isInitialized = false;
    activeReplay = null;
  }
  cleanup();
  window.history.replaceState(null, "", "/");
});

function InsightsPageWithOverlays() {
  return (
    <>
      <div data-testid="outer-shell" data-marker="outer-shell-visible">
        OuterShell
      </div>
      <InsightsReplayScope>
        <Box {...INSIGHTS_REPLAY_BLOCK_PROPS} data-testid="page-root">
          <span data-testid="insights-page-text" title={PAGE_TEXT}>
            {PAGE_TEXT}
          </span>
          <Drawer open anchor="right">
            <div data-testid="drawer-body" data-customer-note={DRAWER_ATTR}>
              {DRAWER_TEXT}
            </div>
          </Drawer>
          <Portal>
            <Drawer open anchor="right" variant="persistent">
              <div data-testid="persistent-drawer-body">
                {PERSISTENT_DRAWER_TEXT}
              </div>
            </Drawer>
          </Portal>
          <Popper open anchorEl={document.body}>
            <div data-testid="popper-body" data-customer-note={POPPER_ATTR}>
              {POPPER_TEXT}
            </div>
          </Popper>
          <Tooltip
            open
            title={<span data-testid="tooltip-body">{TOOLTIP_TEXT}</span>}
          >
            <button type="button">Inspect</button>
          </Tooltip>
        </Box>
      </InsightsReplayScope>
    </>
  );
}

describe("Insights session replay rrweb snapshot blocking", () => {
  it("records no customer text, attributes, or child nodes from Insights drawers and poppers", async () => {
    window.history.replaceState(null, "", "/dashboard/insights/p1/reports");
    render(
      <ThemeProvider theme={appTheme}>
        <InsightsPageWithOverlays />
      </ThemeProvider>,
    );

    // Confirm the customer content is actually mounted in the DOM before snapshotting.
    expect(screen.getByTestId("drawer-body")).toHaveTextContent(DRAWER_TEXT);
    expect(screen.getByTestId("persistent-drawer-body")).toHaveTextContent(
      PERSISTENT_DRAWER_TEXT,
    );
    expect(screen.getByTestId("popper-body")).toHaveTextContent(POPPER_TEXT);
    expect(screen.getByTestId("tooltip-body")).toHaveTextContent(TOOLTIP_TEXT);

    const snapshotJson = await captureFullSnapshot(createSentryReplay());

    // Non-vacuous check: the real rrweb recorder serialized the surrounding DOM.
    expect(snapshotJson).toContain("outer-shell");
    expect(snapshotJson).toContain("outer-shell-visible");

    // Blocked roots and portals must exclude customer text, attributes, and inner nodes.
    for (const forbidden of [
      PAGE_TEXT,
      DRAWER_TEXT,
      DRAWER_ATTR,
      PERSISTENT_DRAWER_TEXT,
      POPPER_TEXT,
      POPPER_ATTR,
      TOOLTIP_TEXT,
      "insights-page-text",
      "drawer-body",
      "persistent-drawer-body",
      "popper-body",
      "tooltip-body",
    ]) {
      expect(snapshotJson).not.toContain(forbidden);
    }
  });

  it("fails to exclude drawer and popper text when rendered outside InsightsReplayScope", async () => {
    render(
      <ThemeProvider theme={appTheme}>
        <Drawer open anchor="right">
          <div data-testid="unscoped-drawer-body" data-customer-note={DRAWER_ATTR}>
            {DRAWER_TEXT}
          </div>
        </Drawer>
        <Popper open anchorEl={document.body}>
          <div data-testid="unscoped-popper-body" data-customer-note={POPPER_ATTR}>
            {POPPER_TEXT}
          </div>
        </Popper>
      </ThemeProvider>,
    );

    // Use unmasked text with the same block selector to prove blocking itself is what
    // prevents customer text from reaching the recorded snapshot.
    const snapshotJson = await captureFullSnapshot(
      replayIntegration({
        useCompression: false,
        maskAllText: false,
        blockAllMedia: true,
        block: ["[data-sentry-block]"],
      }),
    );

    expect(snapshotJson).toContain("unscoped-drawer-body");
    expect(snapshotJson).toContain(DRAWER_TEXT);
    expect(snapshotJson).toContain(DRAWER_ATTR);
    expect(snapshotJson).toContain("unscoped-popper-body");
    expect(snapshotJson).toContain(POPPER_TEXT);
    expect(snapshotJson).toContain(POPPER_ATTR);
  });
});
