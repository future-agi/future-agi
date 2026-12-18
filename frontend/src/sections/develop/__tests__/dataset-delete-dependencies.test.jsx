import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import ConfirmDeleteDatasets from "../ConfirmDeleteDatasets";
import { datasetDeleteDependencies, deleteConfirmCopy } from "../datasetList";
import { deleteConfirmCopy as headerDeleteConfirmCopy } from "src/sections/develop-detail/DevelopBar/deleteConfirmCopy";

describe("dataset deletion confirmation dependencies", () => {
  it("handles zero dependent resources cleanly", () => {
    const item = {
      id: "ds-0",
      name: "Clean set",
      numberOfExperiments: 0,
      latest_version: { number: 0 },
      numberOfLeaderboards: 0,
      numberOfResults: 0,
    };
    const deps = datasetDeleteDependencies([item]);
    expect(deps).toEqual({
      experiments: 0,
      versions: 0,
      leaderboards: 0,
      results: 0,
    });
    const listCopy = deleteConfirmCopy([item]);
    expect(listCopy.blocked).toBe(false);
    expect(listCopy.body).toBe("You can undo for 10 seconds.");

    const headerCopy = headerDeleteConfirmCopy([item]);
    expect(headerCopy.blocked).toBe(false);
    expect(headerCopy.body).toBe("This action cannot be undone.");
  });

  it("warns about single leaderboard and stored result dependency with export guidance", () => {
    const item = {
      id: "ds-1",
      name: "Eval set",
      numberOfExperiments: 0,
      latest_version: { number: 1 },
      leaderboard_count: 1,
      stored_results_count: 1,
    };
    const listCopy = deleteConfirmCopy([item]);
    expect(listCopy.blocked).toBe(false);
    expect(listCopy.body).toMatch(/1 version/);
    expect(listCopy.body).toMatch(/1 leaderboard/);
    expect(listCopy.body).toMatch(/1 stored result/);
    expect(listCopy.body).toMatch(/stop working/i);
    expect(listCopy.body).toMatch(/Export/i);
    expect(listCopy.exportRecommended).toBe(true);

    const headerCopy = headerDeleteConfirmCopy([item]);
    expect(headerCopy.body).toMatch(/1 leaderboard/);
    expect(headerCopy.body).toMatch(/1 stored result/);
    expect(headerCopy.body).toMatch(/Export/i);
  });

  it("warns about many dependent experiments, versions, leaderboards, and stored results", () => {
    const items = [
      {
        id: "ds-a",
        name: "Alpha",
        numberOfExperiments: 2,
        latest_version: { number: 4 },
        numberOfLeaderboards: 3,
        results_count: 12,
      },
      {
        id: "ds-b",
        name: "Beta",
        numberOfExperiments: 1,
        latest_version: { number: 2 },
        numberOfLeaderboards: 2,
        results_count: 8,
      },
    ];
    const copy = deleteConfirmCopy(items);
    expect(copy.blocked).toBe(true);
    expect(copy.dependencies).toEqual({
      experiments: 3,
      versions: 6,
      leaderboards: 5,
      results: 20,
    });
    expect(copy.body).toMatch(/3 experiments/);
    expect(copy.body).toMatch(/5 leaderboards/);
    expect(copy.body).toMatch(/20 stored results/);
    expect(copy.body).toMatch(/Export/i);
  });

  it("renders dependency chips, impact warning, and safe export action in ConfirmDeleteDatasets", () => {
    const onExport = vi.fn();
    const onConfirm = vi.fn();
    render(
      <ConfirmDeleteDatasets
        open
        onClose={vi.fn()}
        onConfirm={onConfirm}
        onExport={onExport}
        isLoading={false}
        datasets={[
          {
            id: "ds-ui",
            name: "Golden Benchmark",
            numberOfExperiments: 0,
            latest_version: { number: 3 },
            numberOfLeaderboards: 2,
            numberOfResults: 15,
          },
        ]}
      />,
    );

    expect(screen.getByText('Delete "Golden Benchmark"?')).toBeVisible();
    const depRow = screen.getByTestId("dataset-delete-dependencies");
    expect(depRow).toHaveTextContent("3 versions");
    expect(depRow).toHaveTextContent("2 leaderboards");
    expect(depRow).toHaveTextContent("15 stored results");
    expect(
      screen.getByTestId("dataset-delete-impact-warning"),
    ).toHaveTextContent(
      /Leaderboards referencing this dataset will lose rankings/i,
    );

    fireEvent.click(screen.getByTestId("dataset-delete-export"));
    expect(onExport).toHaveBeenCalledTimes(1);

    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(onConfirm).toHaveBeenCalledTimes(1);
  });
});
