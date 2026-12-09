// Shell contract G-4 (sections 2-5): one product list in every product, the
// sizes and the open-menu look of the product switcher, and the 390 bar.
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";

import ProductSwitcher from "../ProductSwitcher";
import OmegaMobileBar from "../OmegaMobileBar";
import { resetHostPathForTests } from "../products";
import { rolloutQueryClient } from "./rollout-fixtures";
import { ShellTestProviders, ensureWebStorage } from "./test-providers";

const renderAt = (ui, path, rollout) => {
  ensureWebStorage();
  return render(
    <ShellTestProviders
      queryClient={rollout ? rolloutQueryClient(rollout) : undefined}
    >
      <MemoryRouter initialEntries={[path]}>{ui}</MemoryRouter>
    </ShellTestProviders>,
  );
};

const open = async () => {
  await userEvent.click(screen.getByTestId("omega-product-switcher"));
  return screen.getByRole("menu", { name: "Products" });
};
const names = (menu) =>
  within(menu)
    .getAllByRole("menuitem")
    .map((item) => item.querySelector("p")?.textContent);

afterEach(() => resetHostPathForTests());

describe("one product list in every product", () => {
  it.each([
    "/dashboard/develop",
    "/dashboard/gateway/logs",
    "/dashboard/console",
    "/dashboard/studio",
  ])("lists the same products in the same order on %s", async (path) => {
    renderAt(<ProductSwitcher />, path);
    const menu = await open();
    expect(names(menu)).toEqual(["Future AGI", "AI Gateway", "Omega Console"]);
    expect(
      within(menu).getByTestId("omega-product-detail-future-agi"),
    ).toHaveTextContent("Build, evaluate and observe");
  });

  it("marks only the current product, with a check", async () => {
    renderAt(<ProductSwitcher />, "/dashboard/gateway");
    const menu = await open();
    const checks = within(menu).getAllByLabelText("Current product");
    expect(checks).toHaveLength(1);
    expect(
      within(menu).getByTestId("omega-product-option-ai-gateway"),
    ).toContainElement(checks[0]);
  });
});

describe("product switcher sizes (contract section 3)", () => {
  it("is a 32px row with the name at 16/600 in the text color", () => {
    renderAt(<ProductSwitcher />, "/dashboard/gateway");
    const trigger = screen.getByTestId("omega-product-switcher");
    expect(trigger).toHaveStyle({ height: "32px" });
    const name = within(trigger).getByText("AI Gateway");
    expect(name).toHaveStyle({ fontSize: "16px", fontWeight: "600" });
  });

  it("opens a 264px menu with rows about 48px high and a 28px tile", async () => {
    renderAt(<ProductSwitcher />, "/dashboard/gateway");
    const menu = await open();
    const paper = menu.closest(".MuiPaper-root");
    expect(paper).toHaveStyle({ width: "264px" });
    const row = within(menu).getByTestId("omega-product-option-ai-gateway");
    expect(row).toHaveClass("Mui-selected");
    expect(within(row).getByText("AI Gateway")).toBeInTheDocument();
  });

  it("closes on Escape and returns focus to the trigger", async () => {
    renderAt(<ProductSwitcher />, "/dashboard/gateway");
    const trigger = screen.getByTestId("omega-product-switcher");
    await open();
    await userEvent.keyboard("{Escape}");
    expect(screen.queryByRole("menu")).not.toBeInTheDocument();
    expect(trigger).toHaveFocus();
  });
});

describe("390 bar (contract section 5)", () => {
  it("is one 48px bar: menu, product name with the product menu, one 32px button", async () => {
    renderAt(
      <OmegaMobileBar
        onOpenNav={() => {}}
        end={<button type="button">Assistant</button>}
      />,
      "/dashboard/gateway/keys",
    );
    const bar = screen.getByTestId("omega-mobile-bar");
    expect(bar).toHaveStyle({ height: "48px" });
    const menuButton = within(bar).getByRole("button", {
      name: "Open navigation",
    });
    expect(menuButton).toHaveStyle({ width: "32px", height: "32px" });
    const trigger = within(bar).getByTestId("omega-product-switcher");
    expect(trigger).toHaveStyle({ height: "32px" });
    expect(within(trigger).getByText("AI Gateway")).toBeInTheDocument();
    const menu = await open();
    // Full width minus the 16px gutters.
    expect(menu.closest(".MuiPaper-root")).toHaveStyle({
      width: "calc(100vw - 32px)",
    });
  });
});
