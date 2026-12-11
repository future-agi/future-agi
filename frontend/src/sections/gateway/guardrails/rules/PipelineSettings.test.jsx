import React from "react";
import { fireEvent, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

import { renderPage } from "../__tests__/helpers";
import PipelineSettings from "./PipelineSettings";

it("keeps Change in Settings visibly underlined in dark mode and targets /settings/org-config", () => {
  renderPage(<PipelineSettings />, { mode: "dark" });
  const link = screen.getByRole("link", { name: "Change in Settings" });
  expect(link).toHaveAttribute("href", "/dashboard/gateway/settings/org-config");
  expect(link).toHaveStyle({
    color: palette("dark").text.link,
    textDecoration: "underline",
  });
});

it("allows clearing a saved timeout to restore the gateway default", () => {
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
