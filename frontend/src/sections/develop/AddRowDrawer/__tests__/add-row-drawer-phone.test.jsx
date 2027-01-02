import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter } from "react-router-dom";
import { palette } from "src/theme/palette";
import AddRowDrawer from "../AddRowDrawer";

vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { HUGGING_FACE_IMPORT: "hugging_face_import" },
  useFeatureAllowed: () => ({ allowed: false, isFetching: false }),
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));
vi.mock("src/sections/common/AddData/addDataStore", () => ({
  openAddData: vi.fn(),
}));
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("src/sections/develop-detail/DataTab/Versions/changeSetStore", () => ({
  useChangeSet: () => ({ addOp: vi.fn(), revert: vi.fn() }),
}));
vi.mock(
  "src/sections/develop-detail/DataTab/DatapointDrawerV2/useRowViewUrl",
  () => ({ default: () => ({ openRow: vi.fn() }) }),
);
vi.mock("src/sections/common/AddData/GenerateRowsDialog", () => ({
  useGenerateRows: { getState: () => ({ open: vi.fn() }) },
}));
vi.mock("src/launch/launchSwitch", () => ({
  addRowsTiles: (options) => options,
  isLaunchBuild: () => false,
  isSurfaceShown: () => true,
}));
vi.mock("src/sections/develop/realBackendCaps", () => ({
  gridWritesClassic: () => true,
}));
vi.mock("src/hooks/use-drawer-stack", () => ({
  coveredDrawerSx: () => ({}),
  useDrawerCovered: () => false,
}));
vi.mock("../UploadFileModal", () => ({ default: () => null }));
vi.mock("../SetEmptyRow", () => ({ default: () => null }));
vi.mock("../AddSDKModal", () => ({ default: () => null }));
vi.mock("../PasteRowsDialog", () => ({ default: () => null }));
vi.mock("../CreateSyntheticData", () => ({ default: () => null }));
vi.mock("../ExistingDatasetModal", () => ({ default: () => null }));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
});

describe("AddRowDrawer phone layout", () => {
  it("keeps the sheet content within a phone viewport", () => {
    render(
      <ThemeProvider theme={createTheme({ palette: palette("light") })}>
        <MemoryRouter>
          <AddRowDrawer open onClose={vi.fn()} />
        </MemoryRouter>
      </ThemeProvider>,
    );

    const title = screen.getByText("Add rows");
    const content = title.parentElement.parentElement.parentElement;
    const className = content.className
      .split(" ")
      .find((name) => name.startsWith("css-"));
    const styles = [...document.querySelectorAll("style")].map(
      (style) => style.textContent,
    );
    expect(
      styles.some((text) => text.includes(`.${className}{max-width:100vw;}`)),
    ).toBe(true);
    expect(
      styles.some((text) =>
        text.includes(`@media (min-width:0px){.${className}{width:100vw;}}`),
      ),
    ).toBe(true);
    expect(
      styles.some((text) =>
        text.includes(`@media (min-width:600px){.${className}{width:500px;}}`),
      ),
    ).toBe(true);
  });
});
