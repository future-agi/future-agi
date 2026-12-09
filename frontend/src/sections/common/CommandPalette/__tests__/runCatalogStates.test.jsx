import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import axios, { endpoints } from "src/utils/axios";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";
import { datasetRunsKey } from "src/api/develop/runs";
import CommandPalette from "../CommandPalette";
import { useCommandStore } from "../commandRegistry";

const visibility = vi.hoisted(() => ({ runs: true }));
// Exercise the real run provider, API hook and query lifecycle in the palette.
// Only unrelated resource reads and the HTTP transport are replaced.
vi.mock("../providers", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetCommands: () => [],
  useDatasetKind: () => null,
  useRowCommands: () => [],
}));
vi.mock("src/utils/axios", async (importOriginal) => {
  const original = await importOriginal();
  return { ...original, default: { ...original.default, get: vi.fn() } };
});
vi.mock("src/launch/launchSwitch", async (importOriginal) => {
  const original = await importOriginal();
  return {
    ...original,
    isSurfaceShown: (id) =>
      id === "palette.runs" ? visibility.runs : original.isSurfaceShown(id),
  };
});
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({ onUpdate: vi.fn() }),
}));
vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({ allowed: true }),
}));

const datasetId = "d5000000-0000-4000-8000-000000000001";
const runId = "a5000000-0000-4000-8000-000000000001";
const experimentId = "e5000000-0000-4000-8000-000000000001";
const record = {
  run_id: runId,
  experiment_id: null,
  name: "Recorded SDK",
  label: "#7",
};
const envelope = (results) => ({
  data: {
    status: true,
    result: {
      count: results.length,
      offset: 0,
      has_more: false,
      next: null,
      results,
    },
  },
});
const deferred = () => {
  let resolve;
  const promise = new Promise((done) => {
    resolve = done;
  });
  return { promise, resolve };
};
let client;

function LocationProbe() {
  const location = useLocation();
  return (
    <output data-testid="location">
      {location.pathname}
      {location.search}
    </output>
  );
}

function renderPalette(path = `/dashboard/develop/${datasetId}`) {
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, refetchOnWindowFocus: false } },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider
        theme={createTheme({ palette: palette("light"), typography })}
      >
        <MemoryRouter initialEntries={[path]}>
          <CommandPalette />
          <LocationProbe />
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

async function openPalette() {
  fireEvent.keyDown(document.body, { key: "p", ctrlKey: true, shiftKey: true });
  return screen.findByRole("combobox", { name: "Command" });
}
const search = (input, value) => fireEvent.change(input, { target: { value } });
const runFeedback = () => within(screen.getByRole("region", { name: "Runs" }));
const runOptions = () =>
  screen.getByRole("listbox").querySelectorAll('[data-command^="run."]');
const assertNotEmptyFeedback = (query) => {
  expect(screen.queryByText("No runs yet for this dataset.")).toBeNull();
  expect(screen.queryByText(`No matches for “${query}”`)).toBeNull();
  expect(screen.queryByRole("option", { name: /^Ask Falcon: / })).toBeNull();
};

beforeEach(() => {
  visibility.runs = true;
  useCommandStore.setState({ sources: {} });
  useShortcutStore.getState().setPaletteOpen(false);
  window.localStorage.clear();
  axios.get.mockReset().mockResolvedValue(envelope([record]));
});
afterEach(() => {
  cleanup();
  client?.clear();
  useCommandStore.setState({ sources: {} });
  useShortcutStore.getState().setPaletteOpen(false);
  window.localStorage.clear();
});

