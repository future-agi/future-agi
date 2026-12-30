import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

import axios from "src/utils/axios";
import { getContractedApiMethods } from "src/api/contracts/api-surface";
import DatasetScoringProgress from "../DatasetScoringProgress";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/components/snackbar", () => ({ enqueueSnackbar: vi.fn() }));

const TASK_ID = "0b9f1c2e-3d4a-4b5c-8d6e-7f8091a2b3c4";
const ROUTE = "/tracer/eval-task/{task_id}/dataset-run/";
const progress = { total_rows: 2, scored_rows: 1, pending_rows: 1 };

describe("DatasetScoringProgress: running the task on its dataset", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    axios.get.mockResolvedValue({ data: { result: progress } });
    axios.post.mockResolvedValue({ data: { result: progress } });
  });

  it.each([
    ["Run on dataset", false],
    ["Re-score all", true],
  ])("%s posts to the route the API serves", async (button, forceRescore) => {
    render(
      <MemoryRouter>
        <DatasetScoringProgress
          taskId={TASK_ID}
          datasetSource={{ datasetId: "ds-1", datasetName: "Support" }}
          initialProgress={progress}
        />
      </MemoryRouter>,
    );
    fireEvent.click(screen.getByRole("button", { name: button }));

    expect(getContractedApiMethods(ROUTE)).toContain("post");
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        ROUTE.replace("{task_id}", TASK_ID),
        { force_rescore: forceRescore },
      ),
    );
    await waitFor(() =>
      expect(screen.getByRole("button", { name: button })).toBeEnabled(),
    );
  });
});
