import { expect, it } from "vitest";
import { agentDefinitionSections } from "../helper";

it("names each section with an id that can be looked up as written", () => {
  expect(agentDefinitionSections.map(({ id }) => id)).toEqual([
    "basic-info",
    "configuration",
    "behavior-config",
  ]);
});
