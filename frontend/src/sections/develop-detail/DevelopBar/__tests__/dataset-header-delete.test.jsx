/* eslint-disable react/prop-types */
// The dataset page's Delete: DeleteDatasetView deletes a dataset together
// with its experiments, so the confirm names how many go along and deletes.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { normalizeDatasetRow } from "src/sections/develop/hooks/useDatasetsList";
import { endpoints } from "src/utils/axios";

const mocks = vi.hoisted(() => ({
  get: vi.fn(),
  remove: vi.fn(),
  notify: vi.fn(),
  navigate: vi.fn(),
  items: [],
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: mocks.get, delete: mocks.remove },
}));
vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal()),
  useQuery: () => ({}),
  useQueryClient: () => ({ invalidateQueries: () => {} }),
}));
vi.mock("react-router", () => ({
  useParams: () => ({ dataset: "33333333-3333-4333-8333-333333333333" }),
  useLocation: () => ({}),
  useNavigate: () => mocks.navigate,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () => ({
    data: [
      { datasetId: "33333333-3333-4333-8333-333333333333", name: "Golden" },
    ],
  }),
  getDatasetQueryOptions: () => ({}),
}));
vi.mock(
  "src/sections/develop/hooks/useDatasetsList",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useDatasetsList: () => ({ data: { items: mocks.items } }),
  }),
);
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({}),
}));
vi.mock("src/api/develop/dataset-access", () => ({
  useRequestDatasetAccess: () => ({}),
}));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: () => {},
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: mocks.notify }));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: () => {},
  Events: {},
  PropertyName: {},
}));
vi.mock("../../states", () => ({
  useRunOptimizationStore: () => ({}),
  useDatasetOriginStore: () => ({}),
  useRunExperimentStore: {},
}));
vi.mock("../../DataTab/Versions/PendingChangesGate", () => ({
  usePendingChangesGate: () => () => {},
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
  default: () => null,
}));
vi.mock("../../DatasetSelectDropDown", () => ({ default: () => null }));
vi.mock("../../CompareDatasetDrawer", () => ({ default: () => null }));
vi.mock("../../BaseColumnsDrawer", () => ({ default: () => null }));
vi.mock("../../Common/ConfigureDatasetModal", () => ({ default: () => null }));
vi.mock("../../DataTab/Versions/DatasetVersionChip", () => ({
  default: () => null,
}));
vi.mock("../../Experiment/NewExperimentButton", () => ({
  default: () => null,
}));
vi.mock("../ShareDatasetDialog", () => ({ default: () => null }));
vi.mock("../ScenariosLine", () => ({ default: () => null }));
vi.mock("src/sections/common/AddData/SavedSourcesChip", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/AddData/KbChangesBanner", () => ({
  default: () => null,
}));
vi.mock("src/sections/common/Audit/AuditDrawer", () => ({
  default: () => null,
}));

import DatasetHeaderBar from "../DatasetHeaderBar";

const ID = "33333333-3333-4333-8333-333333333333";
// A row as GetDatasetsView sends it (model_hub/views/develop_dataset.py).
const rowOf = (experiments) =>
  normalizeDatasetRow({
    id: ID,
    name: "Golden",
    number_of_datapoints: 42,
    number_of_experiments: experiments,
    number_of_optimisations: 0,
    derived_datasets: 0,
    created_at: "2026-12-20 09:30",
    dataset_type: "GenerativeLLM",
    source: "build",
    updated_at: "2026-12-20T09:30:00Z",
  });

beforeEach(() => {
  vi.clearAllMocks();
  mocks.get.mockRejectedValue(new Error("Not read in this test"));
  mocks.remove.mockResolvedValue({
    data: { status: true, result: "1 datasets deleted successfully" },
  });
  setRealBackendForTests(true);
  setLaunchOverrideForTest({ launch: true });
});
afterEach(() => {
  cleanup();
  setRealBackendForTests(null);
  setLaunchOverrideForTest(null);
});

const openDelete = () => {
  render(<DatasetHeaderBar currentTab="data" />);
  fireEvent.click(screen.getByRole("button", { name: "More dataset actions" }));
  fireEvent.click(screen.getByRole("button", { name: "Delete" }));
  return screen.getByRole("dialog");
};

describe("Delete on the dataset page", () => {
  it("names the experiments that go with the dataset, then deletes it", async () => {
    mocks.items = [rowOf(3)];
    const dialog = openDelete();
    expect(dialog).toHaveTextContent('Delete "Golden"?');
    expect(dialog).toHaveTextContent(
      "3 experiments on this dataset will be deleted too.",
    );
    const confirm = within(dialog).getByRole("button", { name: "Delete" });
    await waitFor(() => expect(confirm).toBeEnabled());
    fireEvent.click(confirm);
    await waitFor(() =>
      expect(mocks.remove).toHaveBeenCalledExactlyOnceWith(
        endpoints.develop.deleteDataset(),
        { data: { dataset_ids: [ID] } },
      ),
    );
    await waitFor(() =>
      expect(mocks.navigate).toHaveBeenCalledWith("/dashboard/develop"),
    );
    expect(mocks.notify).toHaveBeenCalledWith(
      'Deleted "Golden"',
      expect.objectContaining({ variant: "success" }),
    );
  });

  it("disables Delete while dependency checks are still loading", async () => {
    let resolveRuns;
    mocks.get.mockImplementation(
      () =>
        new Promise((resolve) => {
          resolveRuns = resolve;
        }),
    );
    mocks.items = [rowOf(1)];
    const dialog = openDelete();
    const confirm = within(dialog).getByRole("button", { name: "Delete" });
    expect(confirm).toBeDisabled();
    fireEvent.click(confirm);
    expect(mocks.remove).not.toHaveBeenCalled();

    resolveRuns({ data: { status: true, result: { count: 0 } } });
    await waitFor(() => expect(confirm).toBeEnabled());
  });

  it("says that experiments go along when the list read has no count", async () => {
    mocks.items = [];
    const dialog = openDelete();
    expect(dialog).toHaveTextContent(
      "Any experiments on this dataset will be deleted too.",
    );
    await waitFor(() =>
      expect(
        within(dialog).getByRole("button", { name: "Delete" }),
      ).toBeEnabled(),
    );
  });

  it("says nothing about experiments on a dataset without any", () => {
    mocks.items = [rowOf(0)];
    expect(openDelete()).not.toHaveTextContent("experiment");
  });
});
