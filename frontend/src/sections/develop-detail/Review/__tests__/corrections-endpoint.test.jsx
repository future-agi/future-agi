import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import CorrectionsBlock from "../CorrectionsBlock";

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: vi.fn(), post: vi.fn(), patch: vi.fn() },
}));
vi.mock("src/components/iconify", () => ({ default: () => <span /> }));
vi.mock("src/sections/common/ux/toast", () => ({ default: vi.fn() }));
vi.mock("../useRescoreOnVersion", () => ({
  default: () => ({ offer: async () => ({}) }),
}));
vi.mock("src/api/develop/dataset-versions", () => ({
  useDatasetVersions: () => ({ data: [] }),
  latestOf: () => null,
  useSaveDatasetVersion: () => ({ mutateAsync: vi.fn() }),
}));

const correction = {
  id: "fix-one",
  row_id: "row-one",
  column_id: "column-one",
  row_label: "Row 1",
  column_name: "answer",
  reviewer: { name: "Reviewer" },
  before: "Original answer",
  current: "Original answer",
  after: "Exact corrected answer",
  reason: "Verified against the reference",
  status: "suggested",
  source: {},
  stale: false,
  in_dataset: false,
};
let canApply;
let status;
const mount = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({
          defaultOptions: {
            queries: { retry: false },
            mutations: { retry: false },
          },
        })
      }
    >
      <CorrectionsBlock datasetId="dataset-one" />
    </QueryClientProvider>,
  );

beforeEach(() => {
  canApply = true;
  status = "suggested";
  vi.clearAllMocks();
  axios.get.mockImplementation(async () => ({
    data: {
      status: true,
      result: {
        corrections: [
          {
            ...correction,
            status,
            applied_version: status === "applied" ? 1 : null,
          },
        ],
        can_apply: canApply,
        total: 1,
        has_more: false,
      },
    },
  }));
  axios.patch.mockImplementation(async (_url, body) => {
    status = body.status;
    return {
      data: {
        status: true,
        result: { ...correction, status, applied_version: 1 },
      },
    };
  });
});

describe("correction endpoint wiring", () => {
  it("mounts the prototype and applies through the decision endpoint without a preexisting version", async () => {
    mount();
    expect(
      await screen.findByText("Row 1 · answer · by Reviewer"),
    ).toBeTruthy();
    expect(screen.getByText("Verified against the reference")).toBeTruthy();
    fireEvent.click(screen.getByRole("button", { name: "Save 1 correction" }));
    await waitFor(() =>
      expect(axios.patch).toHaveBeenCalledWith(
        "/model-hub/datasets/dataset-one/corrections/fix-one/",
        { status: "applied" },
      ),
    );
    expect(await screen.findByText("Saved in v1")).toBeTruthy();
    expect(axios.post).not.toHaveBeenCalled();
  });

  it("dismisses through the endpoint and refreshes the persisted status", async () => {
    mount();
    fireEvent.click(await screen.findByRole("button", { name: "Dismiss" }));
    expect(await screen.findByText("Dismissed")).toBeTruthy();
    expect(axios.patch).toHaveBeenCalledWith(
      "/model-hub/datasets/dataset-one/corrections/fix-one/",
      { status: "dismissed" },
    );
  });

  it("shows the proposal but no decision actions to a reviewer", async () => {
    canApply = false;
    mount();
    await screen.findByText("Corrections (1)");
    expect(screen.queryByRole("button", { name: "Dismiss" })).toBeNull();
    expect(screen.queryByRole("button", { name: /^Save/ })).toBeNull();
    expect(axios.patch).not.toHaveBeenCalled();
  });

  it("reads every bounded page rather than silently omitting later proposals", async () => {
    axios.get.mockImplementation(async (_url, { params }) => ({
      data: {
        status: true,
        result: {
          corrections: [
            {
              ...correction,
              id: `fix-${params.page}`,
              row_label: `Row ${params.page + 1}`,
            },
          ],
          can_apply: false,
          total: 2,
          has_more: params.page === 0,
        },
      },
    }));
    mount();
    expect(await screen.findByText("Corrections (2)")).toBeTruthy();
    expect(screen.getByText("Row 2 · answer · by Reviewer")).toBeTruthy();
    expect(axios.get).toHaveBeenCalledTimes(2);
    expect(axios.get.mock.calls[0][1].params).toMatchObject({
      page: 0,
      page_size: 100,
    });
    expect(axios.get.mock.calls[1][1].params.page).toBe(1);
  });

  it("does not mark a refused decision saved", async () => {
    axios.patch.mockRejectedValue({
      result: "The row changed since this was suggested.",
    });
    mount();
    fireEvent.click(
      await screen.findByRole("button", { name: "Save 1 correction" }),
    );
    await waitFor(() => expect(axios.patch).toHaveBeenCalledTimes(1));
    expect(screen.queryByText("Saved in v1")).toBeNull();
    expect(axios.post).not.toHaveBeenCalled();
  });
});
