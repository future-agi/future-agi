/* eslint-disable react/prop-types */
// The Voice agent card lists the workspace's voice agents and voice
// scenarios from Simulate's own lists, saves the picked ones on the card,
// and says what is missing the way every run card does.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  within,
} from "@testing-library/react";

const lists = vi.hoisted(() => ({ agentParams: null, scenarioArgs: null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/hooks/use-debounce", () => ({ useDebounce: (v) => v }));
vi.mock("src/api/develop/r4", () => ({
  useAgentDefinitions: (params) => {
    lists.agentParams = params;
    return {
      isLoading: false,
      data: { results: [{ id: "ag-1", agent_name: "Support line" }] },
    };
  },
}));
vi.mock("src/api/scenarios/scenarios", () => ({
  useGetScenarioList: (search, opts) => {
    lists.scenarioArgs = [search, opts];
    return {
      isLoading: false,
      data: {
        pages: [{ data: { results: [{ id: "sc-1", name: "Refunds" }] } }],
      },
    };
  },
}));
vi.mock("../RunCardShell", () => ({
  default: ({ title, error, children }) => (
    <section>
      <h3>{title}</h3>
      {error ? <p data-testid="card-error">{error}</p> : null}
      {children}
    </section>
  ),
}));
vi.mock("../cardWatch-g2", () => ({
  useCardValue: (control, _prefix, key) => control?.[key],
}));

const { default: VoiceRunForm } = await import("../VoiceRunForm");

afterEach(cleanup);

const mount = (voice = {}, props = {}) => {
  const setValue = vi.fn();
  render(
    <VoiceRunForm
      control={{ voice, runName: "" }}
      setValue={setValue}
      fieldPrefix="promptConfig.0"
      {...props}
    />,
  );
  return setValue;
};

const pick = (testId, name) => {
  const input = screen.getByTestId(testId);
  fireEvent.mouseDown(input);
  fireEvent.keyDown(input, { key: "ArrowDown" });
  fireEvent.click(within(screen.getByRole("listbox")).getByText(name));
};

describe("Voice agent card", () => {
  it("lists voice agents and voice scenarios", () => {
    mount();
    expect(lists.agentParams).toMatchObject({ agent_type: "voice" });
    expect(lists.scenarioArgs[1]).toMatchObject({ simulationType: "voice" });
    expect(screen.getByText(/one real simulated call/i)).toBeTruthy();
  });

  it("saves the picked agent and names the run after it", () => {
    const setValue = mount();
    pick("voice-agent", "Support line");
    expect(setValue).toHaveBeenCalledWith(
      "promptConfig.0.voice",
      expect.objectContaining({
        agent_definition_id: "ag-1",
        agent_name: "Support line",
      }),
      { shouldDirty: true },
    );
    expect(setValue).toHaveBeenCalledWith(
      "promptConfig.0.name",
      "Support line",
      { shouldDirty: true },
    );
  });

  it("saves the picked scenario", () => {
    const setValue = mount({ agent_definition_id: "ag-1" });
    pick("voice-scenario", "Refunds");
    expect(setValue).toHaveBeenCalledWith(
      "promptConfig.0.voice",
      expect.objectContaining({
        scenario_id: "sc-1",
        scenario_name: "Refunds",
      }),
      { shouldDirty: true },
    );
  });

  it("says what is missing once errors show", () => {
    mount({}, { showErrors: true });
    expect(screen.getByTestId("card-error")).toHaveTextContent(
      "Pick the voice agent to call. Pick the scenario the simulated callers follow",
    );
  });

  it("shows no error when the agent and scenario are picked", () => {
    mount(
      {
        agent_definition_id: "ag-1",
        agent_name: "Support line",
        scenario_id: "sc-1",
        scenario_name: "Refunds",
      },
      { showErrors: true },
    );
    expect(screen.queryByTestId("card-error")).toBeNull();
    expect(screen.getByRole("heading")).toHaveTextContent("Support line");
  });
});
