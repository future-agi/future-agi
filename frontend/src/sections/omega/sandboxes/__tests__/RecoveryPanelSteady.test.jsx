import React from "react";
import PropTypes from "prop-types";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { SettingsContext } from "src/components/settings/context/settings-context";
import ThemeProvider from "src/theme";

import RecoveryPanel from "../components/RecoveryPanel";

// The redesigned off screen's own controls (RecoveryPanel), under the app's
// real theme: a stale clipboard write never speaks for a replaced request,
// Check again keeps its label slot through "Checking…", and the outlined
// setup guide keeps its resting fill under the pointer.

const SETTINGS = {
  themeMode: "light",
  themeDirection: "ltr",
  themeContrast: "default",
  themeLayout: "vertical",
  themeStretch: false,
  onUpdate: () => {},
};

const COPY = {
  id: "copy-request",
  label: "Copy request for your workspace admin",
};
const GUIDE = {
  id: "open-setup-guide",
  label: "Open setup guide",
  target: "setup-guide",
};
const CHECK = { id: "check-again", label: "Check again" };

function model({
  sentence,
  checkedAt = "27 Nov 2026, 14:32:15 UTC",
  primary = COPY,
  secondary = [CHECK],
  checkLabel,
}) {
  return {
    cause: "REASON",
    title: "Sandboxes are unavailable on this deployment",
    body: [sentence],
    primary,
    secondary: checkLabel
      ? secondary.map((action) =>
          action.id === "check-again"
            ? { ...action, label: checkLabel }
            : action,
        )
      : secondary,
    request: {
      text: ["Workspace: Acme Labs", sentence, `Checked at: ${checkedAt}`].join(
        "\n",
      ),
      recipient: "your workspace admin",
      label: "request",
      toast: "Request copied. Paste it to your workspace admin.",
      diagnosticRows: [],
      visibleStatus: null,
    },
    check: { lines: [], outcome: null, component: "list" },
  };
}

function Panel({ value, checking = false }) {
  return (
    <SettingsContext.Provider value={SETTINGS}>
      <ThemeProvider>
        <RecoveryPanel
          model={value}
          help={{}}
          checking={checking}
          onCheckAgain={() => {}}
          onAction={() => {}}
        />
      </ThemeProvider>
    </SettingsContext.Provider>
  );
}

Panel.propTypes = {
  value: PropTypes.object.isRequired,
  checking: PropTypes.bool,
};

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const UPGRADE = "Sandboxes are paused during an upgrade.";
const MAINTENANCE = "Sandboxes are paused for maintenance.";

let writes;
beforeEach(() => {
  writes = [];
  Object.defineProperty(navigator, "clipboard", {
    value: {
      writeText: vi.fn(() => {
        const write = deferred();
        writes.push(write);
        return write.promise;
      }),
    },
    configurable: true,
  });
});

const status = () => screen.getByTestId("recovery-copy-status");
const copyButton = () => screen.getByTestId("recovery-action-copy-request");

