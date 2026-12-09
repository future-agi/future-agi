import { screen } from "@testing-library/react";
import { expect, it } from "vitest";
import {
  checkAgentTypeFilter,
  renderList,
} from "src/components/scenarios/__tests__/checkAgentTypeFilter";
import RunTestsContent from "../RunTestsContent";

it("returns to the first simulation page and clears an empty type filter", async () => {
  await checkAgentTypeFilter(
    <RunTestsContent simulationType="agent_definition" />,
    "/simulate/run-tests/",
    { simulation_type: "agent_definition", summary: true },
  );
});

it("offers no type filter on prompt simulations, which are all Chat", async () => {
  const adapter = renderList(
    <RunTestsContent simulationType="prompt" />,
    "/simulate/run-tests/",
  );

  await screen.findByText("1–25 of 26");
  expect(adapter.mock.lastCall[0].params).toStrictEqual({
    page: 1,
    limit: 25,
    search: "",
    simulation_type: "prompt",
    summary: true,
  });
  expect(screen.getByPlaceholderText("Search")).toBeInTheDocument();
  expect(screen.queryByRole("combobox", { name: "Agent type" })).toBeNull();
});
