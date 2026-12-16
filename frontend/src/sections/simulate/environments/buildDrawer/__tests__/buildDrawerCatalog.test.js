import { describe, expect, it } from "vitest";
import {
  CATALOG_ITEMS,
  CATALOG_TABS,
  CODE_SECTIONS,
  FRAMEWORK_ITEMS,
  connectItemsFor,
  connectNoteFor,
  searchCatalog,
} from "../buildDrawerCatalog";

const inTab = (tab) => CATALOG_ITEMS.filter((it) => it.tab === tab);

describe("build drawer catalog", () => {
  it("lists only the ways live in prod across the three tabs", () => {
    expect(CATALOG_TABS.map((t) => t.id)).toEqual(["code", "hosted", "other"]);
    expect(inTab("code").map((it) => it.id)).toEqual(["github", "upload"]);
    expect(inTab("hosted").map((it) => it.id)).toEqual(["vapi", "retell"]);
    expect(inTab("other").map((it) => it.id)).toEqual([
      "livekit",
      "phone",
      "chat_endpoint",
      "cua_endpoint",
      "url_to_gym",
    ]);
  });

  it("offers only the ways with a connector for the agent type", () => {
    const ids = (modality) => connectItemsFor(modality).map((it) => it.id);
    expect(ids("text")).toEqual([
      "github",
      "upload",
      "retell",
      "chat_endpoint",
      "cua_endpoint",
    ]);
    expect(ids("voice")).toEqual([
      "github",
      "upload",
      "vapi",
      "retell",
      "livekit",
      "phone",
    ]);
  });

  it("describes only platform-initiated calls for the voice phone option", () => {
    const phone = connectItemsFor("voice").find((it) => it.id === "phone");
    expect(phone.setup.panel).toBe("phone");
    expect(phone.next).toMatch(/we can call it/i);
    expect(phone.next).not.toMatch(/test number/i);
  });

  it("opens a setup for every way in", () => {
    for (const it of CATALOG_ITEMS) expect(it.setup?.panel).toBeTruthy();
  });

  it("builds for real only from the sources the build API supports", () => {
    const live = CATALOG_ITEMS.filter((it) => !it.setup.uiOnly).map(
      (it) => it.id,
    );
    expect(live.sort()).toEqual(
      [
        "chat_endpoint",
        "cua_endpoint",
        "github",
        "livekit",
        "phone",
        "retell",
        "upload",
        "url_to_gym",
        "vapi",
      ].sort(),
    );
  });

  it("puts every code item in a known section", () => {
    const sections = CODE_SECTIONS.map((s) => s.id);
    for (const it of inTab("code")) expect(sections).toContain(it.section);
    expect(inTab("code").filter((it) => it.section === "sdk")).toHaveLength(0);
  });

  it("gives ids once", () => {
    const ids = CATALOG_ITEMS.map((it) => it.id);
    expect(new Set(ids).size).toBe(ids.length);
  });

  it("searches names and keywords, trimmed and case-insensitive", () => {
    expect(searchCatalog(CATALOG_ITEMS, "  VAPI ").map((it) => it.id)).toEqual([
      "vapi",
    ]);
    expect(searchCatalog(CATALOG_ITEMS, "folder").map((it) => it.id)).toEqual([
      "upload",
    ]);
    expect(searchCatalog(CATALOG_ITEMS, "   ")).toBe(CATALOG_ITEMS);
  });

  it("offers folder uploads without promising archive selection", () => {
    expect(CATALOG_ITEMS.find((item) => item.id === "upload").name).toBe(
      "Upload a folder",
    );
    expect(searchCatalog(CATALOG_ITEMS, "zip")).toEqual([]);
  });

  it("keeps em dashes out of the copy", () => {
    const copy = [
      ...CATALOG_ITEMS.flatMap((it) => [it.name, it.next]),
      ...CODE_SECTIONS.flatMap((s) => [s.title, s.line]),
    ].filter(Boolean);
    for (const text of copy) expect(text).not.toMatch(/—/);
  });

  it("offers Vapi for voice agents only, and says why for chat", () => {
    const ids = (modality) => connectItemsFor(modality).map((it) => it.id);
    expect(ids("voice")).toContain("vapi");
    expect(ids("text")).not.toContain("vapi");
    expect(ids("text")).toContain("retell");
    expect(connectNoteFor("text")).toBe(
      "Vapi chat agents can't be connected yet.",
    );
    expect(connectNoteFor("voice")).toBeNull();
    expect(connectNoteFor(null)).toBeNull();
  });

  it("says only the name on SDK rows", () => {
    for (const it of inTab("code").filter((i) => i.section === "sdk"))
      expect(it.next).toBeUndefined();
  });

  it("lists all 23 SDK frameworks with unique fw-* ids and no em dashes", () => {
    expect(FRAMEWORK_ITEMS).toHaveLength(23);
    const ids = FRAMEWORK_ITEMS.map((it) => it.id);
    expect(new Set(ids).size).toBe(23);
    for (const id of ids) expect(id.startsWith("fw-")).toBe(true);
    expect(ids).toContain("fw-langchain");
    expect(ids).toContain("fw-deepagents");
    for (const it of FRAMEWORK_ITEMS) expect(it.name).not.toMatch(/—/);
  });
});
