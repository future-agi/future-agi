import React from "react";
import { fireEvent, screen } from "@testing-library/react";
import { Route, Routes } from "react-router-dom";
import { expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

import { renderPage } from "../__tests__/helpers";
import PipelineSettings, { NodePipelineNote } from "./PipelineSettings";

it("keeps Change in Settings visibly underlined in dark mode and targets /settings/org-config", () => {
  renderPage(<PipelineSettings />, { mode: "dark" });
  const link = screen.getByRole("link", { name: "Change in Settings" });
  expect(link).toHaveAttribute("href", "/dashboard/gateway/settings/org-config");
  expect(link).toHaveStyle({
    color: palette("dark").text.link,
    textDecoration: "underline",
  });
});

it("navigates to /dashboard/gateway/settings/org-config when Change in Settings is clicked (OME-1852)", () => {
  renderPage(
    <Routes>
      <Route
        path="/dashboard/gateway/guardrails"
        element={
          <PipelineSettings
            guardrails={{ pipeline_mode: "sequential", fail_open: false }}
          />
        }
      />
      <Route
        path="/dashboard/gateway/settings/org-config"
        element={<div data-testid="org-config-route">Org Config Settings</div>}
      />
    </Routes>,
    { route: "/dashboard/gateway/guardrails" },
  );

  fireEvent.click(screen.getByRole("link", { name: "Change in Settings" }));
  expect(screen.getByTestId("org-config-route")).toBeInTheDocument();
});

it("navigates from NodePipelineNote Change in Settings link to /dashboard/gateway/settings/org-config (OME-1852)", () => {
  renderPage(
    <Routes>
      <Route
        path="/dashboard/gateway/guardrails"
        element={<NodePipelineNote guardrails={{}} />}
      />
      <Route
        path="/dashboard/gateway/settings/org-config"
        element={<div data-testid="org-config-route">Org Config Settings</div>}
      />
    </Routes>,
    { route: "/dashboard/gateway/guardrails" },
  );

  fireEvent.click(screen.getByRole("link", { name: "Change in Settings" }));
  expect(screen.getByTestId("org-config-route")).toBeInTheDocument();
});

it("allows clearing a saved timeout_ms to restore the gateway default (OME-1852)", () => {
  const onSaveTimeout = vi.fn();
  renderPage(
    <PipelineSettings
      guardrails={{ timeout_ms: 3000 }}
      onSaveTimeout={onSaveTimeout}
    />,
  );
  const input = screen.getByLabelText("Check timeout (ms)");
  expect(input).toHaveValue(3000);
  fireEvent.change(input, { target: { value: "" } });
  const saveButton = screen.getByRole("button", { name: "Save timeout" });
  expect(saveButton).not.toBeDisabled();
  fireEvent.click(saveButton);
  expect(onSaveTimeout).toHaveBeenCalledWith(null);
});

it("allows clearing a camelCase timeoutMs alias to restore the gateway default (OME-1852)", () => {
  const onSaveTimeout = vi.fn();
  const onTimeoutChange = vi.fn();
  renderPage(
    <PipelineSettings
      guardrails={{ timeoutMs: 4200 }}
      onSaveTimeout={onSaveTimeout}
      onTimeoutChange={onTimeoutChange}
    />,
  );
  const input = screen.getByLabelText("Check timeout (ms)");
  expect(input).toHaveValue(4200);
  fireEvent.change(input, { target: { value: "" } });
  expect(onTimeoutChange).toHaveBeenCalledWith(null);
  const saveButton = screen.getByRole("button", { name: "Save timeout" });
  expect(saveButton).not.toBeDisabled();
  fireEvent.click(saveButton);
  expect(onSaveTimeout).toHaveBeenCalledWith(null);
});