describe("RecoveryPanel copy feedback belongs to the request it copied", () => {
  it("RP-COPY-STALE-OK: a write that lands after the request changed shows no Copied for the new request", async () => {
    const view = render(<Panel value={model({ sentence: UPGRADE })} />);
    fireEvent.click(copyButton());
    view.rerender(<Panel value={model({ sentence: MAINTENANCE })} />);
    await act(async () => writes[0].resolve());
    expect(status()).toHaveTextContent("");
    expect(copyButton()).toHaveClass("MuiButton-contained");
    // The same request still confirms its own copy.
    fireEvent.click(copyButton());
    await act(async () => writes[1].resolve());
    expect(status()).toHaveTextContent(
      "Request copied. Paste it to your workspace admin.",
    );
  });

  it("RP-COPY-STALE-FAIL: a rejection that lands after the request changed shows no fallback field for the new request", async () => {
    const view = render(<Panel value={model({ sentence: UPGRADE })} />);
    fireEvent.click(copyButton());
    view.rerender(<Panel value={model({ sentence: MAINTENANCE })} />);
    await act(async () => writes[0].reject(new Error("denied")));
    expect(screen.queryByTestId("recovery-request-text")).toBeNull();
    expect(status()).toHaveTextContent("");
  });

  it("RP-COPY-LATEST: an older rejection never takes focus from a newer successful copy", async () => {
    render(<Panel value={model({ sentence: UPGRADE })} />);
    fireEvent.click(copyButton());
    fireEvent.click(copyButton());
    await act(async () => writes[1].resolve());
    await act(async () => writes[0].reject(new Error("denied")));
    expect(screen.queryByTestId("recovery-request-text")).toBeNull();
    expect(status()).toHaveTextContent(
      "Request copied. Paste it to your workspace admin.",
    );
  });

  it("RP-COPY-NEXT-TO-ICON: Copied starts where the label starts, beside its icon, not centred in the reserved width", async () => {
    render(<Panel value={model({ sentence: UPGRADE })} />);
    const cells = Array.from(
      copyButton().querySelectorAll("span > span"),
    ).filter((node) => node.style.gridArea || getComputedStyle(node).gridArea);
    expect(cells.length).toBeGreaterThanOrEqual(2);
    for (const cell of cells)
      expect(getComputedStyle(cell).textAlign).toBe("start");
  });

  it("RP-COPY-TIME-ONLY: a refresh that only moves the request's time keeps the confirmation", async () => {
    const view = render(<Panel value={model({ sentence: UPGRADE })} />);
    fireEvent.click(copyButton());
    await act(async () => writes[0].resolve());
    view.rerender(
      <Panel
        value={model({
          sentence: UPGRADE,
          checkedAt: "27 Nov 2026, 14:33:15 UTC",
        })}
      />,
    );
    expect(status()).toHaveTextContent(
      "Request copied. Paste it to your workspace admin.",
    );
  });
});

describe("RecoveryPanel controls keep still", () => {
  it("RP-CHECK-LABEL-SLOT: Check again reserves both labels in one cell, so Checking… moves nothing", () => {
    const view = render(<Panel value={model({ sentence: UPGRADE })} />);
    const button = screen.getByTestId("recovery-action-check-again");
    const cells = () =>
      Array.from(button.querySelectorAll("[data-label-cell]")).map((cell) => [
        cell.textContent,
        cell.style.visibility || getComputedStyle(cell).visibility,
      ]);
    expect(cells()).toEqual([
      ["Check again", "visible"],
      ["Checking…", "hidden"],
    ]);
    expect(button).toHaveAccessibleName("Check again");
    // Start-aligned in the shared cell: the shorter label doesn't shift
    // sideways when it replaces the longer one (2A L020-L022).
    for (const cell of button.querySelectorAll("[data-label-cell]"))
      expect(getComputedStyle(cell).textAlign).toBe("start");
    view.rerender(
      <Panel
        value={model({ sentence: UPGRADE, checkLabel: "Checking…" })}
        checking
      />,
    );
    expect(cells()).toEqual([
      ["Check again", "hidden"],
      ["Checking…", "visible"],
    ]);
    expect(button).toHaveAccessibleName("Checking…");
  });

  it("RP-GUIDE-REST: the outlined setup guide keeps its resting fill when hovered or pressed", () => {
    render(
      <Panel value={model({ sentence: UPGRADE, secondary: [GUIDE, CHECK] })} />,
    );
    const guide = screen.getByTestId("recovery-action-open-setup-guide");
    expect(guide).toHaveClass("MuiButton-outlined");
    const idle = getComputedStyle(guide).backgroundColor;
    const own = Array.from(guide.classList).find((name) => /^css-/.test(name));
    const rules = [];
    for (const sheet of Array.from(document.styleSheets)) {
      for (const rule of Array.from(sheet.cssRules)) {
        if (
          !rule.media &&
          rule.selectorText?.includes(`.${own}`) &&
          /:(hover|active)/.test(rule.selectorText) &&
          rule.style.getPropertyValue("background-color")
        )
          rules.push(rule.style.getPropertyValue("background-color"));
      }
    }
    expect(rules.length).toBeGreaterThan(0);
    const probe = document.createElement("div");
    probe.style.color = rules.at(-1);
    expect(probe.style.color).toBe(idle);
  });
});
