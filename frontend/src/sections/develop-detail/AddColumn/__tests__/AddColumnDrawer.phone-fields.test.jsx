import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, cleanup, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { render } from "src/utils/test-utils";
import { rulesOf } from "src/utils/__tests__/styleRules";
import { useAddColumnDrawerStore } from "../../states";

vi.mock("src/pages/dashboard/Develop/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ setActionSource: vi.fn() }),
}));
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ refreshGrid: vi.fn() }),
}));
vi.mock("../Expression/ExpressionColumnDialog", () => ({
  default: () => null,
}));

import AddColumnDrawer from "../AddColumnDrawer";

afterEach(() => {
  cleanup();
  act(() => useAddColumnDrawerStore.setState({ openAddColumnDrawer: false }));
});

async function renderTextColumnDialog() {
  act(() => useAddColumnDrawerStore.setState({ openAddColumnDrawer: true }));
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AddColumnDrawer />
    </QueryClientProvider>,
  );
  await userEvent.setup().click(screen.getByRole("button", { name: "Text" }));
}

describe("Text column fields on a phone", () => {
  it("stacks the name and role fields and gives the role field full phone width", async () => {
    await renderTextColumnDialog();

    const nameControl = screen
      .getByRole("textbox", { name: "Column name" })
      .closest(".MuiFormControl-root");
    const fieldsRow = nameControl.parentElement;
    const roleControl = screen
      .getByRole("combobox", { name: "Role" })
      .closest(".MuiFormControl-root");
    expect(rulesOf(fieldsRow).base["flex-direction"]).toBe("column");
    expect(
      rulesOf(fieldsRow)["@media(min-width:600px)"]["flex-direction"],
    ).toBe("row");
    expect(rulesOf(roleControl).base.width).toBe("100%");
    expect(rulesOf(roleControl)["@media(min-width:600px)"].width).toBe("200px");
  });
});
