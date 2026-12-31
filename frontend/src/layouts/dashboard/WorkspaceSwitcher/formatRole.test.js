import { describe, expect, it } from "vitest";
import { formatRole } from "./SwitcherList";

describe("formatRole", () => {
  // The three spellings the server sends for one role
  // (futureagi/tfc/constants/levels.py).
  it.each(["Operator", "workspace_operator", "Workspace Operator"])(
    "names %s",
    (role) => {
      expect(formatRole(role)).toBe("Operator");
    },
  );

  it("leaves out a role it does not know", () => {
    expect(formatRole("billing_admin")).toBeNull();
    expect(formatRole(null)).toBeNull();
  });
});
