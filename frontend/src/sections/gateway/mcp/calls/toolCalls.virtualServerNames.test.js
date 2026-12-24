import { describe, expect, it } from "vitest";

import { virtualServerNames } from "./toolCalls";

describe("virtualServerNames", () => {
  it("names a server by its stored id, with its title or else its name", () => {
    const names = virtualServerNames({
      virtual_servers: {
        support: { id: "vs_1", title: "Support agent" },
        ops: { id: "vs_2" },
        blank: { id: "vs_3", title: "   " },
      },
    });
    expect(names.vs_1).toBe("Support agent");
    expect(names.vs_2).toBe("ops");
    expect(names.vs_3).toBe("blank");
  });

  it("still resolves a server by its name when it has a stored id", () => {
    const names = virtualServerNames({
      virtual_servers: { support: { id: "vs_1", title: "Support agent" } },
    });
    expect(names.support).toBe("Support agent");
  });

  it("knows a server with no stored id by its name", () => {
    const names = virtualServerNames({
      virtual_servers: { support: { title: "Support agent" }, ops: {} },
    });
    expect(names.support).toBe("Support agent");
    expect(names.ops).toBe("ops");
  });

  it("keeps another server's stored id over a name that equals it", () => {
    const names = virtualServerNames({
      virtual_servers: {
        first: { title: "First", id: "second" },
        second: { title: "Second" },
      },
    });
    expect(names.second).toBe("First");
  });

  it("is empty without servers", () => {
    expect(virtualServerNames(undefined)).toEqual({});
    expect(virtualServerNames({ virtual_servers: null })).toEqual({});
  });
});
