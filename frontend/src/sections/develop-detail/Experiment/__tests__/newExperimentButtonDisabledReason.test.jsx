// NewExperimentButton shows the dataset row requirement when disabled with a
// disabledReason, instead of the generic enabled hover text.
import React from "react";
import { cleanup, render, screen } from "src/utils/test-utils";
import { afterEach, describe, expect, it, vi } from "vitest";
import NewExperimentButton from "../NewExperimentButton";

vi.mock("src/launch/launchSwitch", async (importOriginal) => ({
  ...(await importOriginal()),
  isLaunchBuild: () => true,
  isSurfaceShown: () => true,
}));
vi.mock("src/sections/common/RunSources/useRunSourceAvailability", () => ({
  useRunSourceAvailability: () => undefined,
}));
vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ dataset: "ds" }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/svg-color", () => ({ default: () => null }));
/* eslint-disable react/prop-types */
vi.mock("src/components/tooltip", () => ({
  default: ({ children, title, show }) => (
    <div>
      {show ? <div data-testid="tooltip-copy">{title}</div> : null}
      {children}
    </div>
  ),
}));
/* eslint-enable react/prop-types */
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "owner" }),
}));
vi.mock("src/utils/rolePermissionMapping", async (importOriginal) => ({
  ...(await importOriginal()),
  PERMISSIONS: { UPDATE: "update" },
  RolePermission: { DATASETS: { update: { owner: true } } },
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({ can: { run: true }, reason: () => null }),
}));
vi.mock("../../states", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunExperimentStoreShallow: (select) =>
    select({ initiateCreateMode: vi.fn() }),
}));
vi.mock(
  "../../DataTab/Versions/PendingChangesGate",
  async (importOriginal) => ({
    ...(await importOriginal()),
    usePendingChangesGate: () => (_action, callback) => callback(),
  }),
);
vi.mock("src/sections/common/Datasets/datasetKind", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetKind: () => ({ kind: "rows", dataset: { kind: "rows" } }),
}));
vi.mock("../../ExperimentTab/useOpenSource", async (importOriginal) => ({
  ...(await importOriginal()),
  default: () => vi.fn(),
}));

afterEach(cleanup);

const ROW_REASON =
  "Add at least one row on the Data tab before running an experiment.";

describe("NewExperimentButton disabled requirement message", () => {
  it("shows disabledReason in the header tooltip when disabled", () => {
    render(
      <NewExperimentButton
        placement="header"
        disabled
        disabledReason={ROW_REASON}
      />,
    );

    expect(
      screen.getByRole("button", { name: "New experiment" }),
    ).toBeDisabled();
    expect(
      screen.getByTestId("new-experiment-disabled-reason"),
    ).toHaveTextContent(ROW_REASON);
  });

  it("shows disabledReason in the experiments placement tooltip when disabled", () => {
    render(
      <NewExperimentButton
        placement="experiments"
        disabled
        disabledReason={ROW_REASON}
      />,
    );

    expect(
      screen.getByRole("button", { name: "New experiment" }),
    ).toBeDisabled();
    expect(screen.getByTestId("tooltip-copy")).toHaveTextContent(ROW_REASON);
  });
});
