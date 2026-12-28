// The experiment Data grid's column letter (A, B, C…) is an 18px tinted
// square with the letter in the column colour, not a ~28px solid block with
// white text.
import React from "react";
import { render, screen } from "src/utils/test-utils";
import { describe, expect, it, vi } from "vitest";
import { alpha, darken } from "@mui/material/styles";
import { getUniqueColorPalette } from "src/utils/utils";
import { LIGHT_LETTER_DARKEN } from "src/sections/experiment-detail-classic/ExperimentData/letterBadgeSx";

vi.mock("src/components/svg-color", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

import CustomExperimentColumnHeader from "../ExperimentData/CustomExperimentColumnHeader";
// The live Data tab falls back to the classic grid, which has its own copy.
import ClassicColumnHeader from "src/sections/experiment-detail-classic/ExperimentData/CustomExperimentColumnHeader";

const HEADERS = [
  ["experiment-detail", CustomExperimentColumnHeader],
  ["experiment-detail-classic", ClassicColumnHeader],
];

const renderHeader = (Header, props) =>
  render(
    <Header
      displayName="neuphonic-tts"
      col={{ id: "c1", name: "neuphonic-tts" }}
      hideMenu
      isGrouped
      {...props}
    />,
  );

describe.each(HEADERS)("experiment column letter (%s)", (_, Header) => {
  it("is an 18px tinted square with the letter in a darker column colour", () => {
    renderHeader(Header, { head: "C", index: 3 });
    const badge = screen.getByTestId("experiment-column-letter");
    const solid = getUniqueColorPalette(2).tagBackground;
    expect(badge).toHaveTextContent("C");
    expect(badge).toHaveStyle({
      height: "18px",
      minWidth: "18px",
      backgroundColor: alpha(solid, 0.14),
      // Light mode: the colour darkened so the 10-11px letter reads at 4.5:1.
      color: darken(solid, LIGHT_LETTER_DARKEN),
    });
  });

  it("renders nothing when the column has no letter", () => {
    renderHeader(Header, { head: "", index: 1 });
    expect(screen.queryByTestId("experiment-column-letter")).toBeNull();
  });
});
