import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen } from "@testing-library/react";
import {
  ThemeProvider,
  createTheme,
  getContrastRatio,
} from "@mui/material/styles";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";
import { customShadows } from "src/theme/custom-shadows";
import { dsShape } from "src/theme/ds-tokens";
import { componentsOverrides } from "src/theme/overrides";
import { PromptWorkbenchContext } from "../../WorkbenchContext";
import PromptActions from "../PromptActions";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({
    user: { organization_role: "Owner" },
    role: "Owner",
  }),
}));
vi.mock("../../hooks/use-prompt-versions", () => ({
  usePromptVersions: () => ({
    versions: [{ id: "v1", template_version: "V1", is_draft: true }],
    refetch: vi.fn(),
  }),
}));

const workbench = {
  currentTab: "Playground",
  setCurrentTab: vi.fn(),
  modelConfig: [{ model: "gpt-4o" }],
  prompts: [
    { prompts: [{ role: "user", content: [{ type: "text", text: "Hi" }] }] },
  ],
  results: [{ output: [] }],
  selectedVersions: [
    {
      version: "V1",
      isDraft: true,
      id: "a",
      lastSaved: "2026-11-11T01:52:52.254296Z",
    },
  ],
  isEmptyPrompt: [],
  variableData: {},
  promptName: "Support reply",
  promptGeneratingStatus: [false],
  getStreamingIds: () => [],
};

// The app's theme, built as theme/index.jsx builds it.
const appTheme = (mode) => {
  const theme = createTheme({
    palette: palette(mode),
    typography,
    customShadows: customShadows(mode),
    shape: dsShape,
  });
  theme.components = componentsOverrides(theme);
  return theme;
};

const rgb = (hex) =>
  `rgb(${hex
    .slice(1)
    .match(/../g)
    .map((v) => parseInt(v, 16))
    .join(", ")})`;

function renderHeader(theme) {
  render(
    <ThemeProvider theme={theme}>
      <QueryClientProvider client={new QueryClient()}>
        <PromptWorkbenchContext.Provider value={workbench}>
          <MemoryRouter
            initialEntries={["/dashboard/workbench/create/prompt-1"]}
          >
            <Routes>
              <Route
                path="/dashboard/workbench/create/:id"
                element={<PromptActions />}
              />
            </Routes>
          </MemoryRouter>
        </PromptWorkbenchContext.Provider>
      </QueryClientProvider>
    </ThemeProvider>,
  );
}

// The width the page reports to MUI's useMediaQuery (jsdom has no layout).
const realMatchMedia = window.matchMedia;
function setWidth(width) {
  window.matchMedia = (query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    return {
      matches:
        (!max || width <= Number(max[1])) && (!min || width >= Number(min[1])),
      media: query,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
    };
  };
}

// At 390 px Run Prompt sat at x = 514, in a page that hides what sticks out.
describe("Prompt editor header by screen width", () => {
  afterEach(() => {
    window.matchMedia = realMatchMedia;
  });

  it.each([
    [390, "wrap"],
    [1440, "nowrap"],
  ])("at %i px the title and button rows are set to %s", (width, wrap) => {
    setWidth(width);
    renderHeader(appTheme("light"));
    const header = screen.getByTestId("prompt-header");
    const buttons = header.lastElementChild;
    expect(buttons).toContainElement(screen.getByText("Run Prompt"));
    expect(getComputedStyle(header).flexWrap).toBe(wrap);
    expect(getComputedStyle(buttons).flexWrap).toBe(wrap);
  });
});

describe("Prompt editor Last saved line", () => {
  it.each(["light", "dark"])("reads at 4.5:1 or better in %s", (mode) => {
    const theme = appTheme(mode);
    // Metadata such as "Last saved" is drawn in text.tertiary.
    const { tertiary } = theme.palette.text;
    expect(
      getContrastRatio(tertiary, theme.palette.background.paper),
    ).toBeGreaterThanOrEqual(4.5);

    renderHeader(theme);

    // text.disabled reads at about 2.6:1 on paper; metadata uses text.tertiary.
    const line = screen.getByText(/^Last saved /);
    expect(getComputedStyle(line).color).toBe(rgb(tertiary));
  });
});
