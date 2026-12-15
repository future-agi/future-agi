import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import process from "node:process";
import { afterEach, describe, expect, it } from "vitest";
import { absentTemplates } from "../absentPathGuard";
import { setLaunchOverrideForTest } from "../launchSwitch";
import { MADE_REAL, MADE_REAL_PATHS } from "../madeReal";
import { datasetAccessOffered } from "src/sections/common/Collab/routeOffer";
import { correctionsEnabled } from "src/sections/develop-detail/Review/correctionsGate";
import { NEW_SLOTS, blockEntries } from "./registryClaims";
import {
  SPECS_NOT_IN_TREE,
  UNPROVEN_CLAIMS,
  WALK_SPECS,
  specDefects,
  walkSpecViolations,
} from "./madeRealWalkSpecs";

// A MADE_REAL claim says a surface is accepted. It must cite a walk whose
// spec is final, not a draft or test.fixme (OME-1662).

const SOURCE = readFileSync(
  resolve(process.cwd(), "src/launch/madeReal.js"),
  "utf8",
);
const ENTRIES = NEW_SLOTS.flatMap((slot) =>
  ["claims", "paths"].flatMap((kind) =>
    blockEntries(SOURCE, slot, kind).map((e) => ({ slot, kind, ...e })),
  ),
);

afterEach(() => setLaunchOverrideForTest(null));

describe("walk spec check", () => {
  const entry = {
    slot: "RES",
    kind: "claims",
    value: "exp.leaderboards",
    walk: "DSX-WALK-RES-66",
  };
  const readOnly = (files) => (rel) => files[rel] ?? null;

  it("flags a draft spec and a test.fixme spec", () => {
    expect(specDefects("// Draft until a managed run is retained.")).toEqual([
      "draft",
    ]);
    expect(
      specDefects("test.fixme('EXP-E2E-008 wizard', async () => {})"),
    ).toEqual(["fixme"]);
    expect(specDefects("test.describe.fixme('walk', () => {})")).toEqual([
      "fixme",
    ]);
    expect(specDefects("test('DSX-WALK-RES-66', async () => {})")).toEqual([]);
  });

  it("fails a claim whose bound spec is a draft or test.fixme", () => {
    const spec = WALK_SPECS["DSX-WALK-RES-66"];
    const draft = readOnly({ [spec]: "// Draft until a managed run.\n" });
    expect(walkSpecViolations([entry], { read: draft })).toEqual([
      { ...entry, spec, reason: "draft" },
    ]);
    const fixme = readOnly({ [spec]: "test.fixme('walk', async () => {});" });
    expect(walkSpecViolations([entry], { read: fixme })).toEqual([
      { ...entry, spec, reason: "fixme" },
    ]);
  });

  it("fails a claim whose spec is missing unless its walk is listed as not in the tree", () => {
    const none = readOnly({});
    expect(walkSpecViolations([entry], { read: none })).toEqual([
      { ...entry, reason: "missing-spec" },
    ]);
    expect(
      walkSpecViolations([entry], { read: none, notInTree: [entry.walk] }),
    ).toEqual([]);
  });

  it("reads a listed walk's spec once it lands", () => {
    const spec = WALK_SPECS["DSX-WALK-RES-66"];
    const draft = readOnly({ [spec]: "// Draft until a managed run.\n" });
    expect(
      walkSpecViolations([entry], { read: draft, notInTree: [entry.walk] }),
    ).toEqual([{ ...entry, spec, reason: "draft" }]);
  });

  it("passes a claim whose bound spec is final", () => {
    const spec = `e2e/flows/dsx-walks/${entry.value}.spec.ts`;
    const final = readOnly({ [spec]: "test('DSX-WALK-RES-66', () => {});" });
    expect(walkSpecViolations([entry], { read: final })).toEqual([]);
  });

  it("fails an entry with no walk id", () => {
    expect(
      walkSpecViolations([{ ...entry, walk: null }], { read: readOnly({}) }),
    ).toEqual([{ ...entry, walk: null, reason: "no-walk" }]);
  });
});

describe("MADE_REAL as committed", () => {
  it("parses every claim and path with its walk id", () => {
    for (const slot of NEW_SLOTS) {
      const of = (kind) =>
        ENTRIES.filter((e) => e.slot === slot && e.kind === kind).map(
          (e) => e.value,
        );
      expect(of("claims"), slot).toEqual([...MADE_REAL[slot]]);
      expect(of("paths"), slot).toEqual([...MADE_REAL_PATHS[slot]]);
    }
  });

  it("cites a final walk spec for every claim and path", () => {
    expect(walkSpecViolations(ENTRIES)).toEqual([]);
  });

  it("keeps the not-in-tree list to walks still cited, without the unproven ones", () => {
    const cited = new Set(ENTRIES.map((e) => e.walk));
    expect(SPECS_NOT_IN_TREE.filter((w) => !cited.has(w))).toEqual([]);
    expect([...SPECS_NOT_IN_TREE].sort()).toEqual([...SPECS_NOT_IN_TREE]);
    expect(new Set(SPECS_NOT_IN_TREE).size).toBe(SPECS_NOT_IN_TREE.length);
    for (const { walk } of UNPROVEN_CLAIMS)
      expect(SPECS_NOT_IN_TREE).not.toContain(walk);
  });
});

describe("surfaces without a proven walk are not claimed", () => {
  const claimed = new Set(Object.values(MADE_REAL).flat());
  const backed = new Set(Object.values(MADE_REAL_PATHS).flat());

  it.each(UNPROVEN_CLAIMS)("$id ($walk) is not claimed", ({ id, paths }) => {
    expect(claimed.has(id)).toBe(false);
    for (const path of paths) expect(backed.has(path), path).toBe(false);
  });

  it("keeps their paths on the absent list", () => {
    const absent = absentTemplates();
    for (const { paths } of UNPROVEN_CLAIMS)
      for (const path of paths) expect(absent, path).toContain(path);
  });

  it("offers neither corrections nor the dataset access read in a launch build", () => {
    setLaunchOverrideForTest({ launch: true, showUnreleased: false });
    expect(correctionsEnabled()).toBe(false);
    expect(datasetAccessOffered()).toBe(false);
  });
});
