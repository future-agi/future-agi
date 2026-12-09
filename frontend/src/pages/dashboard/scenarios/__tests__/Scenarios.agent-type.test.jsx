import { it, vi } from "vitest";
import { checkAgentTypeFilter } from "src/components/scenarios/__tests__/checkAgentTypeFilter";
import Scenarios from "../Scenarios";

vi.mock("src/components/scenarios/DeleteScenarioDialog", () => ({
  default: () => null,
}));
vi.mock("src/components/scenarios/EditScenarioDialog", () => ({
  default: () => null,
}));

it("returns to the first scenario page and clears an empty type filter", async () => {
  await checkAgentTypeFilter(<Scenarios />, "/simulate/scenarios/");
});
