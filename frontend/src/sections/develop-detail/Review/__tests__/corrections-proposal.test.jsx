import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import CorrectExpectedField from "src/sections/annotations/queues/annotate/CorrectExpectedField";
import CorrectionsBlock from "../CorrectionsBlock";
import CorrectionsOption from "../CorrectionsOption";

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: vi.fn(), post: vi.fn(), patch: vi.fn() },
}));
vi.mock("src/components/iconify", () => ({ default: () => <span /> }));
vi.mock("src/sections/common/ux/toast", () => ({ default: vi.fn() }));

const context = {
  corrections: {
    dataset_id: "dataset-one",
    row_id: "row-one",
    column_id: "column-one",
    queue_id: "queue-one",
    queue_name: "Review",
    item_id: "item-one",
    column_name: "answer",
    current: "Original answer",
    can_correct: true,
  },
};
let client;
const mount = (children = <CorrectExpectedField context={context} />) => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={client}>{children}</QueryClientProvider>,
  );
};
const submitted = () =>
  act(() =>
    client.getMutationCache().notify({
      type: "updated",
      action: { type: "success" },
      mutation: {
        state: {
          variables: {
            queueId: "queue-one",
            itemId: "item-one",
            annotations: [],
          },
        },
      },
    }),
  );
const edit = () => {
  fireEvent.click(screen.getByRole("button", { name: "Correct" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Corrected answer" }), {
    target: { value: "  Exact correction\n" },
  });
};

beforeEach(() => {
  vi.clearAllMocks();
  axios.post.mockResolvedValue({ data: { result: { id: "proposal" } } });
});
afterEach(() => setLaunchOverrideForTest(null));

describe("reviewer correction proposal", () => {
  it("submits the exact draft with a required reason through the real transport", async () => {
    mount();
    edit();
    fireEvent.change(
      screen.getByRole("textbox", { name: /Reason for correction/ }),
      { target: { value: "Reference agrees" } },
    );
    submitted();
    await waitFor(() =>
      expect(axios.post).toHaveBeenCalledWith(
        "/model-hub/datasets/dataset-one/corrections/",
        {
          row_id: "row-one",
          column_id: "column-one",
          value: "  Exact correction\n",
          reason: "Reference agrees",
          source: {
            queue_id: "queue-one",
            queue_name: "Review",
            item_id: "item-one",
          },
        },
      ),
    );
    await waitFor(() =>
      expect(
        screen.queryByRole("textbox", { name: "Corrected answer" }),
      ).toBeNull(),
    );
  });

  it("does not send an unexplained proposal", () => {
    mount();
    edit();
    submitted();
    expect(axios.post).not.toHaveBeenCalled();
    expect(
      screen.getByRole("textbox", { name: "Corrected answer" }),
    ).toBeTruthy();
  });

  it("retains the draft if the proposal endpoint refuses it", async () => {
    axios.post.mockRejectedValue({ result: "Review not found" });
    mount();
    edit();
    fireEvent.change(
      screen.getByRole("textbox", { name: /Reason for correction/ }),
      { target: { value: "Reference agrees" } },
    );
    submitted();
    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    expect(
      screen.getByRole("textbox", { name: "Corrected answer" }).value,
    ).toBe("  Exact correction\n");
  });

  it("offers the proposal field without a claim while unreleased parts are shown", () => {
    setLaunchOverrideForTest({
      launch: true,
      madeReal: [],
      showUnreleased: true,
    });
    mount();
    expect(screen.getByRole("button", { name: "Correct" })).toBeTruthy();
  });

  it("keeps every entry point hidden and request-free without a walked launch claim while unreleased parts are hidden", () => {
    setLaunchOverrideForTest({
      launch: true,
      madeReal: [],
      showUnreleased: false,
    });
    mount(
      <>
        <CorrectExpectedField context={context} />
        <CorrectionsBlock datasetId="dataset-one" />
        <CorrectionsOption
          datasetId="dataset-one"
          value={null}
          onChange={vi.fn()}
        />
      </>,
    );
    expect(screen.queryByTestId("correct-expected")).toBeNull();
    expect(screen.queryByTestId("corrections-block")).toBeNull();
    expect(screen.queryByTestId("corrections-option")).toBeNull();
    expect(axios.get).not.toHaveBeenCalled();
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("shows the existing proposal field when the lead claims the surface", () => {
    setLaunchOverrideForTest({
      showUnreleased: false,
      launch: true,
      madeReal: ["dataset.collab.corrections"],
    });
    mount();
    expect(screen.getByRole("button", { name: "Correct" })).toBeTruthy();
  });
});
