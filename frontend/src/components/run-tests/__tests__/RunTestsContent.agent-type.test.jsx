import { screen } from "@testing-library/react";
import { expect, it } from "vitest";
import {
  checkAgentTypeFilter,
  checkSearchClear,
  renderList,
} from "src/components/scenarios/__tests__/checkAgentTypeFilter";
import RunTestsContent from "../RunTestsContent";

const noResultsTitle = "No simulations match your search or filters";

// The Run Simulation page passes no simulationType, so every source is listed.
it("filters every simulation by agent type from the first page and clears a type with no matches", async () => {
  await checkAgentTypeFilter(<RunTestsContent />, "/simulate/run-tests/", {
    extraParams: { summary: true },
    noResultsTitle,
  });
});

it("filters agent simulations by agent type from the first page and clears a type with no matches", async () => {
  await checkAgentTypeFilter(
    <RunTestsContent simulationType="agent_definition" />,
    "/simulate/run-tests/",
    {
      extraParams: { simulation_type: "agent_definition", summary: true },
      noResultsTitle,
    },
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

it("clears a prompt simulation search with no matches and lists every simulation again", async () => {
  await checkSearchClear(
    <RunTestsContent simulationType="prompt" />,
    "/simulate/run-tests/",
    {
      extraParams: { simulation_type: "prompt", summary: true },
      noResultsTitle,
    },
  );
});
