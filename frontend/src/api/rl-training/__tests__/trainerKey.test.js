import { describe, expect, it } from "vitest";
import { trainerKeyBody } from "../trainerKey";

describe("trainer key", () => {
  it("binds the key to the environment only when asked", () => {
    expect(
      trainerKeyBody("env-1", { keyName: "k", scope: "workspace" }),
    ).toEqual({
      key_name: "k",
      type: "rl_trainer",
    });
    expect(
      trainerKeyBody("env-1", { keyName: "k", scope: "environment" }),
    ).toEqual({
      key_name: "k",
      type: "rl_trainer",
      simulation_environment_id: "env-1",
    });
  });
});
