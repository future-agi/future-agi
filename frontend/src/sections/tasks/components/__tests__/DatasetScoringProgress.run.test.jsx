import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import axios from "src/utils/axios";
import { enqueueSnackbar } from "src/components/snackbar";
import { getContractedApiMethods } from "src/api/contracts/api-surface";
import { describeDatasetRunOutcome } from "../../datasetSourceApi";
import DatasetScoringProgress from "../DatasetScoringProgress";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));

const TASK_ID = "0b9f1c2e-3d4a-4b5c-8d6e-7f8091a2b3c4";
const ROUTE = "/tracer/eval-task/{task_id}/dataset-run/";
const progress = { total_rows: 2, scored_rows: 1, pending_rows: 1 };

const renderProgress = (initialProgress = progress) =>
  render(
    <MemoryRouter>
      <DatasetScoringProgress
        taskId={TASK_ID}
        datasetSource={{ datasetId: "ds-1", datasetName: "Support" }}
        initialProgress={initialProgress}
      />
    </MemoryRouter>,
  );

describe("DatasetScoringProgress: running the task on its dataset", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    axios.get.mockResolvedValue({ data: { result: progress } });
    axios.post.mockResolvedValue({
      data: {
        result: {
          ...progress,
          scored_rows: 2,
          pending_rows: 0,
          status: "completed",
          newly_scored_rows: 1,
          newly_failed_rows: 0,
          skipped_existing_rows: 1,
          dispatched_rows: 1,
        },
      },
    });
  });

  it.each([
    ["Run on dataset", false, "Dataset scoring run completed"],
    ["Re-score all", true, "Dataset re-scoring completed"],
  ])(
    "%s posts to the route the API serves and reports success when rows are newly scored",
    async (button, forceRescore, expectedMessage) => {
      renderProgress();
      fireEvent.click(screen.getByRole("button", { name: button }));

      expect(getContractedApiMethods(ROUTE)).toContain("post");
      await waitFor(() =>
        expect(axios.post).toHaveBeenCalledWith(
          ROUTE.replace("{task_id}", TASK_ID),
          { force_rescore: forceRescore },
        ),
      );
      await waitFor(() =>
        expect(enqueueSnackbar).toHaveBeenCalledWith(expectedMessage, {
          variant: "success",
        }),
      );
      await waitFor(() =>
        expect(screen.getByRole("button", { name: button })).toBeEnabled(),
      );
      expect(
        screen.queryByTestId("dataset-scoring-run-notice"),
      ).not.toBeInTheDocument();
    },
  );

  it("warns instead of claiming success when 0 rows were scored and unscored rows remain", async () => {
    const unscoredProgress = {
      total_rows: 3,
      scored_rows: 0,
      failed_rows: 0,
      pending_rows: 3,
      percent_complete: 0,
      status: "pending",
    };
    axios.get.mockResolvedValue({ data: { result: unscoredProgress } });
    axios.post.mockResolvedValue({
      data: {
        result: {
          ...unscoredProgress,
          newly_scored_rows: 0,
          newly_failed_rows: 0,
          skipped_existing_rows: 0,
          dispatched_rows: 0,
        },
      },
    });

    renderProgress(unscoredProgress);
    fireEvent.click(screen.getByRole("button", { name: "Run on dataset" }));

    const notice = await screen.findByTestId("dataset-scoring-run-notice");
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "No rows were scored (0 of 3 unscored rows processed). Dataset scoring is not yet enabled for this eval task.",
      { variant: "warning" },
    );
    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      "Dataset scoring run completed",
      expect.anything(),
    );
    expect(notice).toHaveTextContent(
      "No rows were scored (0 of 3 unscored rows processed). Dataset scoring is not yet enabled for this eval task.",
    );
  });

  it("shows an info message when all rows are already scored", async () => {
    const alreadyScoredProgress = {
      total_rows: 3,
      scored_rows: 3,
      failed_rows: 0,
      pending_rows: 0,
      percent_complete: 100,
      status: "completed",
    };
    axios.get.mockResolvedValue({ data: { result: alreadyScoredProgress } });
    axios.post.mockResolvedValue({
      data: {
        result: {
          ...alreadyScoredProgress,
          newly_scored_rows: 0,
          newly_failed_rows: 0,
          skipped_existing_rows: 3,
          dispatched_rows: 0,
        },
      },
    });

    renderProgress(alreadyScoredProgress);
    fireEvent.click(screen.getByRole("button", { name: "Run on dataset" }));

    const notice = await screen.findByTestId("dataset-scoring-run-notice");
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "All rows are already scored; no new rows needed scoring.",
      { variant: "info" },
    );
    expect(notice).toHaveTextContent(
      "All rows are already scored; no new rows needed scoring.",
    );
  });

  it("warns on Re-score all when 0 rows were re-scored even if all rows were previously scored", async () => {
    const alreadyScoredProgress = {
      total_rows: 3,
      scored_rows: 3,
      failed_rows: 0,
      pending_rows: 0,
      percent_complete: 100,
      status: "completed",
    };
    axios.get.mockResolvedValue({ data: { result: alreadyScoredProgress } });
    axios.post.mockResolvedValue({
      data: {
        result: {
          ...alreadyScoredProgress,
          newly_scored_rows: 0,
          newly_failed_rows: 0,
          skipped_existing_rows: 0,
          dispatched_rows: 0,
        },
      },
    });

    renderProgress(alreadyScoredProgress);
    fireEvent.click(screen.getByRole("button", { name: "Re-score all" }));

    const notice = await screen.findByTestId("dataset-scoring-run-notice");
    expect(enqueueSnackbar).toHaveBeenCalledTimes(1);
    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "No rows were re-scored (0 of 3 rows processed). Dataset scoring is not yet enabled for this eval task.",
      { variant: "warning" },
    );
    expect(notice).toHaveTextContent(
      "No rows were re-scored (0 of 3 rows processed). Dataset scoring is not yet enabled for this eval task.",
    );
  });
});

describe("describeDatasetRunOutcome", () => {
  it("warns when the dataset has 0 rows", () => {
    expect(
      describeDatasetRunOutcome({
        total_rows: 0,
        scored_rows: 0,
        newly_scored_rows: 0,
        newly_failed_rows: 0,
        dispatched_rows: 0,
      }),
    ).toEqual({
      variant: "warning",
      message: "No rows were scored because this dataset has no rows.",
    });
  });

  it("reports an error when all attempted rows failed", () => {
    expect(
      describeDatasetRunOutcome({
        total_rows: 2,
        scored_rows: 0,
        failed_rows: 2,
        newly_scored_rows: 0,
        newly_failed_rows: 2,
        dispatched_rows: 2,
      }),
    ).toEqual({
      variant: "error",
      message: "Dataset scoring failed for 2 rows (0 scored).",
    });
  });

  it("warns with counts when some rows scored and some failed", () => {
    expect(
      describeDatasetRunOutcome({
        total_rows: 3,
        scored_rows: 2,
        failed_rows: 1,
        newly_scored_rows: 2,
        newly_failed_rows: 1,
        dispatched_rows: 3,
      }),
    ).toEqual({
      variant: "warning",
      message: "Dataset scoring completed with errors (2 scored, 1 failed).",
    });
  });

  it("honors already_scored_rows when provided", () => {
    expect(
      describeDatasetRunOutcome({
        total_rows: 4,
        already_scored_rows: 4,
        newly_scored_rows: 0,
      }),
    ).toEqual({
      variant: "info",
      message: "All rows are already scored; no new rows needed scoring.",
    });
  });
});
