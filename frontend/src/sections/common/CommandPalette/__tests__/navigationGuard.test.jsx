/* eslint-disable react/prop-types */
// Going somewhere from the command palette asks the open draft first: the
// same "keep editing or discard" choice as the drawer's own close button.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";
import CommandPalette from "../CommandPalette";
import { useCommandStore } from "../commandRegistry";
import { guardedNavigate, registerNavigationGuard } from "../navigationGuard";

const falcon = vi.hoisted(() => ({ allowed: true }));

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
  useFeatureAllowed: () => ({ allowed: falcon.allowed }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({
    isReady: true,
    currentOrganizationId: "org-a",
    orgLevel: 8,
  }),
}));
vi.mock("src/components/scrollbar", () => ({
  default: ({ children }) => <div>{children}</div>,
}));
vi.mock("src/layouts/dashboard/config-navigation", () => ({
  useNavData: () => [
    {
      subheader: "OBSERVE",
      items: [{ title: "Tracing", path: "/dashboard/observe" }],
    },
  ],
}));

function LocationProbe() {
  const location = useLocation();
  return (
    <output data-testid="location">
      {location.pathname}
      {location.search}
    </output>
  );
}

function renderAt(path) {
  return render(
    <ThemeProvider
      theme={createTheme({ palette: palette("light"), typography })}
    >
      <MemoryRouter initialEntries={[path]}>
        <CommandPalette />
        <LocationProbe />
      </MemoryRouter>
    </ThemeProvider>,
  );
}

const offs = [];
const guard = (over = {}) => {
  const g = { isDirty: () => true, confirmLeave: vi.fn(), ...over };
  offs.push(registerNavigationGuard(g));
  return g;
};

async function chooseTracing() {
  fireEvent.keyDown(document.body, { key: "k", metaKey: true });
  const dialog = await screen.findByRole("dialog", { name: "Command palette" });
  const input = within(dialog).getByRole("combobox", { name: "Command" });
  fireEvent.change(input, { target: { value: "tracing" } });
  fireEvent.keyDown(input, { key: "Enter" });
}

beforeEach(() => {
  falcon.allowed = true;
  useCommandStore.setState({ sources: {} });
  useShortcutStore.getState().setPaletteOpen(false);
  window.localStorage.clear();
});

afterEach(() => {
  offs.splice(0).forEach((off) => off());
  cleanup();
  useCommandStore.setState({ sources: {} });
  useShortcutStore.getState().setPaletteOpen(false);
});

describe("guardedNavigate", () => {
  it("navigates straight away with no guard, or a guard holding nothing", () => {
    const navigate = vi.fn();
    guardedNavigate(navigate)("/a", { replace: true });
    expect(navigate).toHaveBeenCalledWith("/a", { replace: true });
    guard({ isDirty: () => false });
    guardedNavigate(navigate)("/b");
    expect(navigate).toHaveBeenLastCalledWith("/b", undefined);
  });

  it("holds the navigation while a guard holds a draft, and runs it once the guard lets go", () => {
    const navigate = vi.fn();
    const g = guard();
    guardedNavigate(navigate)("/a");
    expect(navigate).not.toHaveBeenCalled();
    expect(g.confirmLeave).toHaveBeenCalledTimes(1);
    g.confirmLeave.mock.calls[0][0]();
    expect(navigate).toHaveBeenCalledWith("/a", undefined);
  });

  it("stops asking once the guard is removed", () => {
    const navigate = vi.fn();
    const off = registerNavigationGuard({
      isDirty: () => true,
      confirmLeave: vi.fn(),
    });
    off();
    guardedNavigate(navigate)("/a");
    expect(navigate).toHaveBeenCalledTimes(1);
  });
});

describe("the palette with a draft open", () => {
  it("asks the draft before it goes to another page, and goes once the draft is let go", async () => {
    const g = guard();
    renderAt("/dashboard/develop/ds-1");
    await chooseTracing();
    await waitFor(() => expect(g.confirmLeave).toHaveBeenCalledTimes(1));
    expect(screen.getByTestId("location")).toHaveTextContent(
      "/dashboard/develop/ds-1",
    );
    g.confirmLeave.mock.calls[0][0]();
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/observe",
      ),
    );
  });

  it("goes straight there with nothing to lose", async () => {
    guard({ isDirty: () => false });
    renderAt("/dashboard/develop/ds-1");
    await chooseTracing();
    await waitFor(() =>
      expect(screen.getByTestId("location")).toHaveTextContent(
        "/dashboard/observe",
      ),
    );
  });
});
