import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { logger } from "src/utils/logger";
import { render, screen } from "src/utils/test-utils";

const Crash = vi.hoisted(() => () => {
  throw new Error("agent has no snapshot");
});
vi.mock("src/sections/agents/AgentDetailsView", () => ({ default: Crash }));
vi.mock("src/sections/agents/CreateNewAgentDefinitionView", () => ({
  default: Crash,
}));

beforeEach(() => {
  vi.spyOn(console, "error").mockImplementation(() => {});
  vi.spyOn(logger, "error").mockImplementation(() => {});
});
afterEach(() => {
  vi.restoreAllMocks();
});

it.each(["AgentDetails", "CreateNewAgentDefinition"])(
  "%s keeps its own crash on the page",
  async (page) => {
    const pages = {
      AgentDetails: () =>
        import("src/pages/dashboard/agent-definitions/AgentDetails"),
      CreateNewAgentDefinition: () =>
        import(
          "src/pages/dashboard/agent-definitions/CreateNewAgentDefinition"
        ),
    };
    const { default: Page } = await pages[page]();

    render(<Page />);

    expect(
      screen.getByText("This page couldn't be displayed"),
    ).toBeInTheDocument();
    expect(logger.error).toHaveBeenCalledTimes(1);
  },
);
