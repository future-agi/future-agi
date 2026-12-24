// The public dataset page asks the server for each page and search
// (dataset_public_link.read_page), and says so when it cannot have them.
import React from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { HelmetProvider } from "react-helmet-async";

const http = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get: http.get },
  endpoints: { sharedLinks: { resolve: (t) => `/tracer/shared/${t}/` } },
}));
const { default: SharedDatasetView } = await import("../SharedDatasetView");

const answer = (page, text) => ({
  resource_type: "dataset",
  access_type: "public",
  data: {
    name: "Golden set",
    expires_at: "2026-12-31T12:00:00+00:00",
    shared_by: { name: "Maya Chen" },
    columns: [{ id: "c1", name: "question", data_type: "text" }],
    rows: {
      total: 62,
      page,
      page_size: 50,
      items: [{ row_id: `r${page}`, n: page, values: { c1: text } }],
    },
  },
});

beforeEach(() => {
  http.get.mockReset();
});
afterEach(cleanup);

const show = () =>
  render(
    <HelmetProvider>
      <QueryClientProvider client={new QueryClient()}>
        <SharedDatasetView token="tok" shared={answer(1, "First page")} />
      </QueryClientProvider>
    </HelmetProvider>,
  );

it("reads the next page and a search from the server", async () => {
  http.get.mockImplementation(async (_url, { params }) => ({
    data: answer(params.page, params.search ? "Found" : "Second page"),
  }));
  show();
  expect(screen.getByTestId("shared-dataset-header")).toHaveTextContent(
    /^Golden set · Shared by Maya Chen · Read-only · Expires/,
  );
  expect(screen.getAllByRole("tab")).toHaveLength(1);
  expect(http.get).not.toHaveBeenCalled();
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  expect(await screen.findByText("Second page")).toBeVisible();
  expect(screen.getByText("51–62 of 62 rows")).toBeVisible();
  expect(screen.getByRole("button", { name: "Next" })).toBeDisabled();
  fireEvent.change(screen.getByLabelText("Search rows"), {
    target: { value: "found" },
  });
  expect(await screen.findByText("Found")).toBeVisible();
  expect(http.get.mock.calls).toEqual([
    ["/tracer/shared/tok/", { params: { page: 2 } }],
    ["/tracer/shared/tok/", { params: { page: 1, search: "found" } }],
  ]);
});

it.each([
  [404, "This link was turned off or has expired.", false],
  [410, "This link was turned off or has expired.", false],
  [429, "Too many searches on this link. Wait a few seconds.", true],
  [503, "These rows couldn't be loaded.", true],
])("shows no other rows after a %s", async (statusCode, text, again) => {
  http.get.mockRejectedValue({ statusCode });
  show();
  fireEvent.click(screen.getByRole("button", { name: "Next" }));
  expect(await screen.findByRole("alert")).toHaveTextContent(text);
  expect(screen.queryByText("First page")).toBeNull();
  expect(screen.getByTestId("shared-range")).toBeEmptyDOMElement();
  const retry = screen.queryByRole("button", { name: "Try again" });
  expect(Boolean(retry)).toBe(again);
  if (!again) return;
  http.get.mockResolvedValue({ data: answer(2, "Second page") });
  fireEvent.click(retry);
  await waitFor(() => expect(screen.getByText("Second page")).toBeVisible());
});
