// The undo toast raised while the Add rows drawer is open never covers the
// drawer's actions: at 1440 px it sits left of the drawer, at 390 px (the
// drawer fills the phone) it sits in a band clear of its options. On a
// dataset page the drawer lists every Add rows option, so the only free band
// is between Close and the first option, where the app header would be.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { Drawer } from "@mui/material";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { palette } from "src/theme/palette";
import SnackbarProvider from "src/components/snackbar/snackbar-provider";
import { notify } from "src/sections/common/ux/toast";
import { ADD_ROWS_OPTIONS } from "src/sections/develop/importOptions";
import AddRowDrawer from "../AddRowDrawer";

const flow = vi.hoisted(() => ({ classic: true, showRow: () => {} }));

vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({ themeDirection: "ltr" }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/hooks/useCapabilities", () => ({
  CAPABILITY: { HUGGING_FACE_IMPORT: "hugging_face_import" },
  useFeatureAllowed: () => ({ allowed: false, isFetching: false }),
}));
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
  () => ({ default: () => ({ openRow: (id) => flow.showRow(id) }) }),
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
  gridWritesClassic: () => flow.classic,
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

const R = (left, top, right, bottom) =>
  new DOMRect(left, top, right - left, bottom - top);
const intersects = (a, b) =>
  a.left < b.right && a.right > b.left && a.top < b.bottom && a.bottom > b.top;

let vw = 1440;
let vh = 900;
const paper = () => document.querySelector(".MuiDrawer-paper:not([data-box])");
const phoneStack = () => document.querySelector(".fa-toasts-phone");
const deskStack = () => document.querySelector(".fa-toasts");
const tiles = () => [...paper().querySelectorAll('[role="button"]')];
const drawerLeft = () => (vw < 600 ? 0 : vw - 500);
const TILE_TOP = 112;
const TILE_STEP = 90;
const TILE_H = 74;

/** The drawer's own actions: Close and every option tile. */
function actionArea() {
  if (!paper()) return [];
  const boxes = [screen.getByRole("button", { name: "Close" }), ...tiles()].map(
    (el) => el.getBoundingClientRect(),
  );
  return boxes.filter((b) => b.top < vh && b.bottom > 0);
}

/** Where the toast stack is drawn, from the vars the provider sets. */
function toastRect() {
  if (vw < 600) {
    const y =
      parseFloat(phoneStack().style.getPropertyValue("--fa-toast-phone-top")) ||
      56;
    return R(16, y, vw - 16, y + 60);
  }
  const body = document.body.style;
  const right = parseFloat(body.getPropertyValue("--fa-toast-right")) || 20;
  const lift = parseFloat(body.getPropertyValue("--fa-toast-lift")) || 0;
  const maxw = parseFloat(body.getPropertyValue("--fa-toast-maxw")) || 420;
  const edge = vw - right;
  return R(edge - Math.min(420, maxw), vh - lift - 140, edge, vh - lift);
}

beforeEach(() => {
  const nativeRect = HTMLElement.prototype.getBoundingClientRect;
  vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(
    function () {
      if (this.dataset.box)
        return R(...this.dataset.box.split(" ").map(Number));
      if (this.id === "main-content") return R(240, 0, vw, vh);
      const p = paper();
      if (p && this === p) return R(drawerLeft(), 0, vw, vh);
      if (p && p.contains(this)) {
        const left = drawerLeft();
        if (this.getAttribute("aria-label") === "Close")
          return R(vw - 52, 10, vw - 12, 50);
        const i = tiles().indexOf(this);
        if (i >= 0) {
          const top = TILE_TOP + i * TILE_STEP;
          return R(left + 16, top, vw - 16, top + TILE_H);
        }
      }
      if (this === phoneStack()) return toastRect();
      return nativeRect.call(this);
    },
  );
  Object.defineProperty(document, "elementsFromPoint", {
    configurable: true,
    value: () => [],
  });
});

afterEach(() => {
  cleanup();
  document.getElementById("main-content")?.remove();
  document.body.style.cssText = "";
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  flow.classic = true;
  flow.showRow = () => {};
});

/** Stands in for the Row view the blank row opens: a drawer with a footer. */
function RowViewStandIn() {
  const [row, setRow] = React.useState(null);
  flow.showRow = setRow;
  const left = vw < 600 ? 0 : vw - 640;
  return (
    <Drawer
      anchor="right"
      open={!!row}
      transitionDuration={0}
      PaperProps={{ "data-box": `${left} 0 ${vw} ${vh}` }}
    >
      <button data-box={`${vw - 180} ${vh - 56} ${vw - 100} ${vh - 16}`}>
        Discard
      </button>
      <button data-box={`${vw - 92} ${vh - 56} ${vw - 16} ${vh - 16}`}>
        Save
      </button>
    </Drawer>
  );
}

