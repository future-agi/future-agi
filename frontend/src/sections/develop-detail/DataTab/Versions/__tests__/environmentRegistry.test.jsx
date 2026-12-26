import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import TagVersionDialog from "../TagVersionDialog";
import { isEnvironmentTag } from "../versionText";

const state = vi.hoisted(() => ({
  versions: [],
  update: vi.fn(),
  put: vi.fn(),
}));
vi.mock("src/api/develop/dataset-versions", () => ({
  useDatasetVersions: () => ({ data: state.versions }),
  useUpdateDatasetVersion: () => ({
    mutateAsync: state.update,
    isPending: false,
  }),
  apiErrorMessage: (error, fallback) => error.message ?? fallback,
}));
vi.mock("src/utils/axios", () => ({
  default: { put: (...args) => state.put(...args) },
  endpoints: { develop: { updateDataset: (id) => `/datasets/${id}/settings/` } },
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));

const version = { id: "version-1", number: 1, tags: [], labels: [] };
beforeEach(() => {
  state.versions = [{ ...version, environment_labels: ["canary"] }];
  state.update.mockReset().mockResolvedValue({ version });
  state.put.mockReset().mockResolvedValue({});
});

function openDialog() {
  render(
    <TagVersionDialog
      open
      datasetId="dataset-1"
      version={version}
      onClose={vi.fn()}
    />,
  );
}

describe("custom environment registry", () => {
  it("recognizes an environment without any currently assigned tag", () => {
    expect(isEnvironmentTag("canary", state.versions)).toBe(true);
    expect(isEnvironmentTag("ordinary", state.versions)).toBe(false);
    openDialog();
    fireEvent.change(screen.getByRole("combobox"), {
      target: { value: "canary" },
    });
    expect(screen.getByTestId("environment-note")).toBeTruthy();
    expect(screen.queryByTestId("make-environment")).toBeNull();
    expect(screen.getByTestId("tag-save").disabled).toBe(true);
    expect(state.put).not.toHaveBeenCalled();
  });

  it("preserves unassigned registrations when registering another environment", async () => {
    openDialog();
    fireEvent.change(screen.getByRole("combobox"), {
      target: { value: "preview" },
    });
    fireEvent.click(screen.getByTestId("make-environment"));
    fireEvent.change(screen.getByTestId("environment-note"), {
      target: { value: "Validated" },
    });
    fireEvent.click(screen.getByTestId("tag-save"));
    await waitFor(() => expect(state.update).toHaveBeenCalledWith({
      versionId: "version-1", tag: "preview", note: "Validated",
    }));
    expect(state.put).toHaveBeenCalledWith("/datasets/dataset-1/settings/", {
      dataset_config: { environment_labels: ["canary", "preview"] },
    });
  });

  it("reassigns an unassigned environment only with the entered note", async () => {
    openDialog();
    fireEvent.change(screen.getByRole("combobox"), {
      target: { value: "canary" },
    });
    fireEvent.change(screen.getByTestId("environment-note"), {
      target: { value: "Reassigned" },
    });
    fireEvent.click(screen.getByTestId("tag-save"));
    await waitFor(() => expect(state.update).toHaveBeenCalledWith({
      versionId: "version-1", tag: "canary", note: "Reassigned",
    }));
    expect(state.put).not.toHaveBeenCalled();
  });
});
