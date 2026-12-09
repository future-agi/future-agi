// Shell contract section 3 / 6: on the Future AGI pages the product name is
// 16/600 text-colour text, not the purple wordmark image.
import React from "react";
import { MemoryRouter } from "react-router-dom";
import { render, screen, within } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";

import ProductSwitcher from "../ProductSwitcher";
import { resetHostPathForTests } from "../products";
import { ShellTestProviders, ensureWebStorage } from "./test-providers";

afterEach(() => resetHostPathForTests());

describe("Future AGI wordmark row", () => {
  it("renders the name as 16/600 text, no wordmark image", () => {
    ensureWebStorage();
    render(
      <ShellTestProviders>
        <MemoryRouter initialEntries={["/dashboard/datasets"]}>
          <ProductSwitcher />
        </MemoryRouter>
      </ShellTestProviders>,
    );
    const trigger = screen.getByTestId("omega-product-switcher");
    expect(
      within(trigger).queryByRole("img", { name: "Future AGI" }),
    ).toBeNull();
    const name = within(trigger).getByText("Future AGI");
    const style = getComputedStyle(name);
    expect(style.fontSize).toBe("16px");
    expect(style.fontWeight).toBe("600");
  });
});
