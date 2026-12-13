import React from "react";
import { describe, it, expect, beforeEach, afterEach } from "vitest";
import { render, fireEvent, cleanup } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import CommandPalette from "../CommandPalette";
import GlobalKeyboard from "src/sections/common/ux/GlobalKeyboard";
import { useShortcutStore } from "src/sections/common/ux/useShortcuts";
import { AuthContext } from "src/auth/context/jwt/auth-context";

const theme = createTheme();

function renderShortcutsHarness(children) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={theme}>
      <AuthContext.Provider value={{ user: { id: "u-test", organization: { id: "org-test" } } }}>
        <MemoryRouter initialEntries={["/dashboard/develop"]}>
          <GlobalKeyboard />
          <CommandPalette host="app" />
          {children}
        </MemoryRouter>
      </AuthContext.Provider>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

describe("Global Cmd/Ctrl+K and ? shortcut wiring", () => {
  beforeEach(() => {
    useShortcutStore.setState({
      stack: [],
      paletteOpen: false,
      sheet: { open: false, surface: "global", tab: undefined, query: "" },
    });
  });

  afterEach(() => {
    cleanup();
  });

  it("opens and toggles CommandPalette on Cmd+K and Ctrl+K", () => {
    renderShortcutsHarness(<button type="button">Outside</button>);
    expect(useShortcutStore.getState().paletteOpen).toBe(false);

    fireEvent.keyDown(window, { key: "k", metaKey: true });
    expect(useShortcutStore.getState().paletteOpen).toBe(true);

    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    expect(useShortcutStore.getState().paletteOpen).toBe(false);

    document.activeElement?.blur?.();
    document.body.focus();
    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    expect(useShortcutStore.getState().paletteOpen).toBe(true);
  });

  it("ignores plain Cmd/Ctrl+K when focus is in input, textarea, or contenteditable", () => {
    const { getByTestId } = renderShortcutsHarness(
      <div>
        <input data-testid="text-input" type="text" />
        <textarea data-testid="text-area" />
        <div data-testid="editable" contentEditable suppressContentEditableWarning />
      </div>,
    );

    const input = getByTestId("text-input");
    input.focus();
    fireEvent.keyDown(input, { key: "k", metaKey: true });
    expect(useShortcutStore.getState().paletteOpen).toBe(false);

    const textarea = getByTestId("text-area");
    textarea.focus();
    fireEvent.keyDown(textarea, { key: "k", ctrlKey: true });
    expect(useShortcutStore.getState().paletteOpen).toBe(false);

    const editable = getByTestId("editable");
    Object.defineProperty(editable, "isContentEditable", { value: true, configurable: true });
    editable.focus();
    fireEvent.keyDown(editable, { key: "k", metaKey: true });
    expect(useShortcutStore.getState().paletteOpen).toBe(false);
  });

  it("opens ShortcutSheet on ? and ignores ? inside text inputs/textareas/contenteditable", () => {
    const { getByTestId } = renderShortcutsHarness(
      <div>
        <input data-testid="text-input" type="text" />
        <textarea data-testid="text-area" />
        <div data-testid="editable" contentEditable suppressContentEditableWarning />
      </div>,
    );

    const input = getByTestId("text-input");
    input.focus();
    fireEvent.keyDown(input, { key: "?" });
    expect(useShortcutStore.getState().sheet.open).toBe(false);

    const textarea = getByTestId("text-area");
    textarea.focus();
    fireEvent.keyDown(textarea, { key: "?" });
    expect(useShortcutStore.getState().sheet.open).toBe(false);

    const editable = getByTestId("editable");
    Object.defineProperty(editable, "isContentEditable", { value: true, configurable: true });
    editable.focus();
    fireEvent.keyDown(editable, { key: "?" });
    expect(useShortcutStore.getState().sheet.open).toBe(false);

    editable.blur();
    document.body.focus();
    fireEvent.keyDown(window, { key: "?" });
    expect(useShortcutStore.getState().sheet.open).toBe(true);
  });
});
