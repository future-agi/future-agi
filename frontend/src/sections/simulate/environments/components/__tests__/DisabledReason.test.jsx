import { describe, expect, it } from "vitest";
import { Button } from "@mui/material";
import { render, screen } from "src/utils/test-utils";
import DisabledReason from "../DisabledReason";

describe("DisabledReason", () => {
  it("keeps the same button node when disabled turns off", () => {
    const { rerender } = render(
      <DisabledReason disabled reason="Run preflight first">
        <Button disabled>Build environment</Button>
      </DisabledReason>,
    );
    const before = screen.getByRole("button", { name: "Build environment" });
    expect(before).toBeDisabled();

    rerender(
      <DisabledReason disabled={false} reason="Run preflight first">
        <Button>Build environment</Button>
      </DisabledReason>,
    );

    const after = screen.getByRole("button", { name: "Build environment" });
    expect(after).toBe(before);
    expect(before.isConnected).toBe(true);
    expect(after).toBeEnabled();
  });

  it("keeps the same button node when disabled turns on", () => {
    const { rerender } = render(
      <DisabledReason disabled={false} reason="Run preflight first">
        <Button>Build environment</Button>
      </DisabledReason>,
    );
    const before = screen.getByRole("button", { name: "Build environment" });

    rerender(
      <DisabledReason disabled reason="Run preflight first">
        <Button disabled>Build environment</Button>
      </DisabledReason>,
    );

    expect(before.isConnected).toBe(true);
    expect(screen.getByRole("button", { name: "Build environment" })).toBe(
      before,
    );
  });

  it("makes the reason reachable by keyboard while blocked", () => {
    render(
      <DisabledReason disabled reason="Add 1 required key to continue">
        <Button disabled>Build environment</Button>
      </DisabledReason>,
    );
    const wrapper = screen.getByRole("button", {
      name: "Build environment",
    }).parentElement;
    expect(wrapper).toHaveAttribute("tabindex", "0");
    expect(wrapper).toHaveAttribute(
      "aria-label",
      "Add 1 required key to continue",
    );
  });

  it("is not a tab stop when the button is enabled", () => {
    render(
      <DisabledReason disabled={false} reason="Add 1 required key to continue">
        <Button>Build environment</Button>
      </DisabledReason>,
    );
    const wrapper = screen.getByRole("button", {
      name: "Build environment",
    }).parentElement;
    expect(wrapper).not.toHaveAttribute("tabindex");
  });
});
