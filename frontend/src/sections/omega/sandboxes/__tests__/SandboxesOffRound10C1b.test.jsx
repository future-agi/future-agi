import { describe, expect, it } from "vitest";

import { unavailableCopy } from "../components/SandboxErrorState";
import { offDetailsText } from "../lib/offStateCopy";

// Guards for what r9 already did right: a deployment's own reason keeps
// showing, and a plan limit travels in the details an admin copies.
describe("R10 C1b: the deployment's own reason stays", () => {
  it("R10C1B-1: a reason that opens like the heading but names a cause is shown", () => {
    const copy = unavailableCopy(
      "Sandboxes are unavailable on this deployment because maintenance is in progress.",
      { canEdit: true },
    );
    expect(copy.off.reason).toBe(true);
    expect(String(copy.description)).toMatch(/maintenance is in progress/);
  });

  it("R10C1B-2: the bare stock sentence names no cause", () => {
    const copy = unavailableCopy(
      "Sandboxes are unavailable on this deployment.",
      { canEdit: true },
    );
    expect(copy.off.reason).toBe(false);
  });

  it("R10C1B-3: a plan limit is copied in the admin's details", () => {
    expect(
      offDetailsText("Acme Labs", "Your plan includes no sandboxes."),
    ).toContain("Your plan includes no sandboxes.");
  });

  it("R10C1B-4: an older server's 503 with a plan limit keeps that reason", () => {
    const copy = unavailableCopy("Your plan includes no sandboxes.", {
      canEdit: true,
      fromError: true,
    });
    expect(copy.off.details).toBe("Your plan includes no sandboxes.");
  });
});
