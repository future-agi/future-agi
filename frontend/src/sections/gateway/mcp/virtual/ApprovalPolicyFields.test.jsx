import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, screen } from "@testing-library/react";

import { renderMcp } from "../testing/renderMcp";
import ApprovalPolicyFields from "./ApprovalPolicyFields";

// The policy a saved bundle carries: agentcc's connector_virtual_bundles.py
// and connector_catalog.py write it without an expiry.
const SAVED_BUNDLE = { require: "write", validity: "once" };
const WRITES =
  "Every tool that is not read-only, and every tool on an unreviewed server";

describe("the approval policy of a saved bundle", () => {
  it("shows the rule and the gateway's expiry", () => {
    renderMcp(
      <ApprovalPolicyFields policy={SAVED_BUNDLE} onChange={() => {}} />,
    );
    expect(
      screen.getByRole("combobox", { name: /Require approval/ }),
    ).toHaveTextContent(WRITES);
    expect(screen.getByLabelText("Approval expiry (seconds)")).toHaveValue(
      "900",
    );
  });

  it("changes the expiry and keeps the rule", () => {
    const onChange = vi.fn();
    renderMcp(
      <ApprovalPolicyFields policy={SAVED_BUNDLE} onChange={onChange} />,
    );
    fireEvent.change(screen.getByLabelText("Approval expiry (seconds)"), {
      target: { value: "1200" },
    });
    expect(onChange).toHaveBeenCalledWith(
      { require: "write", tools: [], validity: "once", ttl_seconds: 1200 },
      "",
    );
    expect(screen.queryByText("Choose when approval is required.")).toBeNull();
  });
});
