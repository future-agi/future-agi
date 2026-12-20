/* eslint-disable react/prop-types */
import React from "react";
import { render, screen } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import ConfirmAlertsDialog from "../components/ConfirmAlertsDialog";
import { useAlertStore } from "../store/useAlertStore";

vi.mock("src/components/custom-dialog", () => ({
  ConfirmDialog: ({ open, title, content, action }) =>
    open ? (
      <div role="dialog">
        <h2>{title}</h2>
        <div>{content}</div>
        <div>{action}</div>
      </div>
    ) : null,
}));

vi.mock("src/components/svg-color", () => ({
  default: () => null,
}));

vi.mock("src/utils/Mixpanel", () => ({
  Events: { ALERT_DELETED: "ALERT_DELETED", ALERT_MUTED: "ALERT_MUTED" },
  PropertyName: {},
  trackEvent: vi.fn(),
}));

describe("ConfirmAlertsDialog", () => {
  beforeEach(() => {
    useAlertStore.setState({
      actionModal: { state: true, type: "delete" },
      selectedRows: [{ id: "a1", name: "Alert 1" }],
      isDeletingAlerts: false,
      isMutingAlerts: false,
      selectedProject: "proj-1",
    });
  });

  it("uses singular Delete Alert label when 1 alert is selected", () => {
    render(<ConfirmAlertsDialog />);
    expect(
      screen.getByRole("button", { name: "Delete Alert" }),
    ).toBeInTheDocument();
  });

  it("uses plural Delete Alerts label when multiple alerts are selected", () => {
    useAlertStore.setState({
      actionModal: { state: true, type: "delete" },
      selectedRows: [
        { id: "a1", name: "Alert 1" },
        { id: "a2", name: "Alert 2" },
      ],
    });
    render(<ConfirmAlertsDialog />);
    expect(
      screen.getByRole("button", { name: "Delete Alerts" }),
    ).toBeInTheDocument();
  });

  it("uses singular Mute Alert label when 1 alert is selected", () => {
    useAlertStore.setState({
      actionModal: { state: true, type: "mute" },
      selectedRows: [{ id: "a1", name: "Alert 1" }],
    });
    render(<ConfirmAlertsDialog />);
    expect(
      screen.getByRole("button", { name: "Mute Alert" }),
    ).toBeInTheDocument();
  });
});
