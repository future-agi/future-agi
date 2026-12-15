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
import { CAPABILITIES_QUERY_KEY } from "src/hooks/useCapabilities";
import FalconAIFab from "src/sections/falcon-ai/components/FalconAIFab";
import useFalconStore from "src/sections/falcon-ai/store/useFalconStore";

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

// FalconAIFab and the palette both listen for Cmd/Ctrl+K on window. Mount them
// in both orders, since the order decides which listener runs first.
function renderWithFalcon({ falconAllowed, falconFirst }) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  // The cache holds the API response; useCapabilities selects its `data`.
  queryClient.setQueryData(CAPABILITIES_QUERY_KEY, {
    data: { features: { falcon_ai: { allowed: falconAllowed } } },
  });
  const fab = <FalconAIFab key="fab" />;
  const palette = <CommandPalette key="palette" host="app" />;
  return render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={theme}>
        <AuthContext.Provider
          value={{ user: { id: "u-test", organization: { id: "org-test" } } }}
        >
          <MemoryRouter initialEntries={["/dashboard/develop"]}>
            {falconFirst ? [fab, palette] : [palette, fab]}
          </MemoryRouter>
        </AuthContext.Provider>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

describe.each([
  { order: "Falcon AI mounted first", falconFirst: true },
  { order: "the palette mounted first", falconFirst: false },
])("one owner for Cmd/Ctrl+K with $order", ({ falconFirst }) => {
  beforeEach(() => {
    useShortcutStore.setState({
      stack: [],
      paletteOpen: false,
      sheet: { open: false, surface: "global", tab: undefined, query: "" },
    });
    useFalconStore.setState({ isSidebarOpen: false });
  });

  afterEach(() => {
    cleanup();
  });

  it("opens Falcon AI and not the palette where Falcon is allowed", () => {
    renderWithFalcon({ falconAllowed: true, falconFirst });

    fireEvent.keyDown(window, { key: "k", metaKey: true });
    expect(useFalconStore.getState().isSidebarOpen).toBe(true);
    expect(useShortcutStore.getState().paletteOpen).toBe(false);

    // A held key repeats; neither surface toggles again.
    fireEvent.keyDown(window, { key: "k", metaKey: true, repeat: true });
    expect(useFalconStore.getState().isSidebarOpen).toBe(true);
    expect(useShortcutStore.getState().paletteOpen).toBe(false);

    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    expect(useFalconStore.getState().isSidebarOpen).toBe(false);
    expect(useShortcutStore.getState().paletteOpen).toBe(false);
  });

  it("closes an open palette without opening Falcon AI", () => {
    renderWithFalcon({ falconAllowed: true, falconFirst });

    fireEvent.keyDown(window, { key: "k", metaKey: true, shiftKey: true });
    expect(useShortcutStore.getState().paletteOpen).toBe(true);
    expect(useFalconStore.getState().isSidebarOpen).toBe(false);

    fireEvent.keyDown(window, { key: "k", metaKey: true });
    expect(useShortcutStore.getState().paletteOpen).toBe(false);
    expect(useFalconStore.getState().isSidebarOpen).toBe(false);
  });

  it("opens the palette where Falcon AI is not allowed", () => {
    renderWithFalcon({ falconAllowed: false, falconFirst });

    fireEvent.keyDown(window, { key: "k", ctrlKey: true });
    expect(useShortcutStore.getState().paletteOpen).toBe(true);
    expect(useFalconStore.getState().isSidebarOpen).toBe(false);
  });
});

// The Console mounts its own palette outside the dashboard layout, so no
// Falcon AI launcher listens there even where Falcon is allowed.
describe("Cmd/Ctrl+K on a page without a Falcon AI launcher", () => {
  beforeEach(() => {
    useShortcutStore.setState({
      stack: [],
      paletteOpen: false,
      sheet: { open: false, surface: "global", tab: undefined, query: "" },
    });
    useFalconStore.setState({ isSidebarOpen: false });
  });

  afterEach(() => {
    cleanup();
  });

  it("opens the console palette even where Falcon AI is allowed", () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    queryClient.setQueryData(CAPABILITIES_QUERY_KEY, {
      data: { features: { falcon_ai: { allowed: true } } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={theme}>
          <AuthContext.Provider
            value={{ user: { id: "u-test", organization: { id: "org-test" } } }}
          >
            <MemoryRouter initialEntries={["/dashboard/console/chat"]}>
              <CommandPalette host="console" />
            </MemoryRouter>
          </AuthContext.Provider>
        </ThemeProvider>
      </QueryClientProvider>,
    );

    fireEvent.keyDown(window, { key: "k", metaKey: true });
    expect(useShortcutStore.getState().paletteOpen).toBe(true);
    expect(useFalconStore.getState().isSidebarOpen).toBe(false);
  });
});
