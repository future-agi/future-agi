import { describe, expect, it } from "vitest";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { render as rtlRender, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import { render } from "src/utils/test-utils";
import { palette } from "src/theme/palette";
import { LIVE_VIEW_FIXTURES } from "src/api/simulate-environments/__mocks__/liveView";

import LiveEpochBar from "../LiveEpochBar";
import {
  LIVE_EPOCH_BAR_COPY,
  LIVE_EPOCH_STEP,
  LIVE_EPOCH_STEP_LABEL,
  resolveEpochStepLabel,
  sanitizeEpochUrl,
} from "../liveEpochBar.constants";

const BASE_EPOCH = {
  fix_run_id: "99999999-9999-4999-8999-999999999999",
  issue_id: "ISS-4603",
  step: LIVE_EPOCH_STEP.REPRODUCE,
  url: "/dashboard/simulate/environments/33333333-3333-4333-8333-333333333333/improvements/99999999-9999-4999-8999-999999999999",
};

const testTheme = createTheme({
  palette: palette("light"),
  spacing: (factor) => `${0.25 * factor}rem`,
});

function LocationEcho() {
  const location = useLocation();
  return (
    <div data-testid="current-location">
      {`${location.pathname}${location.search}${location.hash}`}
    </div>
  );
}

describe("liveEpochBar.constants", () => {
  it("defines every canonical LiveEpochStep enum value with a plain-English label", () => {
    expect(Object.values(LIVE_EPOCH_STEP)).toEqual([
      "variations",
      "reproduce",
      "diagnose",
      "search",
      "verify",
    ]);

    for (const stepValue of Object.values(LIVE_EPOCH_STEP)) {
      const label = resolveEpochStepLabel(stepValue);
      expect(typeof label).toBe("string");
      expect(label.length).toBeGreaterThan(0);
      expect(LIVE_EPOCH_STEP_LABEL[stepValue]).toBe(label);
    }
  });

  it("returns null for unknown, non-string, or prototype-property steps", () => {
    expect(resolveEpochStepLabel("unknown_step")).toBeNull();
    expect(resolveEpochStepLabel("")).toBeNull();
    expect(resolveEpochStepLabel(null)).toBeNull();
    expect(resolveEpochStepLabel(undefined)).toBeNull();
    expect(resolveEpochStepLabel("toString")).toBeNull();
    expect(resolveEpochStepLabel("constructor")).toBeNull();
  });

  describe("sanitizeEpochUrl", () => {
    const origin = "https://app.futureagi.com";

    it("keeps safe app-relative paths including query and hash", () => {
      const target =
        "/dashboard/simulate/environments/env-1/improvements/fix-1?tab=trials#step-1";
      expect(sanitizeEpochUrl(target, origin)).toBe(target);
      expect(sanitizeEpochUrl(`  ${target}  `, origin)).toBe(target);
    });

    it("normalizes same-origin http/https URLs into app-relative paths", () => {
      expect(
        sanitizeEpochUrl(
          "https://app.futureagi.com/dashboard/simulate/environments/env-1/improvements/fix-1?tab=changes#top",
          origin,
        ),
      ).toBe(
        "/dashboard/simulate/environments/env-1/improvements/fix-1?tab=changes#top",
      );
    });

    it("rejects cross-origin, protocol-relative, backslash, credential, and script URLs", () => {
      const scriptUrl = ["java", "script:alert(1)"].join("");
      const dataUrl = ["data", ":text/html,<script>alert(1)</script>"].join("");
      const vbUrl = ["vb", "script:msgbox(1)"].join("");

      const unsafeUrls = [
        null,
        undefined,
        "",
        "   ",
        "dashboard/simulate/environments/env-1/improvements/fix-1",
        "//evil.example/improvements/fix-1",
        "///evil.example/improvements/fix-1",
        "/\\evil.example/improvements/fix-1",
        "/dashboard/simulate\\evil",
        "https://evil.example/dashboard/simulate/environments/env-1/improvements/fix-1",
        "http://app.futureagi.com/dashboard/simulate/environments/env-1/improvements/fix-1",
        "https://app.futureagi.com//evil.example/phish",
        "https://user:pass@app.futureagi.com/dashboard/simulate/improvements/fix-1",
        "/dashboard/simulate\n/improvements/fix-1",
        "/dashboard/simulate\r/improvements/fix-1",
        "/dashboard/simulate\x00/improvements/fix-1",
        scriptUrl,
        dataUrl,
        vbUrl,
      ];

      for (const candidate of unsafeUrls) {
        expect(sanitizeEpochUrl(candidate, origin)).toBeNull();
      }
    });

    it("rejects absolute URLs when current origin is missing or opaque", () => {
      const absoluteUrl =
        "https://app.futureagi.com/dashboard/simulate/improvements/fix-1";
      expect(sanitizeEpochUrl(absoluteUrl, "")).toBeNull();
      expect(sanitizeEpochUrl(absoluteUrl, "null")).toBeNull();
    });
  });
});

describe("LiveEpochBar", () => {
  it("returns null when epoch is null or undefined", () => {
    const { container: nullContainer } = render(
      <LiveEpochBar epoch={LIVE_VIEW_FIXTURES.snapshotRunning.run.epoch} />,
    );
    expect(nullContainer).toBeEmptyDOMElement();

    const { container: undefinedContainer } = render(<LiveEpochBar />);
    expect(undefinedContainer).toBeEmptyDOMElement();
  });

  it("renders exact reproduce copy and links to epoch.url", () => {
    render(<LiveEpochBar epoch={BASE_EPOCH} />);

    const bar = screen.getByTestId("live-epoch-bar");
    expect(bar).toHaveAttribute("aria-label", LIVE_EPOCH_BAR_COPY.regionLabel);
    expect(screen.getByTestId("live-epoch-bar-text")).toHaveTextContent(
      "Epoch for ISS-4603 · step 1, reproduce on today's agent · View epoch progress",
    );

    const link = screen.getByRole("link", { name: "View epoch progress" });
    expect(link).toHaveAttribute("href", BASE_EPOCH.url);
  });

  it.each([
    [
      LIVE_EPOCH_STEP.VARIATIONS,
      "Epoch for ISS-4603 · writing scenario variations · View epoch progress",
    ],
    [
      LIVE_EPOCH_STEP.REPRODUCE,
      "Epoch for ISS-4603 · step 1, reproduce on today's agent · View epoch progress",
    ],
    [
      LIVE_EPOCH_STEP.DIAGNOSE,
      "Epoch for ISS-4603 · step 2, diagnose failures · View epoch progress",
    ],
    [
      LIVE_EPOCH_STEP.SEARCH,
      "Epoch for ISS-4603 · step 3, propose changes · View epoch progress",
    ],
    [
      LIVE_EPOCH_STEP.VERIFY,
      "Epoch for ISS-4603 · step 4, verify changes · View epoch progress",
    ],
  ])("renders plain-English copy for step %s", (step, expectedText) => {
    render(<LiveEpochBar epoch={{ ...BASE_EPOCH, step }} />);

    expect(screen.getByTestId("live-epoch-bar-text")).toHaveTextContent(
      expectedText,
    );
    expect(
      screen.getByRole("link", { name: "View epoch progress" }),
    ).toHaveAttribute("href", BASE_EPOCH.url);
  });

  it("navigates to the Epoch progress route when View epoch progress is clicked", async () => {
    const user = userEvent.setup();
    const initialRunUrl =
      "/dashboard/simulate/environments/33333333-3333-4333-8333-333333333333/runs/run-test-1/exec-1";

    rtlRender(
      <ThemeProvider theme={testTheme}>
        <MemoryRouter initialEntries={[initialRunUrl]}>
          <Routes>
            <Route
              path="/dashboard/simulate/environments/:envId/runs/:testId/:executionId"
              element={<LiveEpochBar epoch={BASE_EPOCH} />}
            />
            <Route
              path="/dashboard/simulate/environments/:envId/improvements/:fixId"
              element={<LocationEcho />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>,
    );

    await user.click(screen.getByRole("link", { name: "View epoch progress" }));

    expect(screen.getByTestId("current-location")).toHaveTextContent(
      BASE_EPOCH.url,
    );
  });

  it("falls back to generic Epoch heading when issue_id is null or blank", () => {
    const { rerender } = render(
      <LiveEpochBar epoch={{ ...BASE_EPOCH, issue_id: null }} />,
    );
    expect(screen.getByTestId("live-epoch-bar-text")).toHaveTextContent(
      "Epoch · step 1, reproduce on today's agent · View epoch progress",
    );

    rerender(<LiveEpochBar epoch={{ ...BASE_EPOCH, issue_id: "   " }} />);
    expect(screen.getByTestId("live-epoch-bar-text")).toHaveTextContent(
      "Epoch · step 1, reproduce on today's agent · View epoch progress",
    );
  });

  it("omits unrecognized step values without leaking raw strings", () => {
    render(<LiveEpochBar epoch={{ ...BASE_EPOCH, step: "future_stage" }} />);

    expect(screen.getByTestId("live-epoch-bar-text")).toHaveTextContent(
      "Epoch for ISS-4603 · View epoch progress",
    );
    expect(screen.queryByText(/future_stage/)).not.toBeInTheDocument();
  });

  it("sanitizes same-origin URLs and omits unsafe or missing links", () => {
    const sameOriginUrl = `${window.location.origin}${BASE_EPOCH.url}?tab=trials`;
    const { rerender } = render(
      <LiveEpochBar epoch={{ ...BASE_EPOCH, url: sameOriginUrl }} />,
    );
    expect(
      screen.getByRole("link", { name: "View epoch progress" }),
    ).toHaveAttribute("href", `${BASE_EPOCH.url}?tab=trials`);

    rerender(
      <LiveEpochBar
        epoch={{
          ...BASE_EPOCH,
          url: "https://evil.example/improvements/fix-1",
        }}
      />,
    );
    expect(
      screen.queryByRole("link", { name: "View epoch progress" }),
    ).not.toBeInTheDocument();
    expect(screen.getByTestId("live-epoch-bar-text")).toHaveTextContent(
      "Epoch for ISS-4603 · step 1, reproduce on today's agent",
    );

    rerender(
      <LiveEpochBar epoch={{ ...BASE_EPOCH, url: "//evil.example/x" }} />,
    );
    expect(
      screen.queryByRole("link", { name: "View epoch progress" }),
    ).not.toBeInTheDocument();
  });

  it("renders cleanly from the canonical LV-03 liveView mock fixture", () => {
    render(
      <LiveEpochBar epoch={LIVE_VIEW_FIXTURES.snapshotStopped.run.epoch} />,
    );

    expect(screen.getByTestId("live-epoch-bar-text")).toHaveTextContent(
      "Epoch for ISS-402 · step 1, reproduce on today's agent · View epoch progress",
    );
    expect(
      screen.getByRole("link", { name: "View epoch progress" }),
    ).toHaveAttribute("href", LIVE_VIEW_FIXTURES.snapshotStopped.run.epoch.url);
  });
});
