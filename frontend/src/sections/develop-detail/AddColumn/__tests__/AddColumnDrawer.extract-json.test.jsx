import React from "react";
import { afterEach, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { render } from "src/utils/test-utils";
import { useColumnFromPathStore } from "src/sections/common/Values/columnFromPathStore";
import { useAddColumnDrawerStore, useExtractJsonKeyStore } from "../../states";

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ dataset: "0b7c5a52-6f0e-4a8e-9a43-2a1f0e1d3c11" }),
}));
vi.mock("src/pages/dashboard/Develop/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ setActionSource: vi.fn() }),
}));
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("../Expression/ExpressionColumnDialog", () => ({
  default: () => null,
}));

import AddColumnDrawer from "../AddColumnDrawer";

afterEach(() => {
  cleanup();
  act(() => {
    useAddColumnDrawerStore.setState({ openAddColumnDrawer: false });
    useExtractJsonKeyStore.setState({ openExtractJsonKey: false });
    useColumnFromPathStore.getState().close();
  });
});

it("opens the form that needs no preview for Extract a JSON Key", async () => {
  act(() => useAddColumnDrawerStore.setState({ openAddColumnDrawer: true }));
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AddColumnDrawer />
    </QueryClientProvider>,
  );

  await userEvent
    .setup()
    .click(screen.getByRole("button", { name: "Extract a JSON Key" }));

  expect(useExtractJsonKeyStore.getState().openExtractJsonKey).toBe(true);
  expect(useColumnFromPathStore.getState().target).toBeNull();
});
