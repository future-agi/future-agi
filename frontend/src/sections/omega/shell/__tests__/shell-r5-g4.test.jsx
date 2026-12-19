// Round 5, G-4 (omega shell): the product menu's type scale (13/11), the
// product menu at phone width from every caller, and the page frame's back link, title and description (DECISIONS-1122
// D1 and D3).
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import ProductSwitcher from "../ProductSwitcher";
import OmegaPageFrame from "../OmegaPageFrame";
import { resetHostPathForTests } from "../products";
import {
  ShellTestProviders,
  ensureWebStorage,
  installViewport,
} from "./test-providers";

const renderAt = (ui, path) => {
  ensureWebStorage();
  return render(
    <ShellTestProviders>
      <MemoryRouter initialEntries={[path]}>{ui}</MemoryRouter>
    </ShellTestProviders>,
  );
};

const originalMatchMedia = window.matchMedia;
beforeEach(() => vi.stubEnv("VITE_OMEGA_CONSOLE", "1"));
afterEach(() => {
  vi.unstubAllEnvs();
  window.matchMedia = originalMatchMedia;
  resetHostPathForTests();
});

describe("product menu rows", () => {
  it("set the name at 13/500 and the description at 11", async () => {
    renderAt(<ProductSwitcher />, "/dashboard/gateway");
    await userEvent.click(screen.getByTestId("omega-product-switcher"));
    const row = screen.getByTestId("omega-product-option-ai-gateway");
    expect(within(row).getByText("AI Gateway")).toHaveStyle({
      fontSize: "13px",
      fontWeight: "500",
    });
    expect(screen.getByTestId("omega-product-detail-ai-gateway")).toHaveStyle({
      fontSize: "11px",
    });
  });
});

describe("product menu at phone width", () => {
  it("is full width minus the gutters without the fullWidthMenu prop", async () => {
    installViewport(390);
    renderAt(<ProductSwitcher sx={{ ml: 0 }} />, "/dashboard/console");
    await userEvent.click(screen.getByTestId("omega-product-switcher"));
    expect(
      screen.getByRole("menu", { name: "Products" }).closest(".MuiPaper-root"),
    ).toHaveStyle({ width: "calc(100vw - 32px)" });
  });

  it("stays 264px wide on a desktop", async () => {
    installViewport(1440);
    renderAt(<ProductSwitcher />, "/dashboard/console");
    await userEvent.click(screen.getByTestId("omega-product-switcher"));
    expect(
      screen.getByRole("menu", { name: "Products" }).closest(".MuiPaper-root"),
    ).toHaveStyle({ width: "264px" });
  });
});

describe("OmegaPageFrame type", () => {
  it("sets the title 14/600, the description 12/400 and a 12px arrow back link", () => {
    renderAt(
      <OmegaPageFrame
        title="Deployments"
        description="Hosted agents"
        back={{ href: "/dashboard/console", label: "Console" }}
      >
        <div />
      </OmegaPageFrame>,
      "/dashboard/console/deployments",
    );
    expect(
      screen.getByRole("heading", { level: 1, name: "Deployments" }),
    ).toHaveStyle({ fontSize: "14px", fontWeight: "600" });
    expect(screen.getByText("Hosted agents")).toHaveStyle({
      fontSize: "12px",
      fontWeight: "400",
    });
    const back = screen.getByRole("link", { name: /Console/ });
    expect(back).toHaveStyle({ fontSize: "12px" });
    expect(back).toHaveTextContent(/←\s*Console/);
  });
});
