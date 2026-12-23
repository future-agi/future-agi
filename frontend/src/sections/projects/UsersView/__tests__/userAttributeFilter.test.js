import { describe, expect, it } from "vitest";
import {
  filterSupportedUsersAttributes,
  filterSupportedUsersCustomColumns,
  isUnsupportedUsersAttributeKey,
} from "../userAttributeFilter";

describe("Observe Users custom column attribute filter", () => {
  it("excludes payload-heavy prefixes rejected by GET /tracer/users/", () => {
    expect(isUnsupportedUsersAttributeKey("input.value")).toBe(true);
    expect(isUnsupportedUsersAttributeKey("output.value")).toBe(true);
    expect(
      isUnsupportedUsersAttributeKey("llm.input_messages.0.message.content"),
    ).toBe(true);
    expect(
      isUnsupportedUsersAttributeKey("llm.output_messages.0.message.content"),
    ).toBe(true);
    expect(isUnsupportedUsersAttributeKey("raw.request")).toBe(true);
  });

  it("excludes reserved skill file-read evidence keys while preserving lookalikes", () => {
    expect(isUnsupportedUsersAttributeKey("fi.skill.files_read")).toBe(true);
    expect(isUnsupportedUsersAttributeKey("fi.skill.files_read.ordinal")).toBe(
      true,
    );
    expect(isUnsupportedUsersAttributeKey("x.fi.skill.files_read")).toBe(true);
    expect(isUnsupportedUsersAttributeKey("x.fi.skill.files_read.path")).toBe(
      true,
    );
    expect(isUnsupportedUsersAttributeKey("x.fi.skill.files_reader")).toBe(
      false,
    );
    expect(isUnsupportedUsersAttributeKey("fi.x.skill.files_read")).toBe(false);
  });

  it("allows standard custom user and span attribute keys", () => {
    expect(isUnsupportedUsersAttributeKey("user.tier")).toBe(false);
    expect(isUnsupportedUsersAttributeKey("sim.tier")).toBe(false);
    expect(isUnsupportedUsersAttributeKey("custom.org_plan")).toBe(false);
  });

  it("filters both string and object attribute inventory entries", () => {
    const filtered = filterSupportedUsersAttributes([
      "input.value",
      "user.tier",
      { key: "llm.input_messages.0.message.content", type: "string" },
      { key: "sim.tier", type: "string" },
      { key: "raw.body", type: "string" },
      { key: "fi.skill.files_read.ordinal", type: "number" },
    ]);
    expect(filtered).toEqual(["user.tier", { key: "sim.tier", type: "string" }]);
  });

  it("drops unsupported persisted custom columns from localStorage or saved views", () => {
    const cleaned = filterSupportedUsersCustomColumns([
      { id: "input.value", groupBy: "Custom Columns", isVisible: true },
      { id: "output.value", groupBy: "Custom Columns", isVisible: true },
      { id: "user.tier", groupBy: "Custom Columns", isVisible: true },
      {
        id: "llm.output_messages.0.message.content",
        groupBy: "Custom Columns",
        isVisible: true,
      },
      { id: "sim.tier", groupBy: "Custom Columns", isVisible: true },
    ]);
    expect(cleaned.map((col) => col.id)).toEqual(["user.tier", "sim.tier"]);
  });
});
