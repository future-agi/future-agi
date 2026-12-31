/* eslint-env node */
import fs from "node:fs";
import path from "node:path";
import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { palette } from "src/theme/palette";
import { button } from "src/theme/overrides/components/button";
import { toggleButton } from "src/theme/overrides/components/toggle-button";

vi.mock("src/utils/axios", () => ({
  default: {
    post: vi.fn(() => new Promise(() => {})),
    get: vi.fn(),
    delete: vi.fn(),
  },
  endpoints: {
    row: { addRowSdk: "/row/sdk" },
    develop: { dataset: { addSdk: "/dataset/sdk" } },
    keys: {
      enableKey: "/accounts/key/enable_key/",
      disablekey: "/accounts/key/disable_key/",
      deleteKey: "/accounts/key/delete_secret_key/",
    },
  },
}));

vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));

vi.mock("src/components/form-code-editor", () => ({
  FormCodeEditor: () => <div data-testid="code-editor" />,
}));

vi.mock("src/components/svg-color", () => ({
  default: () => <span data-testid="svg-color" />,
}));

vi.mock("src/components/iconify", () => {
  const Icon = ({ icon }) => <span data-testid="icon" data-icon={icon} />;
  Icon.propTypes = { icon: PropTypes.string };
  return { default: Icon };
});

vi.mock("swiper/react", () => {
  function Swiper({ children }) {
    return <div data-testid="swiper">{children}</div>;
  }
  function SwiperSlide({ children }) {
    return <div data-testid="slide">{children}</div>;
  }
  Swiper.propTypes = { children: PropTypes.node };
  SwiperSlide.propTypes = { children: PropTypes.node };
  return { Swiper, SwiperSlide };
});
vi.mock("swiper/modules", () => ({ Pagination: {}, Autoplay: {} }));
vi.mock("swiper/css", () => ({}));
vi.mock("swiper/css/pagination", () => ({}));
vi.mock("swiper/css/navigation", () => ({}));

import axios from "src/utils/axios";
import AddRowData from "src/sections/develop-detail/DataTab/AddRowData";
import AddDatasetSDKModal from "src/sections/develop/AddDatasetDrawer/AddSDKModal";
import AddRowSDKModal from "src/sections/develop/AddRowDrawer/AddSDKModal";
import ClientSetupGuide from "src/sections/settings/mcp-server/ClientSetupGuide";
import KeyRowMenu from "src/sections/keys/list/KeyRowMenu";
import RowActions from "src/sections/skills/components/RowActions";
import Slider from "src/sections/auth/Slider";

const EXPECTED_DATASET_COPY =
  "Datasets can be used for evals, prompt experimentation, or fine-tuning.";

const renderTree = (ui) => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const base = createTheme({ palette: palette("light") });
  const theme = createTheme(base, {
    components: {
      ...button(base),
      ...toggleButton(base),
    },
  });
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter>{ui}</MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
};

describe("Corrected dataset and IDE copy", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  afterEach(() => {
    cleanup();
  });

  it("renders corrected dataset helper copy in AddRowData and both AddSDKModal drawers", async () => {
    axios.post.mockResolvedValue({
      data: { result: { python: "", typescript: "", curl: "" } },
    });

    renderTree(<AddRowData dataset="ds-1" />);
    expect(screen.getByText(EXPECTED_DATASET_COPY)).toBeInTheDocument();
    expect(screen.queryByText(/to for/i)).not.toBeInTheDocument();

    await waitFor(() =>
      expect(
        screen.getAllByText(EXPECTED_DATASET_COPY).length,
      ).toBeGreaterThanOrEqual(1),
    );
    expect(screen.queryByText(/to for/i)).not.toBeInTheDocument();

    cleanup();
    renderTree(
      <AddDatasetSDKModal open onClose={vi.fn()} refreshGrid={vi.fn()} />,
    );
    expect(screen.getByText(EXPECTED_DATASET_COPY)).toBeInTheDocument();
    expect(screen.queryByText(/to for/i)).not.toBeInTheDocument();
    expect(screen.queryByText(/fine - tuning/i)).not.toBeInTheDocument();

    cleanup();
    renderTree(<AddRowSDKModal open onClose={vi.fn()} datasetId="ds-1" />);
    expect(screen.getByText(EXPECTED_DATASET_COPY)).toBeInTheDocument();
    expect(screen.queryByText(/to for/i)).not.toBeInTheDocument();
  });

  it("uses sentence case in ClientSetupGuide heading", () => {
    renderTree(
      <ClientSetupGuide config={{ mcp_url: "https://api.example/mcp" }} />,
    );
    expect(screen.getByText("Connect your IDE")).toBeInTheDocument();
    expect(screen.queryByText("Connect Your IDE")).not.toBeInTheDocument();
  });

  it("keeps no occurrences of the old dataset typo in source files", () => {
    const srcRoot = path.resolve(process.cwd(), "src");
    const files = [
      "sections/develop-detail/DataTab/AddRowData.jsx",
      "sections/develop/AddDatasetDrawer/AddSDKModal.jsx",
      "sections/develop/AddRowDrawer/AddSDKModal.jsx",
    ];
    for (const rel of files) {
      const content = fs.readFileSync(path.join(srcRoot, rel), "utf8");
      expect(content).not.toMatch(/to for/i);
      expect(content).not.toMatch(/fine - tuning/i);
      expect(content).toContain(EXPECTED_DATASET_COPY);
    }
  });
});

