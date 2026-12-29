import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import axios from "src/utils/axios";
import { palette } from "src/theme/palette";
import OSSUpgradeGate from "src/components/oss-upgrade-gate";
import { FEATURES } from "src/components/oss-upgrade-gate/constants";
import FalconAIFab from "../FalconAIFab";
import useFalconStore from "../../store/useFalconStore";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {},
}));

vi.mock("src/components/falcon-icon", () => ({
  default: () => <span data-testid="falcon-icon" />,
}));

vi.mock("src/components/iconify", () => {
  const Icon = ({ icon }) => <span data-testid="icon" data-icon={icon} />;
  Icon.propTypes = { icon: PropTypes.string };
  return { default: Icon };
});

function LocationProbe() {
  return <output data-testid="path">{useLocation().pathname}</output>;
}

const renderFab = ({ route = "/dashboard/develop", allowed, failCapabilities = false }) => {
  axios.get.mockImplementation(async (url) => {
    if (url.includes("/capabilities/")) {
      if (failCapabilities) throw new Error("capabilities unavailable");
      return {
        data: {
          features:
            allowed === undefined
              ? {}
              : { falcon_ai: { allowed } },
        },
      };
    }
    throw new Error(`Unexpected GET ${url}`);
  });

  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const theme = createTheme({ palette: palette("light") });

  return {
    client,
    ...render(
      <QueryClientProvider client={client}>
        <ThemeProvider theme={theme}>
          <MemoryRouter initialEntries={[route]}>
            <Routes>
              <Route path="*" element={<LocationProbe />} />
            </Routes>
            <FalconAIFab />
          </MemoryRouter>
        </ThemeProvider>
      </QueryClientProvider>,
    ),
  };
};

describe("FalconAIFab entitlement gating", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useFalconStore.setState({ isSidebarOpen: false });
  });

  afterEach(() => {
    cleanup();
  });

  it("renders nothing and ignores Cmd/Ctrl+K when falcon_ai entitlement is missing", async () => {
    const { container, getByTestId } = renderFab({ allowed: false });

    await waitFor(() => expect(axios.get).toHaveBeenCalled());
    expect(container.querySelector(".MuiFab-root")).toBeNull();
    expect(document.querySelector(".MuiFab-root")).toBeNull();

    const ev = new KeyboardEvent("keydown", {
      key: "k",
      ctrlKey: true,
      bubbles: true,
      cancelable: true,
    });
    window.dispatchEvent(ev);

    expect(ev.defaultPrevented).toBe(false);
    expect(useFalconStore.getState().isSidebarOpen).toBe(false);
    expect(getByTestId("path")).toHaveTextContent("/dashboard/develop");
  });

  it("fails closed when capabilities omit features.falcon_ai", async () => {
    renderFab({ allowed: undefined });

    await waitFor(() => expect(axios.get).toHaveBeenCalled());
    expect(document.querySelector(".MuiFab-root")).toBeNull();
  });

  it("renders the floating launcher and activates Cmd/Ctrl+K when falcon_ai is allowed", async () => {
    renderFab({ allowed: true });

    await waitFor(() =>
      expect(document.querySelector(".MuiFab-root")).not.toBeNull(),
    );
    fireEvent.keyDown(window, { key: "k", metaKey: true });
    expect(useFalconStore.getState().isSidebarOpen).toBe(true);
  });
});

describe("OSSUpgradeGate falconAI neutral backdrop", () => {
  it("uses neutral SVG wireframe images instead of fake chat history PNG screenshots", () => {
    expect(String(FEATURES.falconAI.image)).not.toMatch(/\.png($|\?)/i);
    expect(String(FEATURES.falconAI.imageDark)).not.toMatch(/\.png($|\?)/i);

    const theme = createTheme({ palette: palette("light") });
    const { container } = render(
      <ThemeProvider theme={theme}>
        <MemoryRouter>
          <OSSUpgradeGate feature="falconAI" reasonCode="LICENSE_MISSING" />
        </MemoryRouter>
      </ThemeProvider>,
    );
    const img = container.querySelector("img");
    expect(img).not.toBeNull();
    expect(img.getAttribute("src")).toBeTruthy();
  });
});
