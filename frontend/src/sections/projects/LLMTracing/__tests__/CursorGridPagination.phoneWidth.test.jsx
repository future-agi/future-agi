import { render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { rulesOf } from "src/utils/__tests__/styleRules";
import CursorGridPagination from "../CursorGridPagination";

const PHONE = "@media(max-width:599.95px)";

const renderPager = () =>
  render(
    <CursorGridPagination
      page={5}
      pageSize={25}
      hasMore
      provenNext
      furthestPage={10}
      rowCount={25}
      totalCount={253}
      onPageChange={vi.fn()}
      onPageSizeChange={vi.fn()}
    />,
  ).container.firstElementChild;

it("keeps the page-size label together on phones without changing desktop", () => {
  renderPager();
  const label = rulesOf(screen.getByText("Rows per page:"));
  expect(label[PHONE]?.["white-space"]).toBe("nowrap");
  expect(label.base["white-space"]).toBeUndefined();
});

it("allows Next to wrap inside the pager at phone widths", () => {
  const pager = renderPager();
  const next = screen.getByRole("button", { name: "Next page" });
  const pagerRules = rulesOf(pager);
  const buttonRowRules = rulesOf(next.parentElement);
  expect(pagerRules[PHONE]?.["flex-wrap"]).toBe("wrap");
  expect(pagerRules[PHONE]?.["min-width"]).toMatch(/^0(?:px)?$/);
  expect(buttonRowRules[PHONE]?.["max-width"]).toBe("100%");
  expect(buttonRowRules[PHONE]?.["min-width"]).toMatch(/^0(?:px)?$/);
  expect(buttonRowRules[PHONE]?.["flex-wrap"]).toBe("wrap");
  expect(buttonRowRules[PHONE]?.["justify-content"]).toBe("flex-end");
  expect(pagerRules.base["flex-wrap"]).toBeUndefined();
});
