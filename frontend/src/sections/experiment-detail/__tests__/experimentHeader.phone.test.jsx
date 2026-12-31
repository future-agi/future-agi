// Walk row 38a: the actions could squeeze Back, the switcher and the
// status into a clipped box. Phones and tablets use separate rows for the
// two groups. This unit test checks the styles selected at each width;
// clipping and the All evaluations flow need real browser layout.
/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const run = vi.hoisted(() => ({ extra: {} }));

vi.mock("src/api/develop/runs", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentDetail: () => ({
    data: {
      id: "e1",
      ordinal: 1,
      name: "g5-experiment-mwyqojdc",
      dataset_id: "ds",
      runs: [
        {
          run_id: "r1",
          label: "#1",
          name: "Prompt",
          status: "Completed",
          comparison_group: "g",
          progress: { total: 4, done: 4, errors: 0 },
          ...run.extra,
        },
      ],
    },
  }),
  useDatasetRuns: () => ({ data: { results: [], pinned_run_id: null } }),
}));
vi.mock("src/api/develop/develop-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useDevelopDatasetList: () => ({
    data: [{ datasetId: "ds", name: "support-qa-g5" }],
  }),
}));
vi.mock("src/api/develop/r2", async (importOriginal) => ({
  ...(await importOriginal()),
  useMatrix: () => ({ data: { rows: [] } }),
  useRunConfigs: () => ({ data: { results: [] } }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({ can: { run: true } }),
}));
vi.mock("src/sections/common/Datasets/datasetKind", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetKind: () => ({ kind: "rows" }),
}));
vi.mock("../iterate/IterateButton", () => ({
  default: () => null,
  iterateDoorHref: () => "/x?iterate=1",
}));
vi.mock("src/sections/common/Runs/RunPickerPopover", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Runs/RunStatusChip", async (importOriginal) => ({
  ...(await importOriginal()),
  StatusChip: ({ status, label }) => (
    <div data-testid="experiment-status">{label ?? status}</div>
  ),
}));
vi.mock("../DevelopExperimentSelect", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => (
    <button type="button" aria-label="Switch experiment">
      g5-experiment-mwyqojdc
    </button>
  ),
}));
// A real MUI modal drawer (as the page's evaluations drawer is): it locks
// the body's scroll while open and must hand it back when it closes.
vi.mock("src/sections/common/Audit/AuditDrawer", async () => {
  const { Drawer } = await import("@mui/material");
  return {
    default: ({ open, onClose }) => (
      <Drawer anchor="right" open={open} onClose={onClose}>
        <button type="button" onClick={onClose}>
          Close audit log
        </button>
      </Drawer>
    ),
  };
});

import ExperimentRow from "../ExperimentRow";

// Evaluate the header's max-width media queries at an explicit viewport.
const setWidth = (width) => {
  window.matchMedia = vi.fn().mockImplementation((query) => ({
    matches: [...query.matchAll(/\(max-width:\s*([\d.]+)px\)/g)].some(
      ([, maxWidth]) => width <= Number(maxWidth),
    ),
    media: query,
    onchange: null,
    addListener: vi.fn(),
    removeListener: vi.fn(),
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
    dispatchEvent: vi.fn(),
  }));
};

function renderHeader() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const { container } = render(
    <QueryClientProvider client={qc}>
      <MemoryRouter
        initialEntries={["/dashboard/develop/experiment/e1/data?datasetId=ds"]}
      >
        <Routes>
          <Route
            path="/dashboard/develop/experiment/:experimentId/data"
            element={<ExperimentRow />}
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
  // The header: the left group (Back, switcher, status) and the actions.
  const header = container.firstChild;
  const [left, actions] = header.children;
  return { header, left, actions };
}

const css = (el) => getComputedStyle(el);

const expectEveryControl = ({ left, actions }) => {
  const back = screen.getByRole("button", { name: "Back" });
  const switcher = screen.getByRole("button", { name: "Switch experiment" });
  const status = screen.getByTestId("experiment-status");
  [back, switcher, status].forEach((el) => {
    expect(left.contains(el)).toBe(true);
    expect(el).toBeVisible();
  });
  [
    screen.getByTestId("exp-compare-menu"),
    screen.getByRole("button", { name: "Audit log" }),
    screen.getByTestId("exp-rerun"),
  ].forEach((el) => {
    expect(actions.contains(el)).toBe(true);
    expect(el).toBeVisible();
  });
};

const expectWrappedLayout = ({ header, left, actions }) => {
  // The header wraps: the actions go below the left group, never over it.
  expect(css(header).flexWrap).toBe("wrap");
  // The left group takes a whole row and wraps inside; nothing is clipped.
  expect(css(left).flexBasis).toBe("100%");
  expect(css(left).flexWrap).toBe("wrap");
  expect(css(left).overflow).not.toBe("hidden");
  // The actions wrap within the screen instead of keeping their full width.
  expect(css(actions).flexWrap).toBe("wrap");
  expect(css(actions).flexShrink).not.toBe("0");
  expect(css(actions).minWidth).toBe("0");
};

beforeEach(() => {
  run.extra = {};
  document.body.removeAttribute("style");
});
afterEach(cleanup);

describe("experiment page header on phones and tablets", () => {
  it.each([390, 600, 768, 1023])("wraps both groups at %i px", (width) => {
    setWidth(width);
    const parts = renderHeader();
    expectWrappedLayout(parts);
    expectEveryControl(parts);
  });

  it("keeps the wrapped header and restores body scroll after closing the Audit drawer", async () => {
    setWidth(390);
    const parts = renderHeader();
    fireEvent.click(screen.getByRole("button", { name: "Audit log" }));
    const close = await screen.findByRole("button", {
      name: "Close audit log",
    });
    expect(document.body.style.overflow).toBe("hidden");
    fireEvent.click(close);
    await waitFor(() =>
      expect(
        screen.queryByRole("button", { name: "Close audit log" }),
      ).toBeNull(),
    );
    expect(document.body.style.overflow).toBe("");
    expectWrappedLayout(parts);
    expectEveryControl(parts);
  });
});

describe("experiment page header on desktop", () => {
  it("stays on one line at 1440 px, with the actions at full width", () => {
    setWidth(1440);
    const parts = renderHeader();
    const { header, left, actions } = parts;
    expect(css(header).flexWrap).toBe("nowrap");
    expect(css(left).overflow).toBe("hidden");
    expect(css(left).flexWrap).not.toBe("wrap");
    expect(css(actions).flexShrink).toBe("0");
    expect(css(actions).flexWrap).not.toBe("wrap");
    expectEveryControl(parts);
  });
});

describe("the dataset version in More actions", () => {
  it.each([
    ["no number", { id: "v" }],
    ["a null number", { id: "v", number: null }],
  ])("is not offered for a version with %s", (_, version) => {
    setWidth(1200);
    run.extra = {
      dataset_version: version,
      splits: [{ id: "s", name: "hard" }],
    };
    renderHeader();
    // Nothing to open, so no empty menu either.
    expect(screen.queryByRole("button", { name: "More actions" })).toBeNull();
    expect(document.body.textContent).not.toMatch(/vundefined|vnull/);
  });

  it("names the version that has a number", () => {
    setWidth(1200);
    run.extra = { dataset_version: { id: "v", number: 3 } };
    renderHeader();
    fireEvent.click(screen.getByRole("button", { name: "More actions" }));
    expect(screen.getByText("Open dataset v3")).toBeInTheDocument();
  });
});
