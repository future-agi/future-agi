/* eslint-disable react/prop-types */
import React from "react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import RunConnectionStrip from "../RunConnectionStrip";
import ConnectionPill from "../ConnectionPill";
import { tryLineText } from "../connectCopy";

vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));

const machine = {
  id: "machine-one",
  name: "alice@laptop",
  status: "online",
  owner: { id: "owner", name: "Alice" },
  may_use: true,
  agents: [],
};
const activity = {
  run_id: "run-one",
  state: "running",
  run_label: "#1",
  machine,
  slots: 2,
  total: 3,
  done: 1,
  left: 2,
  running: 0,
  failed: 0,
  lines: [],
  slot_rows: [],
  sha: "abc1234",
  cooperative: true,
};
let client;
let state;
const wrapper = ({ children }) => (
  <QueryClientProvider client={client}>
    <MemoryRouter>{children}</MemoryRouter>
  </QueryClientProvider>
);

beforeEach(() => {
  state = "running";
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  setLaunchOverrideForTest({
    launch: true,
    experimentsBasic: true,
    madeReal: ["runners.connect"],
  });
  vi.spyOn(axios, "get").mockImplementation(async (url) => ({
    data: {
      status: true,
      result: String(url).includes("/machines/")
        ? { results: [machine] }
        : { ...activity, state },
    },
  }));
  vi.spyOn(axios, "post").mockImplementation(async (_url, body) => {
    state = body.action === "stop" ? "stopped" : "running";
    return { data: { status: true, result: { ...activity, state } } };
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  vi.restoreAllMocks();
  setLaunchOverrideForTest(null);
});

it("describes completed execution without inventing an evaluator verdict", () => {
  expect(
    tryLineText({
      row_label: "Example",
      trial: 1,
      status: "completed",
      passed: null,
      code_sha: "abc1234",
    }),
  ).toBe("Example · try 1 · completed · abc1234");
});

it("the directly mounted pill reads registered machines in a real build", async () => {
  render(<ConnectionPill machineId="machine-one" />, { wrapper });
  expect(await screen.findByText("alice@laptop")).toBeTruthy();
  expect(axios.get).toHaveBeenCalledWith("/model-hub/r4/connect/machines/");
});

it("the strip reads activity and posts stop and resume to its run", async () => {
  render(
    <RunConnectionStrip
      keys={false}
      run={{ id: "run-one", config: { execution: { mode: "local" } } }}
    />,
    { wrapper },
  );
  fireEvent.click(await screen.findByRole("button", { name: "Stop" }));
  expect(screen.getByText("Stop #1 on alice@laptop?")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Stop run" }));
  await waitFor(() =>
    expect(axios.post).toHaveBeenCalledWith(
      "/model-hub/r4/runs/run-one/control/",
      { action: "stop" },
    ),
  );
  fireEvent.click(
    await screen.findByRole("button", { name: "Resume · 2 left" }),
  );
  await waitFor(() =>
    expect(axios.post).toHaveBeenCalledWith(
      "/model-hub/r4/runs/run-one/control/",
      { action: "resume" },
    ),
  );
  expect(await screen.findByRole("button", { name: "Stop" })).toBeTruthy();
});

it("finds a machine after the first bounded page", async () => {
  axios.get.mockResolvedValueOnce({
    data: {
      result: {
        results: [],
        offset: 0,
        limit: 50,
        has_more: true,
      },
    },
  });
  render(<ConnectionPill machineId="machine-one" />, { wrapper });
  expect(await screen.findByText("alice@laptop")).toBeTruthy();
  expect(axios.get).toHaveBeenCalledWith("/model-hub/r4/connect/machines/", {
    params: { limit: 100, offset: 50 },
  });
});

it("shows a waiting run without offering execution controls", async () => {
  state = "waiting";
  render(
    <RunConnectionStrip
      keys={false}
      run={{ id: "run-one", config: { execution: { mode: "local" } } }}
    />,
    { wrapper },
  );
  expect(
    await screen.findByText("Waiting for alice@laptop · 1/3"),
  ).toBeTruthy();
  expect(
    screen.queryByRole("button", { name: "Stop", exact: true }),
  ).toBeNull();
  expect(screen.queryByRole("button", { name: /Resume/ })).toBeNull();
});

it("pages finished tries without hiding the oldest record", async () => {
  const lines = Array.from({ length: 51 }, (_, i) => ({
    row_id: `row-${i}`,
    row_label: `Example ${i}`,
    trial: 1,
    at: "2026-01-01T00:00:00Z",
    status: "completed",
    code_sha: "abc1234",
  }));
  axios.get.mockImplementation(async (_url, options) => {
    const offset = options?.params?.offset ?? 0;
    return {
      data: {
        result: {
          ...activity,
          lines: lines.slice(offset, offset + 50),
          count: 51,
          limit: 50,
          offset,
          has_more: offset === 0,
        },
      },
    };
  });
  render(
    <RunConnectionStrip
      keys={false}
      run={{ id: "run-one", config: { execution: { mode: "local" } } }}
    />,
    { wrapper },
  );
  const details = await screen.findByRole("button", { name: "Details" });
  if (details.getAttribute("aria-expanded") === "false")
    fireEvent.click(details);
  expect(await screen.findByText("1–50 of 51 finished tries")).toBeTruthy();
  fireEvent.click(screen.getByRole("button", { name: "Older tries" }));
  expect(
    await screen.findByText("Example 50 · try 1 · completed · abc1234"),
  ).toBeTruthy();
  expect(screen.getByText("51–51 of 51 finished tries")).toBeTruthy();
  expect(
    screen.queryByText("Example 0 · try 1 · completed · abc1234"),
  ).toBeNull();
  expect(screen.getByRole("button", { name: "Older tries" }).disabled).toBe(
    true,
  );
  expect(axios.get).toHaveBeenCalledWith(
    "/model-hub/r4/runs/run-one/activity/",
    {
      params: { limit: 50, offset: 50 },
    },
  );
  fireEvent.click(screen.getByRole("button", { name: "Newer tries" }));
  expect(await screen.findByText("1–50 of 51 finished tries")).toBeTruthy();
});

it("shows a retry instead of controls when activity cannot be read", async () => {
  axios.get.mockRejectedValueOnce(new Error("Not found"));
  render(
    <RunConnectionStrip
      keys={false}
      run={{ id: "run-one", config: { execution: { mode: "local" } } }}
    />,
    { wrapper },
  );
  expect(await screen.findByText("Could not read run activity")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "Stop" })).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  expect(await screen.findByRole("button", { name: "Stop" })).toBeTruthy();
});
