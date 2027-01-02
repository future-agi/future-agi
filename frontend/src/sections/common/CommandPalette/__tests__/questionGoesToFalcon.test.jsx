// Enter takes the first line of the palette: for a question that is Falcon, for
// the name of a term it is the glossary.
import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { beforeEach, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";
import CommandPalette from "../CommandPalette";

vi.mock("src/utils/axios", () => ({ default: {}, endpoints: {} }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/components/settings", () => ({
  useSettingsContext: () => ({ onUpdate: vi.fn() }),
}));
vi.mock("src/hooks/useCapabilities", () => ({
  useFeatureAllowed: () => ({ allowed: true }),
}));
vi.mock("../providers", () => ({
  datasetIdOfPath: () => null,
  useDatasetCommands: () => [],
  useDatasetKind: () => null,
  useGlobalCommands: () => [],
  useRowCommands: () => [],
  useRunCommands: () => ({ commands: [], status: "disabled" }),
}));

beforeEach(() => {
  Element.prototype.scrollIntoView = vi.fn();
  useShortcutStore.getState().setPaletteOpen(true);
  render(
    <ThemeProvider
      theme={createTheme({ palette: palette("light"), typography })}
    >
      <MemoryRouter initialEntries={["/dashboard/evaluations"]}>
        <CommandPalette />
      </MemoryRouter>
    </ThemeProvider>,
  );
});

it.each([
  ["Why column is empty in my last run?", /^Ask Falcon/],
  ["Why col", /Why column/],
  ["what does baseline mean?", /Baseline/],
])("%s", async (text, first) => {
  fireEvent.change(screen.getByRole("combobox", { name: "Command" }), {
    target: { value: text },
  });
  const lines = await screen.findAllByRole("option");
  expect(lines.length).toBeGreaterThan(1);
  expect(lines[0]).toHaveTextContent(first);
  expect(lines.some((line) => /Ask Falcon/.test(line.textContent))).toBe(true);
});
