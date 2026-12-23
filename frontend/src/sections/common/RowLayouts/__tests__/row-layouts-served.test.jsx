// The server keeps saved views of the grid only (surface choices in
// futureagi/model_hub/serializers/dataset_views.py) and has no PUT for one, so
// on the real backend the Row tab shows without the layout controls.
import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";
import RowLayoutTab from "../RowLayoutTab";

const http = vi.hoisted(() => ({
  get: vi.fn(() => Promise.resolve({ data: { result: {} } })),
  put: vi.fn(() => Promise.resolve({ data: { result: {} } })),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: { ...actual.default, get: http.get, put: http.put },
  };
});

afterEach(() => setRealBackendForTests(null));

it("shows the plain Row tab where the server keeps no layouts", () => {
  setRealBackendForTests(true);
  render(
    <RowLayoutTab
      datasetId="0b7c5a52-6f0e-4a8e-9a43-2a1f0e1d3c11"
      rowId="6d1b1f7e-3c55-4a2b-8e4b-1f6a9c2d7e01"
      model={{}}
    >
      <div>Row fields</div>
    </RowLayoutTab>,
  );

  expect(screen.getByText("Row fields")).toBeInTheDocument();
  expect(screen.queryByTestId("row-layout-bar")).not.toBeInTheDocument();
  expect(http.get).not.toHaveBeenCalled();
  expect(http.put).not.toHaveBeenCalled();
});
