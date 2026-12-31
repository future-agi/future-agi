// The picker with the report this server sends (GET /api/capabilities/
// `experiment_run_sources`, model_hub/services/experiment_run_sources.py): the
// sources it runs can be picked, the Voice agent keeps the server's reason.
import React from "react";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import SourcePicker from "../SourcePicker";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const WORKSPACE = "00000000-0000-4000-8000-000000000001";
const YES = { available: true, reason: null };
const NO_CALLS =
  "This server has no worker that places one call per dataset row, so a voice agent can't run in an experiment. Run it from Simulate instead.";
const report = {
  workspace_id: WORKSPACE,
  sources: {
    prompt: YES,
    http: YES,
    a2a: YES,
    mcp_tool: YES,
    traces: YES,
    agent: YES,
    voice: { available: false, reason: NO_CALLS },
  },
};

let onAddCard;
const open = () => {
  window.history.replaceState({}, "", "/dashboard/develop/ds-1");
  onAddCard = vi.fn();
  render(
    <SourcePicker
      dataset={{ id: "ds-1", name: "Tickets" }}
      datasetKind="rows"
      onAddCard={onAddCard}
      onAddR4={vi.fn()}
    />,
  );
};

beforeEach(() => {
  setLaunchOverrideForTest({ launch: true, experimentsBasic: true });
  axios.defaults.headers.common["X-Workspace-Id"] = WORKSPACE;
  vi.spyOn(axios, "get").mockImplementation(async (url) => {
    expect(String(url)).toContain("capabilities");
    return { data: { features: {}, experiment_run_sources: report } };
  });
});
afterEach(() => {
  cleanup();
  delete axios.defaults.headers.common["X-Workspace-Id"];
  axios.get.mockRestore();
  setLaunchOverrideForTest(null);
});

describe("Already running, as this server reports it", () => {
  it.each([
    ["http", "http"],
    ["a2a", "a2a"],
    ["mcp_tool", "mcp_tool"],
    ["traces", "traces"],
    ["upload", "external"],
  ])("%s can be picked, and adds its run card", async (entry, type) => {
    open();
    const card = screen.getByTestId("source-card-running");
    await waitFor(() => expect(card).not.toHaveAttribute("aria-disabled"));
    fireEvent.click(card);
    const tile = await screen.findByTestId(`catalog-tile-${entry}`);
    await waitFor(() => expect(tile).not.toHaveAttribute("aria-disabled"));
    fireEvent.click(tile);
    expect(onAddCard).toHaveBeenCalledWith(type);
  });

  it("the Voice agent stays greyed, with the reason", async () => {
    open();
    const card = screen.getByTestId("source-card-voice");
    await waitFor(() => expect(card).toHaveTextContent(NO_CALLS));
    expect(card).toHaveAttribute("aria-disabled", "true");
    fireEvent.click(card);
    expect(onAddCard).not.toHaveBeenCalled();
  });
});
