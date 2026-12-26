/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { installViewport } from "src/sections/omega/shell/__tests__/test-providers";
import { cleanup, render, screen, within } from "@testing-library/react";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";

const mocks = vi.hoisted(() => ({
  clone: vi.fn(),
  notify: vi.fn(),
  invalidate: vi.fn(),
  commands: [],
  role: "owner",
  // Shipped, the workspace copy-and-move capability is on.
  duplicateMove: true,
}));
vi.mock("src/sections/develop/realBackendCaps", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    datasetCaps: () => ({
      ...actual.datasetCaps(),
      duplicateMove: mocks.duplicateMove,
    }),
  };
});
vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal()),
  useQuery: () => ({}),
  useQueryClient: () => ({ invalidateQueries: mocks.invalidate }),
}));
vi.mock("react-router", () => ({
  useParams: () => ({ dataset: "source-id" }),
  useLocation: () => ({}),
  useNavigate: () => vi.fn(),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: mocks.role }),
}));
vi.mock("src/utils/rolePermissionMapping", () => ({
  PERMISSIONS: { CREATE: "create", UPDATE: "update", DELETE: "delete" },
  RolePermission: {
    DATASETS: {
      create: { owner: true, viewer: false },
      update: { owner: true },
      delete: { owner: true },
    },
  },
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({ data: [] }),
  getDatasetQueryOptions: () => ({}),
}));
vi.mock("src/sections/develop/hooks/useDatasetsList", () => ({
  useDatasetsList: () => ({
    data: {
      items: [{ id: "source-id", name: "Source", numberOfDatapoints: 1 }],
    },
  }),
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({}),
}));
vi.mock("src/api/develop/dataset-access", () => ({
  useRequestDatasetAccess: () => ({}),
}));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: (_scope, commands) => {
    mocks.commands = commands;
  },
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: mocks.notify }));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: vi.fn(),
  Events: {},
  PropertyName: {},
}));
vi.mock("../../states", () => ({
  useRunOptimizationStore: () => ({}),
  useDatasetOriginStore: () => ({}),
  useRunExperimentStore: {},
}));
vi.mock("../../DataTab/Versions/PendingChangesGate", () => ({
  usePendingChangesGate: () => vi.fn(),
}));
vi.mock("../../DataTab/Versions/classicWrites", async (importOriginal) => ({
  ...(await importOriginal()),
  cloneDatasetClassic: mocks.clone,
}));
vi.mock("src/sections/common/ux/oneview/MenuItems", () => ({
  ItemsMenu: ({ open, items }) =>
    open ? (
      <div role="menu">
        {items
          .filter((i) => i.id)
          .map((i) => (
            <button key={i.id} disabled={i.disabled} onClick={i.run}>
              {i.label}
            </button>
          ))}
      </div>
    ) : null,
}));
vi.mock("src/sections/develop/DuplicateDataset/DuplicateDataset", () => ({
  default: () => <div role="dialog">Prototype history and transfer</div>,
}));
vi.mock("../../DatasetSelectDropDown", () => ({ default: () => null }));
vi.mock("../../CompareDatasetDrawer", () => ({ default: () => null }));
vi.mock("../../BaseColumnsDrawer", () => ({ default: () => null }));
vi.mock("../../Common/ConfigureDatasetModal", () => ({ default: () => null }));
vi.mock("../../DataTab/Versions/DatasetVersionChip", () => ({
  default: () => <span>Version chip</span>,
}));
vi.mock("../../Experiment/NewExperimentButton", () => ({
  default: () => <button type="button">New experiment</button>,
}));
vi.mock("../ShareDatasetDialog", () => ({ default: () => null }));
vi.mock("../ScenariosLine", () => ({ default: () => null }));
vi.mock("src/sections/common/AddData/SavedSourcesChip", () => ({
  default: () => <span>Saved sources chip</span>,
}));
vi.mock("src/sections/common/AddData/KbChangesBanner", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Audit/AuditDrawer", () => ({
  default: () => null,
}));

import DatasetHeaderBar from "../DatasetHeaderBar";

const originalMatchMedia = window.matchMedia;
beforeEach(() => {
  vi.clearAllMocks();
  mocks.role = "owner";
  setRealBackendForTests(true);
  setLaunchOverrideForTest({
    showUnreleased: false,
    launch: true,
    experimentsBasic: false,
  });
});
afterEach(() => {
  cleanup();
  window.matchMedia = originalMatchMedia;
  setRealBackendForTests(null);
  setLaunchOverrideForTest(null);
});

const renderAt = (width) => {
  installViewport(width);
  render(<DatasetHeaderBar currentTab="data" />);
};

describe("dataset header on a phone", () => {
  it.each([390, 639])(
    "at %i px the name row, the chips row and the actions row are separate",
    (width) => {
      renderAt(width);
      const nameRow = screen.getByRole("navigation", { name: "Breadcrumb" });
      const chips = screen.getByTestId("dataset-header-chips");
      const actions = screen.getByTestId("dataset-header-actions");
      expect(within(nameRow).getByRole("heading", { level: 1 })).toBeTruthy();
      expect(within(nameRow).getByText("Datasets")).toBeTruthy();
      expect(nameRow.contains(chips)).toBe(false);
      expect(within(chips).getByText("Version chip")).toBeTruthy();
      expect(within(chips).getByText("Saved sources chip")).toBeTruthy();
      expect(
        within(actions).getByRole("button", { name: "More dataset actions" }),
      ).toBeTruthy();
      expect(
        within(actions).getByRole("button", { name: "New experiment" }),
      ).toBeTruthy();
      expect(chips.contains(actions)).toBe(false);
      expect(
        nameRow.compareDocumentPosition(chips) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
      expect(
        chips.compareDocumentPosition(actions) &
          Node.DOCUMENT_POSITION_FOLLOWING,
      ).toBeTruthy();
    },
  );

  it("keeps the dataset name tooltip button on the name row", () => {
    renderAt(390);
    const nameRow = screen.getByRole("navigation", { name: "Breadcrumb" });
    expect(
      within(nameRow).getByRole("button", { name: /^Dataset .*Click to copy/ }),
    ).toBeTruthy();
  });

  it("at 1024 px keeps the single header row", () => {
    renderAt(1024);
    expect(screen.queryByTestId("dataset-header-chips")).toBeNull();
    expect(screen.queryByTestId("dataset-header-actions")).toBeNull();
    expect(screen.getByText("Version chip")).toBeTruthy();
    expect(
      screen.getByRole("button", { name: "More dataset actions" }),
    ).toBeTruthy();
  });
});
