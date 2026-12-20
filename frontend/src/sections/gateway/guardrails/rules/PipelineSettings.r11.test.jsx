import React from "react";
import { screen } from "@testing-library/react";
import { expect, it } from "vitest";
import { palette } from "src/theme/palette";

import { renderPage } from "../__tests__/helpers";
import PipelineSettings from "./PipelineSettings";

it("keeps Change in Settings visibly underlined in dark mode", () => {
  renderPage(<PipelineSettings />, { mode: "dark" });
  const link = screen.getByRole("link", { name: "Change in Settings" });
  expect(link).toHaveStyle({
    color: palette("dark").text.link,
    textDecoration: "underline",
  });
});
