import React, { useState } from "react";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import { SIDE_DRAWER_WIDTHS } from "src/components/side-drawer/SideDrawer";
import AddGroupDrawer from "../AddGroupDrawer";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { post: mocks.post },
  endpoints: {
    develop: {
      eval: {
        listEvalTemplates: "/model-hub/eval-templates/list/",
        groupEvals: "/model-hub/eval-groups/",
      },
    },
  },
}));

vi.mock("src/hooks/use-debounce", () => ({
  useDebounce: (v) => v,
}));

function Harness() {
  const [open, setOpen] = useState(false);
  return (
    <>
      <button type="button" onClick={() => setOpen(true)}>
        Open add group drawer
      </button>
      <AddGroupDrawer open={open} onClose={() => setOpen(false)} />
    </>
  );
}

describe("AddGroupDrawer SideDrawer compliance", () => {
  beforeEach(() => {
    mocks.post.mockReset();
    mocks.post.mockResolvedValue({ data: { result: { items: [] } } });
  });

  it("renders with shared SideDrawer sm width clamped to 100vw and restores focus on close", async () => {
    render(<Harness />);

    const trigger = screen.getByRole("button", { name: /Open add group drawer/i });
    trigger.focus();
    fireEvent.click(trigger);

    const dialog = await screen.findByRole("dialog");
    expect(dialog).toHaveAttribute("aria-modal", "true");
    const styles = window.getComputedStyle(dialog);
    expect(styles.width).toBe(`${SIDE_DRAWER_WIDTHS.sm}px`);
    expect(styles.maxWidth).toBe("100vw");

    fireEvent.click(screen.getByRole("button", { name: "Close add group drawer" }));

    await waitFor(() => {
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      expect(trigger).toHaveFocus();
    });
  });

  it("leaves out the evals the server refuses in a group", async () => {
    render(<AddGroupDrawer open onClose={() => {}} />);
    await waitFor(() => expect(mocks.post).toHaveBeenCalled());
    expect(mocks.post.mock.calls[0][1].filters).toEqual({
      eval_type_not: ["dag", "remote"],
    });
  });

  it("lists evals when a v1.68.0 server refuses to leave decision trees out", async () => {
    mocks.post.mockImplementation((_, { filters }) =>
      filters.eval_type_not
        ? Promise.reject({ statusCode: 400 })
        : Promise.resolve({
            data: { result: { items: [{ id: "tone", name: "Tone check" }] } },
          }),
    );
    render(<AddGroupDrawer open onClose={() => {}} />);
    expect(await screen.findByText("Tone check")).toBeInTheDocument();
  });
});
