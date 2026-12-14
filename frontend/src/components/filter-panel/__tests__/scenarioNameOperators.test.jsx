import React from "react";
import { expect, it, vi } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import FilterPanel from "../FilterPanel";

it("preserves a scenario name exclusion when applying and reopening", async () => {
  const user = userEvent.setup();
  const onApply = vi.fn();
  const props = {
    anchorEl: document.body,
    open: true,
    basicOnly: true,
    preserveTextOperators: true,
    onClose: vi.fn(),
    onApply,
    filterFields: [{ value: "name", label: "Scenario", type: "string" }],
  };
  const { unmount } = render(<FilterPanel {...props} />);
  await user.click(screen.getByText("Contains"));
  await user.click(screen.getByRole("option", { name: "Does not contain" }));
  await user.type(screen.getByPlaceholderText("Enter value"), "Refund");
  const filters = { name__not_contains: ["Refund"] };
  await waitFor(() => expect(onApply).toHaveBeenLastCalledWith(filters));
  unmount();
  render(<FilterPanel {...props} currentFilters={filters} />);
  expect(screen.getByText("Does not contain")).toBeInTheDocument();
  expect(screen.getByPlaceholderText("Enter value")).toHaveValue("Refund");
});
