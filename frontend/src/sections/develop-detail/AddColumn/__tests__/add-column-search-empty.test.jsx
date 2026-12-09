// The empty list explains why custom code is not available in this menu.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { render } from "src/utils/test-utils";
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

const CODE_WITH_EXPRESSION =
  "You can’t add custom code columns here, but you can search for “Expression” to calculate values from other columns.";
const CODE_WITHOUT_EXPRESSION =
  "You can’t add custom code columns here, so clear the search to see which column types you can add.";
const GENERIC_HINT =
  "No column types match, so try another word or clear the search to see all types.";

afterEach(() =>
  act(() => useAddColumnDrawerStore.setState({ openAddColumnDrawer: false })),
);

const search = async (query, props = {}) => {
  const user = userEvent.setup();
  act(() => useAddColumnDrawerStore.setState({ openAddColumnDrawer: true }));
  render(
    <QueryClientProvider client={new QueryClient()}>
      <AddColumnDrawer {...props} />
    </QueryClientProvider>,
  );
  await user.type(
    screen.getByRole("textbox", { name: "Search column types" }),
    query,
  );
  return user;
};

describe("Add column search that finds nothing", () => {
  it.each(["code", "Python scripts"])(
    "explains why %s is unavailable here and when to try Expression",
    async (query) => {
      await search(query);
      expect(screen.getByRole("status").textContent).toBe(CODE_WITH_EXPRESSION);
    },
  );

  it("finds the Expression column type with the suggested word", async () => {
    const user = await search("code");
    const box = screen.getByRole("textbox", { name: "Search column types" });
    await user.clear(box);
    await user.type(box, "expression");
    expect(
      screen.getByRole("button", { name: "Expression" }),
    ).toBeInTheDocument();
    expect(screen.queryByRole("status")).not.toBeInTheDocument();
  });

  it("does not point to Expression where it is not listed", async () => {
    await search("code", { hideScenarioFeatures: true });
    expect(screen.getByRole("status").textContent).toBe(
      CODE_WITHOUT_EXPRESSION,
    );
  });

  it.each([
    ["an unknown word", "zzz"],
    ["a word starting with code", "codebook"],
    ["a word starting with script", "scripture"],
    ["a long unbroken word", "z".repeat(64)],
  ])("gives a short, plain hint for %s", async (_description, query) => {
    await search(query);
    expect(screen.getByRole("status").textContent).toBe(GENERIC_HINT);
  });
});
