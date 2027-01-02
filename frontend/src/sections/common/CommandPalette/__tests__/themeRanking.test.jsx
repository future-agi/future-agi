import React from "react";
import { createTheme } from "@mui/material/styles";
import { QueryClient } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

import { paths } from "src/routes/paths";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";
import { CATALOG_QUERY_KEY } from "src/sections/gateway/connectors/hooks/connectorCatalogQueryKey";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import {
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
} from "src/utils/test-utils";
import CommandPalette from "../CommandPalette";
import { useCommandStore } from "../commandRegistry";

vi.mock("../providers", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetCommands: () => [],
  useDatasetKind: () => null,
  useRowCommands: () => [],
  useRunCommands: () => ({ commands: [], status: "disabled" }),
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({ onUpdate: vi.fn() }),
}));
vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({ allowed: true }),
}));

async function openPalette(mode) {
  const href = paths.dashboard.gateway.integrations;
  const catalog = {
    id: `go.gateway:${href}`,
    group: "Go to",
    label: "Go to Connectors",
    href,
  };
  useCommandStore.getState().register("rail", [catalog]);
  const queryClient = new QueryClient();
  queryClient.setQueryData(CATALOG_QUERY_KEY, {
    apps: [
      { id: "lightdash", name: "Lightdash" },
      { id: "launchdarkly", name: "LaunchDarkly" },
    ],
  });
  renderWithRouter(<CommandPalette />, {
    route: href,
    queryClient,
    theme: createTheme({ palette: palette(mode), typography }),
  });
  fireEvent.keyDown(document.body, { key: "k", ctrlKey: true });
  return screen.findByRole("combobox", { name: "Command" });
}

afterEach(() => {
  cleanup();
  useCommandStore.getState().unregister("rail");
  useShortcutStore.getState().setPaletteOpen(false);
});

describe("theme searches on Gateway Connectors", () => {
  it.each([
    ["light", "dark", "Lightdash"],
    ["dark", "light", "LaunchDarkly"],
  ])("ranks the %s mode toggle above apps", async (query, mode, app) => {
    const input = await openPalette(mode);
    fireEvent.change(input, { target: { value: query } });

    const [first] = screen.getAllByRole("option");
    expect(first).toHaveTextContent(`Switch to ${query} mode`);
    expect(first).toHaveAttribute("aria-selected", "true");
    expect(screen.getByText(`${app} in Connectors`)).toBeInTheDocument();
  });

  it("keeps connector search working for partial and full names", async () => {
    const input = await openPalette("dark");
    for (const value of ["ligh", "Lightdash"]) {
      fireEvent.change(input, { target: { value } });
      expect(screen.getByRole("option", { selected: true })).toHaveTextContent(
        "Lightdash in Connectors",
      );
    }
    expect(screen.queryByText("Switch to light mode")).not.toBeInTheDocument();
  });
});
