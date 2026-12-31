// `Add output to dataset as expected…` in a side-by-side lane's menu copies the
// lane's trial through datasets/{id}/rows/from-results/, as the Results page
// does: the imports API has no experiment source.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import AddLaneOutputDialog, {
  addOutputAction,
  addOutputBlocked,
} from "../AddLaneOutput";

const h = vi.hoisted(() => ({ get: vi.fn(), post: vi.fn(), toast: vi.fn() }));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { get: h.get, post: h.post },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => h.toast(...args),
  closeSnackbar: vi.fn(),
}));

const DATASET = "11111111-1111-4111-8111-111111111111";
const RUN = "22222222-2222-4222-8222-222222222222";
const EXAMPLE = "33333333-3333-4333-8333-333333333333";
// A lane of task_comparison() with its second try on screen.
const LANE = {
  id: RUN,
  run_id: RUN,
  label: "#4",
  name: "Refund prompt",
  kind: "prompt",
  trials: [
    { trial: 1, output: "No." },
    { trial: 2, output: "Yes, refunded." },
  ],
  trial: { trial: 2, output: "Yes, refunded." },
};

beforeEach(() => {
  vi.clearAllMocks();
  h.get.mockImplementation(async (url) => ({
    data: {
      result: url.includes("dataset/columns/")
        ? { columns: [{ id: "c-q", name: "question", data_type: "text" }] }
        : { datasets: [] },
    },
  }));
  h.post.mockResolvedValue({
    status: 200,
    data: {
      status: true,
      result: {
        dataset_id: "made-1",
        dataset_name: "Golden answers",
        rows_requested: 1,
        rows_added: 1,
        rows_failed: 0,
        failures: [],
        columns: {},
        link: "/dashboard/develop/made-1?tab=data",
      },
    },
  });
});
afterEach(cleanup);

describe("a lane's Add output to dataset", () => {
  it("opens on the run's answer as expected and copies the try on screen", async () => {
    const onClose = vi.fn();
    render(
      <AddLaneOutputDialog
        lane={LANE}
        datasetId={DATASET}
        exampleId={EXAMPLE}
        onClose={onClose}
      />,
    );
    expect(
      await screen.findByLabelText("Use #4's output as the expected value"),
    ).toBeChecked();
    fireEvent.change(screen.getByLabelText("New dataset name"), {
      target: { value: "Golden answers" },
    });
    const add = screen.getByRole("button", {
      name: "Add 1 row to Golden answers",
    });
    await waitFor(() => expect(add).toBeEnabled());
    fireEvent.click(add);

    await waitFor(() => expect(h.post).toHaveBeenCalledOnce());
    const [url, body] = h.post.mock.calls[0];
    expect(url).toBe("/model-hub/datasets/new/rows/from-results/");
    expect(body).toMatchObject({
      source_dataset_id: DATASET,
      run_id: RUN,
      example_ids: [EXAMPLE],
      trial: 2,
      mode: "copy",
      expected_from: "output",
      new_dataset_name: "Golden answers",
      column_map: { "c-q": "question", expected: "expected", output: "output" },
    });
    await waitFor(() => expect(onClose).toHaveBeenCalledWith(true));
    expect(h.toast).toHaveBeenCalled();
  });

  it("is on for a run with an answer, and says why when it is off", () => {
    const onOpen = vi.fn();
    const action = addOutputAction(LANE, { onOpen });
    expect(action).toMatchObject({ disabled: false, reason: null });
    action.onClick();
    expect(onOpen).toHaveBeenCalledWith(LANE);

    expect(addOutputBlocked(LANE, { isViewer: true })).toMatch(/view access/);
    expect(addOutputBlocked(LANE, { blind: true })).toMatch(/Blind off/);
    expect(addOutputBlocked({ ...LANE, kind: "production" }, {})).toMatch(
      /Use Observe/,
    );
    expect(addOutputBlocked({ ...LANE, id: "legacy:e1" }, {})).toMatch(
      /Classic/,
    );
    expect(
      addOutputBlocked({ ...LANE, trial: { trial: 1, output: null } }, {}),
    ).toMatch(/no output/);
  });
});
