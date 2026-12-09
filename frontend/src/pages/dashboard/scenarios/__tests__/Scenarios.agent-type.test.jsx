import { it, vi } from "vitest";
import {
  checkAgentTypeFilter,
  checkSearchClear,
} from "src/components/scenarios/__tests__/checkAgentTypeFilter";
import Scenarios from "../Scenarios";

const noResultsTitle = "No scenarios match your search or filters";

vi.mock("src/components/scenarios/DeleteScenarioDialog", () => ({
  default: () => null,
}));
vi.mock("src/components/scenarios/EditScenarioDialog", () => ({
  default: () => null,
}));

it("filters scenarios by agent type from the first page and clears a type with no matches", async () => {
  await checkAgentTypeFilter(<Scenarios />, "/simulate/scenarios/", {
    noResultsTitle,
  });
});

it("clears a scenario search with no matches and lists every scenario again", async () => {
  await checkSearchClear(<Scenarios />, "/simulate/scenarios/", {
    noResultsTitle,
  });
});
