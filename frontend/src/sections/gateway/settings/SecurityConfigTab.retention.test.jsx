import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen } from "src/utils/test-utils";
import SecurityConfigTab from "./SecurityConfigTab";

const access = vi.hoisted(() => ({ level: 8 }));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ orgLevel: access.level }),
}));
afterEach(() => {
  access.level = 8;
});

const HELPER =
  "Keep forever by default; must cover your longest budget period.";

describe("SecurityConfigTab request log retention", () => {
  it("writes snake_case request_log_days and null on clear", () => {
    const change = vi.fn();
    const view = render(
      <SecurityConfigTab
        privacy={{}}
        onPrivacyChange={change}
        onIpAclChange={vi.fn()}
        onToolPolicyChange={vi.fn()}
      />,
    );

    const input = screen.getByLabelText("Request log retention (days)");
    expect(input).toHaveValue(null);
    expect(screen.getByText(HELPER)).toBeInTheDocument();

    fireEvent.change(input, { target: { value: "30" } });
    expect(change).toHaveBeenLastCalledWith({
      retention: { request_log_days: 30 },
    });

    view.rerender(
      <SecurityConfigTab
        privacy={{ retention: { request_log_days: 30 } }}
        onPrivacyChange={change}
        onIpAclChange={vi.fn()}
        onToolPolicyChange={vi.fn()}
      />,
    );
    expect(screen.getByLabelText("Request log retention (days)")).toHaveValue(
      30,
    );

    fireEvent.change(screen.getByLabelText("Request log retention (days)"), {
      target: { value: "" },
    });
    expect(change).toHaveBeenLastCalledWith({
      retention: { request_log_days: null },
    });
  });

  it("reads camelCase requestLogDays and normalizes to snake_case on edit", () => {
    const change = vi.fn();
    render(
      <SecurityConfigTab
        privacy={{ retention: { requestLogDays: 14, attempt_days: 7 } }}
        onPrivacyChange={change}
        onIpAclChange={vi.fn()}
        onToolPolicyChange={vi.fn()}
      />,
    );

    const input = screen.getByLabelText("Request log retention (days)");
    expect(input).toHaveValue(14);

    fireEvent.change(input, { target: { value: "45" } });
    expect(change).toHaveBeenLastCalledWith({
      retention: { request_log_days: 45, attempt_days: 7 },
    });
  });

  it("disables the retention field for non-admins", () => {
    access.level = 3;
    const change = vi.fn();
    render(
      <SecurityConfigTab
        privacy={{ retention: { request_log_days: 30 } }}
        onPrivacyChange={change}
        onIpAclChange={vi.fn()}
        onToolPolicyChange={vi.fn()}
      />,
    );

    const input = screen.getByLabelText("Request log retention (days)");
    expect(input).toBeDisabled();
    fireEvent.change(input, { target: { value: "10" } });
    expect(change).not.toHaveBeenCalled();
  });
});
