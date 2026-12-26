import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import FilterTrigger from "../FilterTrigger";

const dot = (button) => button.querySelector(".MuiBadge-dot");

describe("FilterTrigger", () => {
  describe("default appearance", () => {
    it("reads Filter with no count and no dot", () => {
      render(<FilterTrigger />);
      const button = screen.getByRole("button", { name: "Filter" });
      expect(button).toHaveTextContent(/^Filter$/);
      expect(button).toHaveAttribute("aria-haspopup", "dialog");
      expect(button).toHaveAttribute("aria-expanded", "false");
      expect(button).not.toHaveAttribute("aria-label");
      expect(dot(button)).toBeNull();
    });

    it("prints the count beside the word, as before", () => {
      render(<FilterTrigger count={2} open />);
      const button = screen.getByRole("button", { name: /^Filter/ });
      expect(button).toHaveTextContent("Filter2");
      expect(button).toHaveAttribute("aria-expanded", "true");
      expect(button).not.toHaveAttribute("aria-label");
      expect(dot(button)).toBeNull();
    });
  });

  describe("pill appearance", () => {
    it("is named exactly Filter with no filters set, and shows no dot", () => {
      const onClick = vi.fn();
      render(<FilterTrigger appearance="pill" onClick={onClick} />);
      const button = screen.getByRole("button", { name: "Filter" });
      expect(button.textContent).toBe("Filter");
      expect(button).toHaveAttribute("aria-haspopup", "dialog");
      expect(button).toHaveAttribute("aria-expanded", "false");
      expect(button).not.toHaveAttribute("aria-label");
      expect(dot(button)).toBeNull();
      fireEvent.click(button);
      expect(onClick).toHaveBeenCalledOnce();
    });

    it("shows a dot instead of the count and names the count", () => {
      render(<FilterTrigger appearance="pill" count={3} />);
      const button = screen.getByRole("button", { name: "Filter, 3 active" });
      expect(button).toHaveAccessibleName(/^Filter/);
      // The word only: the number is in the name, not on the pill.
      expect(button.textContent).toBe("Filter");
      expect(dot(button)).not.toBeNull();
      expect(button).toHaveAttribute("aria-expanded", "false");
    });

    it("says when its panel is open", () => {
      render(<FilterTrigger appearance="pill" count={1} open />);
      const button = screen.getByRole("button", { name: "Filter, 1 active" });
      expect(button).toHaveAttribute("aria-expanded", "true");
    });
  });
});
