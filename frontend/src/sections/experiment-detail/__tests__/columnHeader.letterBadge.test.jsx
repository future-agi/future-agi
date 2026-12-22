// The experiment Data grid's column letter (A, B, C…) is an 18px tinted
// square with the letter in the column colour, not a ~28px solid block with
// white text.
import React from "react";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { alpha } from "@mui/material/styles";
import { getUniqueColorPalette } from "src/utils/utils";

vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

import CustomExperimentColumnHeader from "../ExperimentData/CustomExperimentColumnHeader";

const renderHeader = (props) =>
  render(
    <CustomExperimentColumnHeader
      displayName="neuphonic-tts"
      col={{ id: "c1", name: "neuphonic-tts" }}
      hideMenu
      isGrouped
      {...props}
    />,
  );

describe("experiment column letter", () => {
  it("is an 18px tinted square with the letter in the column colour", () => {
    renderHeader({ head: "C", index: 3 });
    const badge = screen.getByTestId("experiment-column-letter");
    const solid = getUniqueColorPalette(2).tagBackground;
    expect(badge).toHaveTextContent("C");
    expect(badge).toHaveStyle({
      height: "18px",
      minWidth: "18px",
      backgroundColor: alpha(solid, 0.14),
      color: solid,
    });
  });

  it("renders nothing when the column has no letter", () => {
    renderHeader({ head: "", index: 1 });
    expect(screen.queryByTestId("experiment-column-letter")).toBeNull();
  });
});
