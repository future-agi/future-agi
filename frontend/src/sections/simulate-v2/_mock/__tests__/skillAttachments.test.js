import { describe, expect, it } from "vitest";
import { attachmentsAt } from "../skillLibrary";
import { rollbackVersionRecord } from "../../agents/versionRelease";

const att = (skillId, ref) => ({ skillId, ref, at: "2026-12-04T10:00:00Z" });
const agent = (versions) => ({ key: "agent-x", versions });

describe("library skills belong to an agent version", () => {
  const v4 = { label: "v4", createdAt: "2026-12-01T00:00:00Z" };
  const v5 = {
    label: "v5",
    createdAt: "2026-12-04T10:00:00Z",
    libraryAttachments: [att("lib-escalate", "production")],
  };
  const v6 = { label: "v6", createdAt: "2026-12-04T11:00:00Z" };

  it("a version carries its own list; later versions inherit it", () => {
    const a = agent([v4, v5, v6]);
    expect(attachmentsAt({}, a, "v5")).toHaveLength(1);
    expect(attachmentsAt({}, a, "v6")).toHaveLength(1);
  });

  it("a version made before any attach has none", () => {
    const a = agent([v4, v5]);
    expect(attachmentsAt({ skillAttachments: {} }, a, "v4")).toEqual([]);
  });

  it("rolling back to a version without skills brings back none", () => {
    const back = rollbackVersionRecord(agent([v4, v5]), "v4");
    expect(back.libraryAttachments).toEqual([]);
    expect(attachmentsAt({}, agent([v4, v5, back]), back.label)).toEqual([]);
  });

  it("rolling back to an attached version brings its skills back", () => {
    const v7 = {
      label: "v6",
      createdAt: "2026-12-04T12:00:00Z",
      libraryAttachments: [],
    };
    const back = rollbackVersionRecord(agent([v4, v5, v7]), "v5");
    expect(back.libraryAttachments).toEqual(v5.libraryAttachments);
  });
});
