import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";

import ConfirmAlertsDialog from "../ConfirmAlertsDialog";
import { useAlertStore } from "../../store/useAlertStore";

vi.mock("src/utils/Mixpanel", () => ({
  Events: { alertMuteClicked: "alertMuteClicked" },
  PropertyName: { list: "list", toggle: "toggle", source: "source" },
  trackEvent: vi.fn(),
}));

const LONG_ALERT_NAME =
  "production_checkout_latency_p99_threshold_exceeded_without_spaces_2026_critical_alert";

describe("ConfirmAlertsDialog word-wrapping on phone widths", () => {
  beforeEach(() => {
    useAlertStore.setState({
      actionModal: { state: true, type: "delete" },
      selectedRows: [{ id: "alert-1", name: LONG_ALERT_NAME }],
      selectedAll: false,
      excludingIds: [],
      totalRows: 1,
      isDeletingAlerts: false,
      isMutingAlerts: false,
      handleCloseActionModal: vi.fn(),
      handleRemoveRow: vi.fn(),
      deleteAlerts: vi.fn(),
      muteAlerts: vi.fn(),
    });
  });

  afterEach(() => {
    cleanup();
    vi.clearAllMocks();
  });

  it("applies overflowWrap and wordBreak to long alert names", () => {
    render(<ConfirmAlertsDialog />);
    const nameEl = screen.getByText(LONG_ALERT_NAME);
    expect(nameEl).toBeVisible();
    const style = getComputedStyle(nameEl);
    expect(style.overflowWrap).toBe("anywhere");
    expect(style.wordBreak).toBe("break-word");
    expect(style.minWidth).toBe("0");
  });
});
