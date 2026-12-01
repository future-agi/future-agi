import { describe, expect, it } from "vitest";
import { render, screen, userEvent, waitFor } from "src/utils/test-utils";
import SecretKeyRenderer from "../SecretKeyRenderer";

describe("SecretKeyRenderer", () => {
  it("explains why masked list keys cannot be copied", async () => {
    const user = userEvent.setup();
    render(<SecretKeyRenderer value="abcd**********1234" />);

    const masked = screen.getByText("abcd**********1234");
    expect(screen.queryByRole("button")).not.toBeInTheDocument();
    await user.tab();
    expect(masked).toHaveFocus();
    const tooltip = await screen.findByRole("tooltip");
    expect(tooltip).toHaveTextContent(/create a new key/i);
    expect(masked).toHaveAccessibleDescription(/only be copied when created/i);
  });

  it("gives a row of two masked keys one tab stop", async () => {
    const user = userEvent.setup();
    render(
      <>
        <SecretKeyRenderer value="abcd**********1234" />
        <SecretKeyRenderer value="wxyz**********9876" focusable={false} />
      </>,
    );

    const first = screen.getByText("abcd**********1234");
    const second = screen.getByText("wxyz**********9876");
    expect(first).toHaveAttribute("tabindex", "0");
    expect(second).not.toHaveAttribute("tabindex");
    await user.tab();
    expect(first).toHaveFocus();
    await user.tab();
    expect(second).not.toHaveFocus();
    // The second key still explains itself on hover.
    await user.hover(second);
    await waitFor(() => expect(second).toHaveAttribute("aria-describedby"));
    expect(second).toHaveAccessibleDescription(/only be copied/i);
  });

  it("masks raw fallback values defensively", () => {
    render(<SecretKeyRenderer value="1234567890abcdef1234567890abcdef" />);

    expect(screen.getByText("1234**********cdef")).toBeInTheDocument();
    expect(
      screen.queryByText("1234567890abcdef1234567890abcdef"),
    ).not.toBeInTheDocument();
  });
});
