import { describe, expect, it } from "vitest";
import { onboardingSteps } from "./steps";

describe("onboarding request step wording", () => {
  it("does not tell the user to retry when the request check fails", () => {
    const request = onboardingSteps({
      requestQuery: { isError: true },
    })[2];
    expect(request.status).toBe("unknown");
    expect(request.description).toContain(
      "Could not check successful requests. Check again in a moment.",
    );
    expect(request.description).not.toMatch(/retry/i);
  });
});