describe("run catalog feedback in the command palette", () => {
  it("announces a pending read instead of an empty search or Falcon fallback", async () => {
    const pending = deferred();
    axios.get.mockReturnValue(pending.promise);
    renderPalette();
    const input = await openPalette();
    search(input, "zzqq missing run");
    await waitFor(() =>
      expect(runFeedback().getByRole("status").textContent).toBe(
        "Loading runs…",
      ),
    );
    expect(runOptions()).toHaveLength(0);
    assertNotEmptyFeedback("zzqq missing run");
    await act(async () => pending.resolve(envelope([record])));
    await waitFor(() =>
      expect(runFeedback().getByRole("status").textContent).toBe(
        "No runs match “zzqq missing run”.",
      ),
    );
  });

  it("selects the loaded run after moving down during the initial read", async () => {
    const user = userEvent.setup();
    const pending = deferred();
    axios.get.mockReturnValue(pending.promise);
    renderPalette();
    const input = await openPalette();
    search(input, record.name);
    await waitFor(() =>
      expect(runFeedback().getByRole("status").textContent).toBe(
        "Loading runs…",
      ),
    );
    expect(screen.queryAllByRole("option")).toHaveLength(0);
    expect(input).toHaveFocus();
    await user.keyboard("{ArrowDown}");
    expect(input).not.toHaveAttribute("aria-activedescendant");
    await act(async () => pending.resolve(envelope([record])));
    const option = await screen.findByRole("option", {
      name: /^#7 Recorded SDK/,
    });
    expect(option).toHaveAttribute("data-command", `run.${runId}`);
    expect(runOptions()).toHaveLength(1);
    expect(input).toHaveValue(record.name);
    expect(input).toHaveFocus();
    expect(option).toHaveAttribute("aria-selected", "true");
    expect(input).toHaveAttribute("aria-activedescendant", "fa-cmd-0");
    await user.keyboard("{Enter}");
    await waitFor(() =>
      expect(screen.getByTestId("location").textContent).toBe(
        `/dashboard/develop/${datasetId}?tab=experiments&run=${runId}`,
      ),
    );
  });

  it("restores focus and selection after moving down during retry", async () => {
    const user = userEvent.setup();
    const retry = deferred();
    axios.get
      .mockRejectedValueOnce(new Error("Unavailable"))
      .mockReturnValueOnce(retry.promise);
    renderPalette();
    const input = await openPalette();
    search(input, record.name);
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /^Couldn't load runs\. Try again\.$/,
    );
    expect(runOptions()).toHaveLength(0);
    assertNotEmptyFeedback(record.name);
    expect(axios.get).toHaveBeenCalledTimes(1);
    expect(input).toHaveFocus();
    await user.tab();
    expect(screen.getByRole("button", { name: "Retry runs" })).toHaveFocus();
    await user.keyboard("{Enter}");
    expect(input).toHaveFocus();
    await waitFor(() =>
      expect(runFeedback().getByRole("status").textContent).toBe(
        "Loading runs…",
      ),
    );
    expect(input).toHaveValue(record.name);
    expect(screen.queryByRole("button", { name: "Retry runs" })).toBeNull();
    assertNotEmptyFeedback(record.name);
    expect(screen.queryAllByRole("option")).toHaveLength(0);
    await user.keyboard("{ArrowDown}");
    expect(input).not.toHaveAttribute("aria-activedescendant");
    await act(async () => retry.resolve(envelope([record])));
    const option = await screen.findByRole("option", {
      name: /^#7 Recorded SDK/,
    });
    expect(option).toHaveAttribute("data-command", `run.${runId}`);
    expect(runOptions()).toHaveLength(1);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(screen.queryByRole("region", { name: "Runs" })).toBeNull();
    expect(axios.get).toHaveBeenCalledTimes(2);
    for (const [url, options] of axios.get.mock.calls) {
      expect(url).toBe(endpoints.develop.datasetRuns.list(datasetId));
      expect(options.params).toEqual({ limit: 500, offset: 0 });
    }
    expect(input).toHaveValue(record.name);
    expect(input).toHaveFocus();
    expect(option).toHaveAttribute("aria-selected", "true");
    expect(input).toHaveAttribute("aria-activedescendant", "fa-cmd-0");
    await user.keyboard("{Enter}");
    await waitFor(() =>
      expect(screen.getByTestId("location").textContent).toBe(
        `/dashboard/develop/${datasetId}?tab=experiments&run=${runId}`,
      ),
    );
  });

  it("distinguishes a successful empty catalog before and after filtering", async () => {
    axios.get.mockResolvedValue(envelope([]));
    renderPalette();
    const input = await openPalette();
    await waitFor(() =>
      expect(runFeedback().getByRole("status")).toHaveTextContent(
        /^No runs yet for this dataset\.$/,
      ),
    );
    expect(input).toHaveValue("");
    expect(runOptions()).toHaveLength(0);
    search(input, "zzqq missing run");
    expect(runFeedback().getByRole("status")).toHaveTextContent(
      /^No runs yet for this dataset\.$/,
    );
    expect(runOptions()).toHaveLength(0);
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("does not present cached commands as current after a refresh fails", async () => {
    renderPalette();
    const input = await openPalette();
    search(input, record.name);
    await screen.findByRole("option", { name: /^#7 Recorded SDK/ });
    axios.get.mockRejectedValueOnce(new Error("Refresh unavailable"));
    await act(async () =>
      client.refetchQueries({ queryKey: datasetRunsKey(datasetId) }),
    );
    expect(await screen.findByRole("alert")).toHaveTextContent(
      /^Couldn't load runs\. Try again\.$/,
    );
    expect(runOptions()).toHaveLength(0);
    assertNotEmptyFeedback(record.name);
  });

  it("keeps other commands usable while the catalog fails", async () => {
    axios.get.mockRejectedValue(new Error("Unavailable"));
    renderPalette();
    await openPalette();
    await screen.findByRole("alert");
    expect(
      screen.getByRole("option", { name: /^Go to Datasets/ }),
    ).toBeVisible();
  });

  it.each([
    [
      "SDK",
      null,
      `/dashboard/develop/${datasetId}?tab=experiments&run=${runId}`,
    ],
    [
      "experiment",
      experimentId,
      `/dashboard/develop/experiment/${experimentId}/data`,
    ],
  ])(
    "opens the %s destination from the rendered command",
    async (_kind, id, href) => {
      axios.get.mockResolvedValue(envelope([{ ...record, experiment_id: id }]));
      renderPalette();
      const input = await openPalette();
      search(input, record.name);
      const option = await screen.findByRole("option", {
        name: /^#7 Recorded SDK/,
      });
      expect(option).toHaveAttribute("aria-selected", "true");
      fireEvent.keyDown(input, { key: "Enter" });
      await waitFor(() =>
        expect(screen.getByTestId("location").textContent).toBe(href),
      );
    },
  );

  it.each([
    ["no dataset", "/dashboard/develop", true],
    ["hidden runs", `/dashboard/develop/${datasetId}`, false],
  ])(
    "does not request or show run state with %s",
    async (_label, path, shown) => {
      visibility.runs = shown;
      renderPalette(path);
      const input = await openPalette();
      search(input, "zzqq missing run");
      expect(screen.queryByRole("region", { name: "Runs" })).toBeNull();
      expect(runOptions()).toHaveLength(0);
      expect(axios.get).toHaveBeenCalledTimes(0);
      expect(
        screen.getByRole("option", { name: /^Ask Falcon: / }),
      ).toBeVisible();
    },
  );

  it("does not request the catalog while the palette is closed", () => {
    renderPalette();
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(axios.get).toHaveBeenCalledTimes(0);
  });
});
