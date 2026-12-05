import { describe, expect, it } from "vitest";

import { CLI_031_COMMANDS, commandsFor, fill, RL_COMMANDS } from "../rlCli";

describe("rlCli", () => {
  it("never calls a fagi rl command working today", () => {
    RL_COMMANDS.filter((c) => c.cmd.startsWith("fagi rl")).forEach((c) => expect(c.status, c.id).toBe("planned"));
  });

  it("marks fagi sim run --split as planned", () => {
    const split = RL_COMMANDS.filter((c) => /fagi sim run .*--split/.test(c.cmd));
    expect(split.length).toBeGreaterThan(0);
    split.forEach((c) => expect(c.status, c.id).toBe("planned"));
  });

  it("starts every working command with a 0.3.1 command name", () => {
    RL_COMMANDS.filter((c) => c.status === "works").forEach((c) =>
      expect(
        CLI_031_COMMANDS.some((name) => c.cmd.startsWith(name)),
        c.cmd,
      ).toBe(true),
    );
  });

  it("fills the environment, suite and exam keys, and leaves unknowns visible", () => {
    const filled = fill("fagi sim run --env ENV_ID --suite SUITE_VERSION_ID EXAM_SCENARIOS --yes --wait", {
      envId: "env-1",
      suiteVersionId: "suite-9",
      examKeys: ["k1", "k2"],
    });
    expect(filled).toBe("fagi sim run --env env-1 --suite suite-9 --scenario k1 --scenario k2 --yes --wait");
    expect(fill("fagi sim scenarios show --env ENV_ID SCENARIO_KEY", { envId: "env-1" })).toBe(
      "fagi sim scenarios show --env env-1 SCENARIO_KEY",
    );
  });

  it("groups a step's commands works, then in review, then planned", () => {
    expect(commandsFor("train", { envId: "e" }).map((g) => g.status)).toEqual(["works", "planned"]);
    expect(commandsFor("train", { envId: "e" })[0].commands).toHaveLength(6);
  });
});
