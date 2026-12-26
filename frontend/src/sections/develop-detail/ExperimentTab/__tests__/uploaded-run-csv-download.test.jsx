import React from "react";
import PropTypes from "prop-types";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { render } from "src/utils/test-utils";
import axios from "src/utils/axios";
import RunRowMenu from "../RunRowMenu";
import { useLeaderboardActions } from "../useLeaderboardActions";

const snackbarMock = vi.fn();
vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: (...args) => snackbarMock(...args),
  };
});

function MenuHarness({ datasetId, run }) {
  const actions = useLeaderboardActions(datasetId, { runs: [run] });
  const context = {
    datasetId,
    group: "none",
    allRuns: [run],
    runsPerExperiment: new Map(),
    visibleByExperiment: new Map(),
    canDownload: true,
    canEdit: true,
    canRun: true,
    canDelete: true,
    downloadCsv: actions.downloadCsv,
    copyText: actions.copyText,
    requestRerun: actions.requestRerun,
    requestDelete: actions.requestDelete,
    openRename: actions.openRename,
    pinBaseline: actions.pinBaseline,
    unpinBaseline: actions.unpinBaseline,
    duplicate: actions.duplicate,
    navigate: vi.fn(),
  };
  return <RunRowMenu data={run} node={{ group: false }} context={context} />;
}

MenuHarness.propTypes = {
  datasetId: PropTypes.string.isRequired,
  run: PropTypes.object.isRequired,
};

describe("OME-2806: Uploaded-run CSV download uses dataset results export=csv", () => {
  const createObjectURL = vi.fn(() => "blob:uploaded-csv");
  const revokeObjectURL = vi.fn();

  beforeEach(() => {
    vi.restoreAllMocks();
    snackbarMock.mockReset();
    window.URL.createObjectURL = createObjectURL;
    window.URL.revokeObjectURL = revokeObjectURL;
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
  });

  it("downloads CSV via datasets/{id}/results/?runs=<run_id>&baseline=none&export=csv when experiment_id is null", async () => {
    const getSpy = vi
      .spyOn(axios, "get")
      .mockResolvedValue({ data: "example_id,run_status\n1,completed\n" });

    const uploadedRun = {
      run_id: "run-uploaded-42",
      experiment_id: null,
      experiment_name: null,
      label: "SDK Upload #42",
      dataset_id: "ds-123",
      status: "completed",
      source: "external",
    };

    render(<MenuHarness datasetId="ds-123" run={uploadedRun} />);

    fireEvent.click(screen.getByRole("button", { name: /actions$/i }));
    fireEvent.click(await screen.findByText("Download CSV"));

    await waitFor(() => {
      expect(getSpy).toHaveBeenCalledTimes(1);
    });

    const [url, config] = getSpy.mock.calls[0];
    expect(url).toBe("/model-hub/datasets/ds-123/results/");
    expect(url).not.toContain("/experiments/v2/null/");
    expect(config).toEqual({
      params: { runs: "run-uploaded-42", baseline: "none", export: "csv" },
      responseType: "blob",
    });
    expect(snackbarMock).toHaveBeenCalledWith("CSV downloaded", {
      variant: "success",
    });
  });

  it("keeps classic experiment CSV download when experiment_id is present", async () => {
    const getSpy = vi
      .spyOn(axios, "get")
      .mockResolvedValue({ data: "col1\nval1\n" });

    const classicRun = {
      run_id: "run-classic-7",
      experiment_id: "exp-777",
      experiment_name: "Prompt Eval A",
      label: "Prompt Eval A",
      dataset_id: "ds-123",
      status: "completed",
    };

    render(<MenuHarness datasetId="ds-123" run={classicRun} />);

    fireEvent.click(screen.getByRole("button", { name: /actions$/i }));
    fireEvent.click(await screen.findByText("Download CSV"));

    await waitFor(() => {
      expect(getSpy).toHaveBeenCalledTimes(1);
    });

    expect(getSpy).toHaveBeenCalledWith(
      "/model-hub/experiments/v2/exp-777/download/",
      { responseType: "blob" },
    );
  });
});
