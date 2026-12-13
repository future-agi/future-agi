import { describe, expect, it } from "vitest";

import {
  OBSERVE_FAILING,
  OBSERVE_NOT_LINKED,
  OBSERVE_PENDING,
  observeLinkState,
} from "../lib/runMetrics";

describe("observe link state", () => {
  it("reads a linked project as linked with its id", () => {
    expect(
      observeLinkState({ observe: { link: "linked", projectId: "p-1" } }),
    ).toEqual({ kind: "linked", projectId: "p-1" });
  });

  it("reads a pending link as pending", () => {
    expect(
      observeLinkState({ observe: { link: "pending", projectId: null } }),
    ).toEqual({ kind: "pending" });
    expect(OBSERVE_PENDING).toBe("Linking to Observe…");
  });

  it("reads a failing link with the server reason when it is safe", () => {
    expect(
      observeLinkState({
        observe: {
          link: "failing",
          projectId: "p-1",
          linkError: { message: "The Observe project was deleted." },
        },
      }),
    ).toEqual({
      kind: "failing",
      projectId: "p-1",
      reason: "The Observe project was deleted.",
    });
    expect(OBSERVE_FAILING).toBe("Traces aren't reaching Observe");
  });

  it("drops a failing reason that is not safe to show", () => {
    expect(
      observeLinkState({
        observe: {
          link: "failing",
          projectId: null,
          linkError: { message: "connect ECONNREFUSED 10.0.0.4:8000" },
        },
      }),
    ).toEqual({ kind: "failing", projectId: null, reason: null });
    expect(
      observeLinkState({
        observe: { link: "failing", linkError: "OMEGA_RELAY_TOKEN missing" },
      }).reason,
    ).toBeNull();
  });

  it("reads off, no relay, a linked link without a project and an unknown link as not linked", () => {
    expect(observeLinkState({ observe: { link: "off" } })).toEqual({
      kind: "unlinked",
    });
    expect(observeLinkState({ observe: null })).toEqual({ kind: "unlinked" });
    expect(observeLinkState({})).toEqual({ kind: "unlinked" });
    expect(observeLinkState(null)).toEqual({ kind: "unlinked" });
    expect(
      observeLinkState({ observe: { link: "linked", projectId: null } }),
    ).toEqual({ kind: "unlinked" });
    expect(observeLinkState({ observe: { link: "mystery" } })).toEqual({
      kind: "unlinked",
    });
    expect(OBSERVE_NOT_LINKED).toBe("Not linked");
  });
});
