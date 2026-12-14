import { expect, it, vi } from "vitest";
import { render, screen } from "src/utils/test-utils";
import ConnectSection from "../ConnectSection";
import { CATALOG_ITEMS } from "../buildDrawerCatalog";

it("suggests only ways available in this picker", () => {
  const items = CATALOG_ITEMS.filter((item) => item.id === "vapi");
  render(<ConnectSection onPick={vi.fn()} items={items} />);
  expect(
    screen.getByRole("textbox", { name: "Search ways to connect" }),
  ).toHaveAttribute("placeholder", "Search ways to connect: Vapi");
});