function setViewport(width, height) {
  vw = width;
  vh = height;
  vi.stubGlobal("innerWidth", width);
  vi.stubGlobal("innerHeight", height);
  Object.defineProperty(document.documentElement, "clientWidth", {
    configurable: true,
    value: width,
  });
  const main = document.createElement("main");
  main.id = "main-content";
  document.body.append(main);
}

function renderDrawer(drawer, path = "/") {
  render(
    <ThemeProvider theme={createTheme({ palette: palette("light") })}>
      <SnackbarProvider autoHideDuration={null}>
        <MemoryRouter initialEntries={[path]}>
          <Routes>
            <Route path="/dashboard/develop/:dataset" element={drawer} />
            <Route path="*" element={drawer} />
          </Routes>
        </MemoryRouter>
      </SnackbarProvider>
    </ThemeProvider>,
  );
}

function openWithUndoToast(width, height, path) {
  setViewport(width, height);
  renderDrawer(<AddRowDrawer open onClose={vi.fn()} />, path);
  act(() => {
    notify("Added a blank row · unsaved until you save a version", {
      key: "row-add-blank",
      undo: { onUndo: vi.fn() },
    });
  });
}

describe("undo toast with the Add rows drawer open", () => {
  it("sits left of the drawer at 1440 px, clear of its actions", async () => {
    openWithUndoToast(1440, 900);
    await waitFor(() => expect(deskStack()).not.toBeNull());
    await waitFor(() => {
      const toast = toastRect();
      actionArea().forEach((b) => expect(intersects(toast, b)).toBe(false));
    });
  });

  it("sits in a band clear of the drawer's actions at 390 px", async () => {
    openWithUndoToast(390, 844);
    await waitFor(() => expect(phoneStack()).not.toBeNull());
    await waitFor(() => {
      const toast = toastRect();
      actionArea().forEach((b) => expect(intersects(toast, b)).toBe(false));
    });
  });
});

describe("undo toast with the dataset page's Add rows drawer open", () => {
  const DATASET = "/dashboard/develop/ds-1";

  it("lists every Add rows option, as on the dataset page", () => {
    openWithUndoToast(1440, 900, DATASET);
    expect(tiles()).toHaveLength(ADD_ROWS_OPTIONS.length);
  });

  it("sits left of the drawer at 1440 px, clear of its actions", async () => {
    openWithUndoToast(1440, 900, DATASET);
    await waitFor(() => expect(deskStack()).not.toBeNull());
    await waitFor(() => {
      const toast = toastRect();
      actionArea().forEach((b) => expect(intersects(toast, b)).toBe(false));
    });
  });

  it("uses the band above the options at 390 px, clear of Close and every option", async () => {
    openWithUndoToast(390, 844, DATASET);
    await waitFor(() => expect(phoneStack()).not.toBeNull());
    await waitFor(() => {
      const toast = toastRect();
      expect(actionArea()).toHaveLength(ADD_ROWS_OPTIONS.length + 1);
      actionArea().forEach((b) => expect(intersects(toast, b)).toBe(false));
    });
  });
});

describe("undo toast after Add a blank row opens the Row view", () => {
  function DatasetPage() {
    const [open, setOpen] = React.useState(true);
    return (
      <>
        <AddRowDrawer open={open} onClose={() => setOpen(false)} />
        <RowViewStandIn />
      </>
    );
  }

  it.each([
    [1440, 900],
    [390, 844],
  ])(
    "stays clear of the Row view's buttons at %i px",
    async (width, height) => {
      flow.classic = false;
      setViewport(width, height);
      renderDrawer(<DatasetPage />, "/dashboard/develop/ds-1");
      fireEvent.click(screen.getByText("Add a blank row"));
      await waitFor(() =>
        expect(width < 600 ? phoneStack() : deskStack()).not.toBeNull(),
      );
      await waitFor(() => {
        expect(paper()).toBeNull();
        const toast = toastRect();
        for (const name of ["Discard", "Save"]) {
          const b = screen
            .getByRole("button", { name })
            .getBoundingClientRect();
          expect(intersects(toast, b), name).toBe(false);
        }
      });
    },
  );
});
