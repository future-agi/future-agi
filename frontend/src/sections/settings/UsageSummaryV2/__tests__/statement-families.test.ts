import { describe, expect, it } from "vitest";
import {
  STATEMENT_FAMILIES,
  buildStatement,
  familyForDimension,
  groupInvoiceLines,
  isListedByDefault,
  readsInFamilies,
  sharedAllowanceFor,
  type InvoiceLine,
} from "../statement-families";
import { CATALOG_DIMENSIONS, catalogMeter } from "./price-catalog.fixture";

const catalogIds = CATALOG_DIMENSIONS.map(([id]) => id);

describe("statement families", () => {
  it("are the ten of the statement, in order", () => {
    expect(
      STATEMENT_FAMILIES.map((f) => [f.label, f.dimensions.length]),
    ).toEqual([
      ["Compute", 6],
      ["GPU Compute", 9],
      ["Storage & Retention", 8],
      ["Network & Operations", 9],
      ["Observability", 5],
      ["Evaluation & Protection", 3],
      ["AI & Memory", 4],
      ["Simulation & Training", 4],
      ["Vendor Pass-Through", 2],
      ["Prepaid Managed Usage", 1],
    ]);
  });

  it("hold each of the 51 catalog dimensions exactly once and nothing else", () => {
    expect(new Set(catalogIds).size).toBe(51);
    const listed = STATEMENT_FAMILIES.flatMap((f) => [...f.dimensions]);
    expect([...listed].sort()).toEqual([...catalogIds].sort());
    catalogIds.forEach((id) => {
      const homes = STATEMENT_FAMILIES.filter((f) => f.dimensions.includes(id));
      expect(homes, id).toHaveLength(1);
      expect(familyForDimension(id), id).toBe(homes[0]);
    });
  });

  it.each(["vcpu_hours", "ram_gib_hours"])(
    "groups Performance %s with Standard and shares the deployment allowance",
    (unit) => {
      const performance = `sandbox_perf_${unit}`;
      expect(familyForDimension(performance).key).toBe("compute");
      const pool = sharedAllowanceFor(performance);
      expect(pool).not.toBeNull();
      expect(pool).toBe(sharedAllowanceFor(`sandbox_${unit}`));
      expect(pool).toBe(sharedAllowanceFor(`deployment_${unit}`));
    },
  );

  it("settle as the catalog does", () => {
    CATALOG_DIMENSIONS.forEach(([id, , meter, settlement]) => {
      const expected =
        settlement === "prepaid_only"
          ? "prepaid"
          : meter === "passthrough"
            ? "passthrough"
            : "eligible";
      expect(familyForDimension(id).settlement, id).toBe(expected);
    });
  });

  it.each(["sandbox_quantum_hours", "", null, undefined, 7, "constructor"])(
    "keep a meter this build does not know apart: %s",
    (key) => {
      expect(familyForDimension(key).key).toBe("unrecognized");
    },
  );

  it("keep the cost of an unknown meter in the statement", () => {
    const { families } = buildStatement([
      catalogMeter("a_52nd_dimension", { estimated_cost: 3.5 }),
      catalogMeter("kv_commands", { estimated_cost: 1 }),
    ]);
    expect(families.map((f) => [f.key, f.subtotal])).toEqual([
      ["network_operations", 1],
      ["unrecognized", 3.5],
    ]);
  });

  it.each([null, undefined, [], [null]])("take an empty reply: %s", (dims) => {
    expect(buildStatement(dims as never).families).toEqual([]);
  });
});

describe("which meters are listed by default", () => {
  it("leaves out every catalog meter without usage", () => {
    const { families, hiddenMeters } = buildStatement(
      catalogIds.map((id) => catalogMeter(id, { free_allowance: 10 })),
    );
    // All but the prepaid one, which is no row of the statement.
    expect(hiddenMeters).toBe(50);
    expect(families.flatMap((f) => f.listed)).toEqual([]);
  });

  it("leaves out meters that are never charged, even when used", () => {
    [
      "sandbox_minutes",
      "gateway_exact_cache_hits",
      "gateway_requests",
      "tracing_events",
      "voice_sim_minutes",
      "ai_credits",
      "storage",
      "text_sim_tokens",
    ].forEach((id) =>
      expect(
        isListedByDefault(catalogMeter(id, { current_usage: 9 })),
        id,
      ).toBe(false),
    );
    expect(
      isListedByDefault(
        catalogMeter("setup_helper_runs", {
          current_usage: 60,
          free_allowance: 50,
        }),
      ),
    ).toBe(false);
  });

  it("never leaves out a charge, whatever the meter", () => {
    catalogIds.forEach((id) =>
      expect(
        isListedByDefault(catalogMeter(id, { estimated_cost: 0.01 })),
        id,
      ).toBe(true),
    );
  });

  it("lists use inside a free allowance", () => {
    expect(
      isListedByDefault(
        catalogMeter("sandbox_vcpu_hours", {
          current_usage: 4,
          free_allowance: 10,
        }),
      ),
    ).toBe(true);
  });
});

describe("which plans read in families", () => {
  const storage = (free_allowance: number) =>
    catalogMeter("storage", { current_usage: 5, free_allowance });
  it.each([
    ["a current plan", { is_pricing_v2: true, dimensions: [storage(0)] }, true],
    ["one without meters", { is_pricing_v2: true }, true],
    [
      "a kept free plan",
      { is_pricing_v2: true, dimensions: [storage(50)] },
      false,
    ],
    ["an older paid plan", { dimensions: [storage(0)] }, false],
    ["no reply", undefined, false],
  ])("%s", (_name, overview, expected) => {
    expect(readsInFamilies(overview)).toBe(expected);
  });
});

describe("invoice lines", () => {
  const usage = (dimension: string, amount: number | string) => ({
    line_type: "usage",
    dimension,
    amount,
  });

  it("groups usage and keeps the other lines, with nothing lost", () => {
    const lines = [
      { line_type: "platform_fee", dimension: null, amount: 29 },
      usage("sandbox_vcpu_hours", "4.80000000"),
      usage("deployment_vcpu_hours", 0.48),
      usage("model_passthrough_usd", 5),
      usage("a_52nd_dimension", 1),
      { line_type: "credit", dimension: "sandboxes", amount: -2 },
    ];
    const grouped = groupInvoiceLines(lines);
    expect(grouped?.families.map((g) => g.family.key)).toEqual([
      "compute",
      "vendor_passthrough",
      "unrecognized",
    ]);
    expect(grouped?.families[0].subtotal).toBeCloseTo(5.28, 6);
    expect(grouped?.other).toEqual([lines[0], lines[5]]);
  });

  it.each<[string, InvoiceLine[] | undefined]>([
    ["of an older plan", [usage("storage", 50), usage("tracing_events", 13)]],
    [
      "of the payment provider",
      [{ line_type: "usage", dimension: null, amount: 5 }],
    ],
    ["that are missing", undefined],
  ])("leaves lines %s as they are", (_name, lines) => {
    expect(groupInvoiceLines(lines)).toBeNull();
  });
});
