import { describe, expect, it } from "vitest";
import { stripArchiveExtension } from "../uploadKind";

describe("stripArchiveExtension", () => {
  it.each([
    ["my-agent.zip", "my-agent"],
    ["MY-AGENT.ZIP", "MY-AGENT"],
    ["my-agent.tar.gz", "my-agent"],
    ["my-agent.TGZ", "my-agent"],
    ["my-agent.v2.zip", "my-agent.v2"],
    ["my-agent", "my-agent"],
    [".zip", ""],
    ["", ""],
    [null, ""],
  ])("turns %j into %j", (input, expected) => {
    expect(stripArchiveExtension(input)).toBe(expected);
  });
});
