import { beforeEach, describe, expect, it } from "vitest";
import {
  afterConnectPath,
  forgetConnectReturn,
  rememberConnectReturn,
} from "../connectReturn";

describe("connectReturn", () => {
  beforeEach(() => sessionStorage.clear());

  it("goes back to the environment with the new agent once, and only to an environment page", () => {
    rememberConnectReturn("/dashboard/simulate/environments/env-1");
    expect(afterConnectPath("agent-7")).toBe(
      "/dashboard/simulate/environments/env-1?connectAgent=agent-7",
    );
    // Used once: the next connect ends on the agent's page.
    expect(afterConnectPath("agent-8")).toBe(
      "/dashboard/agents/connected/agent-8/overview",
    );

    // A fresh visit drops a way back an abandoned trip left.
    rememberConnectReturn("/dashboard/simulate/environments/env-2");
    forgetConnectReturn();
    expect(afterConnectPath("agent-x")).toBe(
      "/dashboard/agents/connected/agent-x/overview",
    );

    rememberConnectReturn("https://example.com/steal");
    rememberConnectReturn("/dashboard/settings");
    expect(afterConnectPath("agent-9")).toBe(
      "/dashboard/agents/connected/agent-9/overview",
    );
  });
});
