import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderMcp } from "../../mcp/testing/renderMcp";
import {
  defaultConnectionScope,
  normalizeConnectionScope,
  resolveConnectionScope,
} from "../connection-scope";
import ConnectionScopePicker, {
  ConnectionScopeBadge,
} from "./ConnectionScopePicker";

describe("connection scope helpers", () => {
  it("defaults personal tools to Personal and org tools to Workspace", () => {
    expect(defaultConnectionScope("slack")).toBe("personal");
    expect(defaultConnectionScope("higgsfield")).toBe("personal");
    expect(defaultConnectionScope("hubspot")).toBe("workspace");
    expect(defaultConnectionScope("unknown-app")).toBe("workspace");
    expect(normalizeConnectionScope("per_user")).toBe("personal");
    expect(normalizeConnectionScope("shared")).toBe("workspace");
    expect(normalizeConnectionScope("bogus")).toBeNull();
    expect(
      resolveConnectionScope({ id: "slack", connection_scope: "workspace" }),
    ).toBe("workspace");
  });
});

describe("ConnectionScopePicker", () => {
  it("renders both options, marks the recommended default, and reports changes", () => {
    const onChange = vi.fn();
    renderMcp(
      <ConnectionScopePicker
        value="personal"
        defaultScope="personal"
        onChange={onChange}
      />,
    );
    const personal = screen.getByTestId("connection-scope-option-personal");
    const workspace = screen.getByTestId("connection-scope-option-workspace");
    expect(personal).toHaveAttribute("aria-checked", "true");
    expect(personal).toHaveTextContent("Just for me (Personal)");
    expect(personal).toHaveTextContent("Recommended default");
    expect(workspace).toHaveTextContent("Shared across workspace");
    expect(workspace).toHaveAttribute("aria-checked", "false");

    fireEvent.click(workspace);
    expect(onChange).toHaveBeenCalledWith("workspace");
  });

  it("ignores clicks while disabled", () => {
    const onChange = vi.fn();
    renderMcp(
      <ConnectionScopePicker value="workspace" onChange={onChange} disabled />,
    );
    fireEvent.click(screen.getByTestId("connection-scope-option-personal"));
    expect(onChange).not.toHaveBeenCalled();
  });

  it("renders Personal and Workspace badges", () => {
    renderMcp(
      <>
        <ConnectionScopeBadge scope="personal" />
        <ConnectionScopeBadge scope="workspace" />
      </>,
    );
    expect(
      screen.getByTestId("connection-scope-badge-personal"),
    ).toHaveTextContent("Personal · Only you");
    expect(
      screen.getByTestId("connection-scope-badge-workspace"),
    ).toHaveTextContent("Workspace · Shared");
  });
});
