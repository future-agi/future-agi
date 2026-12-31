import React from "react";
import PropTypes from "prop-types";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { expect, it, vi } from "vitest";
import useIterateDock from "../useIterateDock";
import { useIterateStore } from "../iterateStore";

const h = vi.hoisted(() => ({ runs: [], read: null }));
vi.mock("src/api/develop/r2", async (original) => ({
  ...(await original()),
  useRunConfigs: () => ({ data: { results: h.runs }, isLoading: false }),
  useMatrix: ({ runIds }) => {
    h.read = runIds;
    return { data: undefined, isLoading: true };
  },
}));
vi.mock("../useIterateSession", () => ({ default: () => true }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/api/model/model", async (original) => ({
  ...(await original()),
  modelCatalogQuery: () => ({
    queryKey: ["models"],
    queryFn: async () => ({ results: [] }),
  }),
}));

const wrapper = ({ children }) => (
  <QueryClientProvider client={new QueryClient()}>
    <MemoryRouter>{children}</MemoryRouter>
  </QueryClientProvider>
);
wrapper.propTypes = { children: PropTypes.node };

const readFor = (group) => {
  h.runs = [
    {
      run_id: "base",
      label: "#4",
      task_kind: "prompt",
      comparison_group: "all-rows",
    },
    {
      run_id: "part",
      label: "#3",
      task_kind: "prompt",
      comparison_group: group,
    },
  ];
  useIterateStore.setState({
    opened: true,
    runId: "part",
    drafts: {},
    entry: null,
  });
  renderHook(
    () =>
      useIterateDock({
        datasetId: "d",
        runIds: ["base", "part"],
        baselineId: "base",
      }),
    { wrapper },
  );
  return h.read;
};

it("counts the rows of a run the page's baseline can't be read with", () => {
  expect(readFor("all-rows")).toEqual(["base", "part"]);
  expect(readFor("one-row")).toEqual(["part"]);
});
