import React from "react";
import { createPortal } from "react-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

// A portal, as the real drawer: its clicks bubble to the row in React.
vi.mock(
  "src/sections/develop/DerivedDatasetsDrawer/DerivedDatasetsDrawer",
  () => ({
    default: ({ id, datasetName, datasetCount }) =>
      createPortal(
        <p>{`drawer ${id} ${datasetName} ${datasetCount}`}</p>,
        document.body,
      ),
  }),
);

import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { SURFACE_BY_ID } from "src/launch/launchSurfaces";
import { datasetListColumns } from "../datasetListColumns";
import {
  datasetListCatalog,
  sortingFromParam,
  sortParamFrom,
} from "../datasetList";
import { datasetCaps } from "../realBackendCaps";
import {
  realDatasetListParams,
  realDatasetListResult,
} from "../hooks/useDatasetListQuery";
import {
  DerivedDatasetsCell,
  OwnerCell,
  SourceCell,
} from "../DatasetListCells";

const state = (enabled) =>
  setLaunchOverrideForTest({
    showUnreleased: false,
    launch: true,
    experimentsBasic: false,
    madeReal: enabled ? ["dataset.list.columns"] : [],
  });
const extras = ["owner", "source", "updatedAt"];
// No list read carries a version, baseline or run.
const deferred = ["version", "baseline", "bestRun", "lastExperiment"];
afterEach(() => setLaunchOverrideForTest(null));

describe("real dataset list metadata columns", () => {
  it("has an independent shown capability owned by ORG", () => {
    expect(SURFACE_BY_ID["dataset.list.columns"]).toMatchObject({
      ships: "shown",
      madeRealBy: "ORG",
    });
    state(false);
    expect(datasetCaps(true).listColumns).toBe(true);
    state(true);
    expect(datasetCaps(true).listColumns).toBe(true);
  });

  it("adds only backed optional columns whether or not claimed", () => {
    for (const enabled of [false, true]) {
      state(enabled);
      // Only column metadata is read; cell callbacks never consume the omitted props.
      const columns = datasetListColumns(
        /** @type {Parameters<typeof datasetListColumns>[0]} */ ({
          real: true,
          rowActions: {},
        }),
      );
      const catalog = datasetListCatalog([], true);
      for (const id of extras) {
        expect(columns.some((column) => column.id === id)).toBe(true);
        expect(catalog.some((column) => column.id === id)).toBe(true);
      }
      for (const id of deferred) {
        expect(columns.some((column) => column.id === id)).toBe(false);
        expect(catalog.some((column) => column.id === id)).toBe(false);
      }
      expect(
        catalog
          .filter((column) => column.defaultVisible !== false)
          .map((column) => column.id),
      ).toEqual([
        "name",
        "numberOfDatapoints",
        "numberOfExperiments",
        "owner",
        "updatedAt",
        "createdAt",
      ]);
    }
  });

  it("keeps updated sorting on the real request and round-trips URL state", () => {
    state(true);
    for (const direction of ["asc", "desc"]) {
      const value = `updated_at:${direction}`;
      expect(sortParamFrom(sortingFromParam(value))).toBe(value);
      expect(
        JSON.parse(
          // The adapter accepts an absent folderPath (typeof guard at its boundary).
          realDatasetListParams(
            /** @type {Parameters<typeof realDatasetListParams>[0]} */ ({
              sortBy: "updated_at",
              sortOrder: direction,
            }),
          ).sort,
        ),
      ).toEqual([
        {
          column_id: "updated_at",
          type: direction === "asc" ? "ascending" : "descending",
        },
      ]);
    }
  });

  it("keeps updated sorting on the real request when the capability is not claimed", () => {
    state(false);
    for (const direction of ["asc", "desc"]) {
      expect(
        JSON.parse(
          // The adapter accepts an absent folderPath (typeof guard at its boundary).
          realDatasetListParams(
            /** @type {Parameters<typeof realDatasetListParams>[0]} */ ({
              sortBy: "updated_at",
              sortOrder: direction,
            }),
          ).sort,
        ),
      ).toEqual([
        {
          column_id: "updated_at",
          type: direction === "asc" ? "ascending" : "descending",
        },
      ]);
    }
  });

  it("preserves actual metadata without inventing an owner or a version", () => {
    const raw = {
      id: "dataset",
      created_by: "owner-id",
      created_by_name: "Dataset owner",
      source: "build",
      updated_at: "2026-10-28T12:00:00+00:00",
    };
    const [row] = realDatasetListResult({ datasets: [raw] }).items;
    expect(row).toMatchObject(raw);
    expect(row.latest_version).toBeUndefined();
    render(<OwnerCell row={row} />);
    expect(screen.getByText("Dataset owner")).toBeVisible();
    expect(screen.getByText("Dataset owner")).toHaveAttribute(
      "title",
      "Dataset owner",
    );
  });

  it("offers Derived, whose count opens the results without opening the dataset", async () => {
    state(false);
    expect(
      datasetListCatalog([], true).find((c) => c.id === "derivedDatasets"),
    ).toMatchObject({ label: "Derived", defaultVisible: false });
    const column = datasetListColumns(
      /** @type {Parameters<typeof datasetListColumns>[0]} */ ({
        real: true,
        rowActions: {},
      }),
    ).find((c) => c.id === "derivedDatasets");
    const [row] = realDatasetListResult({
      datasets: [{ id: "dataset", name: "QA", derived_datasets: 2 }],
    }).items;
    const openDataset = vi.fn();
    render(
      <div onClick={openDataset}>
        {column.cell({ row: { original: row } })}
      </div>,
    );

    await userEvent.click(
      screen.getByRole("button", { name: "QA: 2 derived" }),
    );
    await userEvent.click(screen.getByText("drawer dataset QA 2"));
    expect(openDataset).not.toHaveBeenCalled();
  });

  it("shows a dash when a dataset has no derived results", () => {
    render(<DerivedDatasetsCell row={{ id: "d", name: "QA" }} />);
    expect(screen.getByText("—")).toBeVisible();
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
  });

  it("labels the stored build origin without pretending every dataset was uploaded", () => {
    render(<SourceCell value="build" />);
    expect(screen.getByText("Build")).toBeVisible();
    expect(screen.queryByText("Upload")).not.toBeInTheDocument();
  });
});