describe("Item 6 & Item 14 polish invariants", () => {
  afterEach(() => {
    cleanup();
  });

  it("renders Delete and Disable menu items plainly instead of red error styling", () => {
    const lightPalette = palette("light");
    const dangerColor = lightPalette.status.danger.fg;

    renderTree(
      <KeyRowMenu
        row={{ id: "k1", key_name: "prod", type: "user", enabled: true }}
        onChanged={vi.fn()}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Actions for prod" }));
    const deleteItem = screen.getByRole("menuitem", { name: "Delete" });
    expect(getComputedStyle(deleteItem).color).not.toBe(dangerColor);
    const deleteText = within(deleteItem).getByText("Delete");
    expect(deleteText.style.color).not.toMatch(/red|rgb\(185/);

    cleanup();
    renderTree(
      <RowActions
        name="row"
        primary={{ label: "Open", onClick: vi.fn() }}
        actions={[
          { label: "Remove test case", onClick: vi.fn(), danger: true },
        ]}
      />,
    );
    fireEvent.click(screen.getByRole("button", { name: "Actions for row" }));
    const removeText = screen.getByText("Remove test case");
    expect(removeText.className).not.toMatch(/error/i);
  });

  it("gives Slider carousel text explicit non-collapsed line height", () => {
    renderTree(<Slider />);
    const slides = screen.getAllByTestId("slide");
    expect(slides.length).toBeGreaterThan(0);
    const typographies = slides[0].querySelectorAll(".MuiTypography-root");
    expect(typographies.length).toBeGreaterThanOrEqual(2);
    expect(getComputedStyle(typographies[0]).lineHeight).toBe("29px");
    expect(getComputedStyle(typographies[1]).lineHeight).toBe("27px");
  });

  it("keeps desktop button heights and adds >=44px touch targets at <=600px coarse pointers", () => {
    const base = createTheme({ palette: palette("light") });
    const touchMedia = "@media (max-width: 600px) and (pointer: coarse)";

    const btnOverrides = button(base);
    const smallRoot = Object.assign(
      {},
      ...btnOverrides.MuiButton.styleOverrides.root({
        ownerState: { size: "small", variant: "contained", color: "primary" },
      }),
    );
    expect(smallRoot.height).toBe(26);
    expect(smallRoot[touchMedia]).toEqual({ minHeight: 44, minWidth: 44 });
    expect(btnOverrides.MuiIconButton.styleOverrides.root[touchMedia]).toEqual({
      minWidth: 44,
      minHeight: 44,
    });

    const toggleOverrides = toggleButton(base);
    expect(toggleOverrides.MuiToggleButton.styleOverrides.root.height).toBe(22);
    expect(
      toggleOverrides.MuiToggleButton.styleOverrides.root[touchMedia],
    ).toEqual({
      minHeight: 44,
      minWidth: 44,
    });
  });

  it("uses neutral selected tag chips and ListToolbar on Evals and Develop list views", () => {
    const srcRoot = path.resolve(process.cwd(), "src");
    const evalsList = fs.readFileSync(
      path.join(srcRoot, "sections/evals/components/EvalsListView.jsx"),
      "utf8",
    );
    expect(evalsList).toContain("import ListToolbar from");
    expect(evalsList).not.toMatch(
      /color=\{isActive \? "primary" : "default"\}/,
    );
    expect(evalsList).toContain('color="default"');

    for (const rel of [
      "sections/develop/DevelopView.jsx",
      "sections/evals/EvalsView.jsx",
      "sections/evals/EvalsUsageView.jsx",
      "sections/evals/Groups/GroupsGrid.jsx",
      "sections/evals/Groups/IndividualGroup.jsx",
    ]) {
      const content = fs.readFileSync(path.join(srcRoot, rel), "utf8");
      expect(content).toContain("<ListToolbar");
    }
  });
});
