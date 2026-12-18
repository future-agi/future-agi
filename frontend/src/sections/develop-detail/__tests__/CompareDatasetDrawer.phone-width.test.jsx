import React from "react";
import { describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { MD_UP, rulesOf } from "src/utils/__tests__/styleRules";
import CompareDatasetDrawer from "../CompareDatasetDrawer";

const SM_UP = "@media(min-width:600px)";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const options = [
  { value: "a", label: "Current dataset" },
  { value: "b", label: "Product feedback" },
];

describe("compare datasets drawer width on a phone", () => {
  // 35% of a 390px phone is a 137px sliver: the title wraps to two lines
  // and the current and listed dataset names are clipped.
  it("fills a phone screen and keeps 35% from sm up", () => {
    render(
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <MemoryRouter initialEntries={["/datasets/a"]}>
          <Routes>
            <Route
              path="/datasets/:dataset"
              element={
                <CompareDatasetDrawer
                  compareDatasetDrawerVisible
                  onCompareDatasetDrawerClose={() => {}}
                  datasetOptions={options}
                  setBaseColumnDrawerVisible={vi.fn()}
                  onSelectedDatasetsChange={vi.fn()}
                  isPlusButtonClick
                  setIsChooseWinnerSelected={vi.fn()}
                />
              }
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>,
    );
    const paper = screen.getByRole("dialog", { name: "Compare datasets" });
    const rules = rulesOf(paper);
    expect(rules.base?.width).toBe("100vw");
    expect(rules[SM_UP]?.width).toBe("35%");
    expect(rules[MD_UP]?.width).toBeUndefined();
  });
});
