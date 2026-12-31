import React from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { render } from "src/utils/test-utils";
import { useEditColumnNameStore } from "../../states";

const http = vi.hoisted(() => ({ put: vi.fn() }));

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ dataset: "dataset-1" }),
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, put: http.put } };
});
vi.mock("../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));

import EditColumnName from "../EditColumnName";

beforeEach(() => {
  http.put.mockResolvedValue({ data: { status: true } });
  act(() =>
    useEditColumnNameStore
      .getState()
      .setEditColumnName({ id: "column-1", name: "question" }),
  );
  render(
    <QueryClientProvider client={new QueryClient()}>
      <EditColumnName />
    </QueryClientProvider>,
  );
});
afterEach(() => {
  cleanup();
  act(() => useEditColumnNameStore.getState().setEditColumnName(null));
  http.put.mockReset();
});

it("refuses a name of only spaces in the form, then saves a real one trimmed", async () => {
  const user = userEvent.setup();
  const name = screen.getByRole("textbox");
  const save = screen.getByRole("button", { name: "Save" });

  await user.clear(name);
  await user.type(name, "   ");
  await user.click(save);
  expect(
    await screen.findByText("Column name is required"),
  ).toBeInTheDocument();
  expect(http.put).not.toHaveBeenCalled();

  await user.type(name, "prompt ");
  await user.click(save);
  await waitFor(() => expect(http.put).toHaveBeenCalledTimes(1));
  expect(http.put.mock.calls[0][1]).toEqual({ new_column_name: "prompt" });
});
