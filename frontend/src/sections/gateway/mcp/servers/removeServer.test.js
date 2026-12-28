import { describe, expect, it } from "vitest";

import { removeServerMessage, virtualServersWith } from "./removeServer";

const mcp = {
  virtual_servers: {
    desk: { title: "Support desk", members: ["docs", "github@work"] },
    all: { members: ["github", "docs"] },
    odd: { title: "Odd", members: "github" },
    gone: null,
  },
};

describe("removing a server that virtual servers have", () => {
  it("finds them by the server and by an account of it", () => {
    expect(virtualServersWith(mcp, "github")).toEqual(["all", "Support desk"]);
    expect(virtualServersWith(mcp, "git")).toEqual([]);
    expect(virtualServersWith(undefined, "github")).toEqual([]);
  });

  it("says what stops and what stays", () => {
    const plain = removeServerMessage("github");
    expect(plain).toBe(
      'This removes "github" from the saved configuration and revokes its stored credentials.',
    );
    expect(removeServerMessage("github", ["Support desk"])).toBe(
      `${plain} The virtual server "Support desk" has it and stops serving its tools. Its name stays there, so a new server with this ID would be served at once.`,
    );
    expect(removeServerMessage("github", ["A", "B", "C", "D", "E"])).toContain(
      'The virtual servers "A", "B", "C" and 2 more have it and stop serving',
    );
  });
});
