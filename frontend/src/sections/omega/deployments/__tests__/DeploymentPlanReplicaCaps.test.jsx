import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";

import { DEPLOYMENT_TIER_LIMITS } from "src/sections/settings/PricingV3/constants";

import ScalingControlsSection from "../components/ScalingControlsSection";
import {
  DEFAULT_SCALING,
  DEFAULT_UNKNOWN_DEPLOYMENT_PLAN,
  PLAN_LABELS,
  PLAN_MAX_REPLICAS,
  clampReplicaCountToCap,
  defaultScalingFor,
  effectiveReplicaCap,
  isGrandfatheredReplicaCap,
  isUnlimitedReplicaCap,
  normalizeDeploymentPlan,
  planMaxReplicasFor,
  replicaCapOf,
  scalingProblems,
} from "../lib/scalingTracing";
import { TIER_ROWS } from "../new/AnyAgentFrameworkPanel";
import { settingsProblems } from "../lib/settingsForm";
import { extractWorkspacePlan } from "../lib/useDeploymentPlan";

const theme = createTheme();
const defaultScalingForPlan = (plan) =>
  defaultScalingFor(replicaCapOf({ plan }));

function renderScaling(props) {
  return render(
    <ThemeProvider theme={theme}>
      <ScalingControlsSection {...props} />
    </ThemeProvider>,
  );
}

describe("Deployment replica caps aligned with DEPLOYMENT_TIER_LIMITS", () => {
  it("derives PLAN_MAX_REPLICAS directly from DEPLOYMENT_TIER_LIMITS", () => {
    expect(PLAN_MAX_REPLICAS.dev).toBe(DEPLOYMENT_TIER_LIMITS.developer.maxReplicas);
    expect(PLAN_MAX_REPLICAS.developer).toBe(2);
    expect(PLAN_MAX_REPLICAS.free).toBe(2);
    expect(PLAN_MAX_REPLICAS.startup).toBe(DEPLOYMENT_TIER_LIMITS.team.maxReplicas);
    expect(PLAN_MAX_REPLICAS.team).toBe(10);
    expect(PLAN_MAX_REPLICAS.business).toBe(DEPLOYMENT_TIER_LIMITS.business.maxReplicas);
    expect(PLAN_MAX_REPLICAS.business).toBe(50);
    expect(PLAN_MAX_REPLICAS.enterprise).toBe("unlimited");
    expect(PLAN_MAX_REPLICAS.custom).toBe("unlimited");
  });

  it("normalizes plan aliases including dev, startup, and custom", () => {
    expect(normalizeDeploymentPlan("dev")).toBe("developer");
    expect(normalizeDeploymentPlan("developer")).toBe("developer");
    expect(normalizeDeploymentPlan("free")).toBe("developer");
    expect(normalizeDeploymentPlan("startup")).toBe("team");
    expect(normalizeDeploymentPlan("payg")).toBe("team");
    expect(normalizeDeploymentPlan("team")).toBe("team");
    expect(normalizeDeploymentPlan("boost")).toBe("business");
    expect(normalizeDeploymentPlan("scale")).toBe("business");
    expect(normalizeDeploymentPlan("business")).toBe("business");
    expect(normalizeDeploymentPlan("enterprise")).toBe("enterprise");
    expect(normalizeDeploymentPlan("custom")).toBe("enterprise");
    expect(planMaxReplicasFor("dev")).toBe(2);
    expect(planMaxReplicasFor("startup")).toBe(10);
    expect(planMaxReplicasFor("business")).toBe(50);
    expect(planMaxReplicasFor("custom")).toBe("unlimited");
  });

  it("handles unlimited caps cleanly in validation and clamping", () => {
    expect(isUnlimitedReplicaCap("unlimited")).toBe(true);
    expect(isUnlimitedReplicaCap(50)).toBe(false);
    expect(clampReplicaCountToCap(42, "unlimited")).toBe(42);
    expect(clampReplicaCountToCap(42, 10)).toBe(10);

    expect(
      scalingProblems({ ...DEFAULT_SCALING, maxReplicas: 500 }, { plan: "enterprise" }),
    ).toEqual({});
    expect(
      scalingProblems({ ...DEFAULT_SCALING, maxReplicas: 500 }, { plan: "custom" }),
    ).toEqual({});
    expect(
      scalingProblems({ ...DEFAULT_SCALING, maxReplicas: 500 }, { planCap: "unlimited" }),
    ).toEqual({});

    expect(
      scalingProblems({ ...DEFAULT_SCALING, maxReplicas: 3 }, { plan: "dev" }),
    ).toEqual({ maxReplicas: "Exceeds plan cap of 2 replicas." });
    expect(
      scalingProblems({ ...DEFAULT_SCALING, maxReplicas: 11 }, { plan: "startup" }),
    ).toEqual({ maxReplicas: "Exceeds plan cap of 10 replicas." });
    expect(
      scalingProblems({ ...DEFAULT_SCALING, maxReplicas: 50 }, { plan: "business" }),
    ).toEqual({});
    expect(
      scalingProblems({ ...DEFAULT_SCALING, maxReplicas: 51 }, { plan: "business" }),
    ).toEqual({ maxReplicas: "Exceeds plan cap of 50 replicas." });
  });

  it("forwards workspace plan from settingsProblems to scalingProblems", () => {
    const base = {
      name: "demo-agent",
      rows: [],
      secretRefs: [],
      studio: false,
      scaling: { ...DEFAULT_SCALING, maxReplicas: 40 },
    };
    expect(settingsProblems({ ...base, plan: "team" }).ok).toBe(false);
    expect(settingsProblems({ ...base, plan: "business" }).ok).toBe(true);
    expect(settingsProblems({ ...base, plan: "enterprise" }).ok).toBe(true);
  });

  it("extracts active plan from plans-and-addons payloads", () => {
    expect(
      extractWorkspacePlan({
        current_plan: "free",
        tiers: [
          { key: "free", is_current: false },
          { key: "business", is_current: true },
        ],
      }),
    ).toBe("business");
    expect(extractWorkspacePlan({ plan_v2: "startup" })).toBe("startup");
    expect(extractWorkspacePlan({ current_plan: "custom" })).toBe("custom");
    expect(extractWorkspacePlan(null)).toBeNull();
  });

  it("omits max attribute and avoids NaN on enterprise unlimited cap in ScalingControlsSection", () => {
    const onChange = vi.fn();
    renderScaling({
      value: { ...DEFAULT_SCALING, minReplicas: 2, maxReplicas: 5 },
      plan: "enterprise",
      onChange,
    });

    const minInput = screen.getByTestId("scaling-min-replicas");
    const maxInput = screen.getByTestId("scaling-max-replicas");
    expect(minInput).not.toHaveAttribute("max");
    expect(maxInput).not.toHaveAttribute("max");
    expect(
      screen.getByText("Unlimited replicas for this workspace"),
    ).toBeInTheDocument();

    fireEvent.change(minInput, { target: { value: "12" } });
    expect(onChange).toHaveBeenCalledWith(
      expect.objectContaining({ minReplicas: 12, maxReplicas: 12 }),
    );
  });

  it("enforces developer (2) and business (50) caps in ScalingControlsSection", () => {
    const onChange = vi.fn();
    const { rerender } = renderScaling({
      value: { ...DEFAULT_SCALING, minReplicas: 0, maxReplicas: 2 },
      plan: "dev",
      onChange,
    });
    expect(screen.getByTestId("scaling-max-replicas")).toHaveAttribute("max", "2");
    expect(screen.getByText("Up to 2 replicas for this workspace")).toBeInTheDocument();

    rerender(
      <ThemeProvider theme={theme}>
        <ScalingControlsSection
          value={{ ...DEFAULT_SCALING, minReplicas: 1, maxReplicas: 40 }}
          plan="business"
          onChange={onChange}
        />
      </ThemeProvider>,
    );
    expect(screen.getByTestId("scaling-max-replicas")).toHaveAttribute("max", "50");
    expect(screen.getByText("Up to 50 replicas for this workspace")).toBeInTheDocument();
  });

  it("clamps initial default scaling maxReplicas to plan cap so developer workspaces open valid", () => {
    for (const devAlias of ["dev", "developer", "free"]) {
      const devDefault = defaultScalingForPlan(devAlias);
      expect(devDefault.maxReplicas).toBe(2);
      expect(devDefault.minReplicas).toBe(0);
      expect(scalingProblems(devDefault, { plan: devAlias })).toEqual({});
      expect(
        settingsProblems({
          name: "dev-agent",
          rows: [],
          secretRefs: [],
          studio: false,
          scaling: devDefault,
          plan: devAlias,
        }).ok,
      ).toBe(true);
    }

    expect(defaultScalingForPlan("team").maxReplicas).toBe(DEFAULT_SCALING.maxReplicas);
    expect(defaultScalingForPlan("business").maxReplicas).toBe(DEFAULT_SCALING.maxReplicas);
    expect(defaultScalingForPlan("enterprise").maxReplicas).toBe(DEFAULT_SCALING.maxReplicas);

    renderScaling({
      value: undefined,
      plan: "developer",
      onChange: vi.fn(),
    });
    expect(screen.getByTestId("scaling-max-replicas")).toHaveValue(2);
    expect(screen.queryByText(/Exceeds plan cap/i)).toBeNull();
  });

  it("derives wizard TIER_ROWS directly from DEPLOYMENT_TIER_LIMITS without drift", () => {
    const byTier = Object.fromEntries(
      TIER_ROWS.map((row) => [row.tier.toLowerCase(), row]),
    );
    expect(byTier.developer.replicas).toBe(
      `${DEPLOYMENT_TIER_LIMITS.developer.minReplicas}→${DEPLOYMENT_TIER_LIMITS.developer.maxReplicas}`,
    );
    expect(byTier.team.replicas).toBe(
      `${DEPLOYMENT_TIER_LIMITS.team.minReplicas}→${DEPLOYMENT_TIER_LIMITS.team.maxReplicas}`,
    );
    expect(byTier.business.replicas).toBe(
      `${DEPLOYMENT_TIER_LIMITS.business.minReplicas}→${DEPLOYMENT_TIER_LIMITS.business.maxReplicas}`,
    );
    expect(byTier.enterprise.replicas).toBe(
      `${DEPLOYMENT_TIER_LIMITS.enterprise.minReplicas}→${DEPLOYMENT_TIER_LIMITS.enterprise.maxReplicas}`,
    );
  });

  it("allows existing deployments grandfathered above the new cap to load, lower, or save minReplicas without raising further", () => {
    expect(isGrandfatheredReplicaCap(10, 25)).toBe(true);
    expect(isGrandfatheredReplicaCap(10, 10)).toBe(false);
    expect(isGrandfatheredReplicaCap("unlimited", 500)).toBe(false);
    expect(effectiveReplicaCap(10, 25)).toBe(25);
    expect(effectiveReplicaCap(10, 8)).toBe(10);
    expect(effectiveReplicaCap("unlimited", 25)).toBe("unlimited");

    // Keeping grandfathered maxReplicas=25 on Team (new cap 10) stays valid
    expect(
      scalingProblems(
        { ...DEFAULT_SCALING, minReplicas: 0, maxReplicas: 25 },
        { plan: "team", existingMaxReplicas: 25 },
      ),
    ).toEqual({});

    // Lowering toward the plan cap (25 -> 15) stays valid
    expect(
      scalingProblems(
        { ...DEFAULT_SCALING, minReplicas: 1, maxReplicas: 15 },
        { plan: "team", existingMaxReplicas: 25 },
      ),
    ).toEqual({});

    // Raising above the grandfathered value (25 -> 26) is rejected
    expect(
      scalingProblems(
        { ...DEFAULT_SCALING, minReplicas: 1, maxReplicas: 26 },
        { plan: "team", existingMaxReplicas: 25 },
      ),
    ).toEqual({
      maxReplicas:
        "Exceeds plan cap of 10 replicas (existing deployment is grandfathered at 25).",
    });

    // Redeploy settingsProblems preserves grandfathered maxReplicas when passed
    expect(
      settingsProblems({
        name: "legacy-agent",
        rows: [],
        secretRefs: [],
        studio: false,
        scaling: { ...DEFAULT_SCALING, maxReplicas: 25 },
        plan: "team",
        existingMaxReplicas: 25,
      }).ok,
    ).toBe(true);

    // New deployment without existingMaxReplicas still enforces strict cap of 10
    expect(
      settingsProblems({
        name: "new-agent",
        rows: [],
        secretRefs: [],
        studio: false,
        scaling: { ...DEFAULT_SCALING, maxReplicas: 25 },
        plan: "team",
      }).ok,
    ).toBe(false);

    // ScalingControlsSection renders grandfathered helper text, max=25, and enables Save on minReplicas edit
    const onSave = vi.fn();
    renderScaling({
      value: { ...DEFAULT_SCALING, minReplicas: 0, maxReplicas: 25 },
      plan: "team",
      grandfatheredMaxReplicas: 25,
      dirty: true,
      onChange: vi.fn(),
      onSave,
    });
    expect(screen.getByTestId("scaling-max-replicas")).toHaveAttribute("max", "25");
    expect(
      screen.getByText(/Grandfathered at 25 replicas \(plan cap: 10\)/i),
    ).toBeInTheDocument();
    const saveBtn = screen.getByTestId("scaling-save-btn");
    expect(saveBtn).not.toBeDisabled();
    fireEvent.click(saveBtn);
    expect(onSave).toHaveBeenCalledWith(
      expect.objectContaining({ minReplicas: 0, maxReplicas: 25 }),
    );
  });

  it("normalizes all canonical and legacy tier aliases matching server-side limits", () => {
    const aliasMatrix = [
      ["dev", "developer", 2, "Developer"],
      ["developer", "developer", 2, "Developer"],
      ["free", "developer", 2, "Developer"],
      ["pro", "team", 10, "Team"],
      ["payg", "team", 10, "Team"],
      ["startup", "team", 10, "Team"],
      ["team", "team", 10, "Team"],
      ["pro_plus", "business", 50, "Business"],
      ["boost", "business", 50, "Business"],
      ["scale", "business", 50, "Business"],
      ["business", "business", 50, "Business"],
      ["business_security", "business", 50, "Business"],
      ["enterprise", "enterprise", "unlimited", "Enterprise"],
      ["contract", "enterprise", "unlimited", "Enterprise"],
      ["byoc", "enterprise", "unlimited", "Enterprise"],
      ["custom", "enterprise", "unlimited", "Enterprise"],
    ];

    for (const [raw, canonical, cap, label] of aliasMatrix) {
      expect(normalizeDeploymentPlan(raw)).toBe(canonical);
      expect(normalizeDeploymentPlan(`  ${raw.toUpperCase()}  `)).toBe(canonical);
      expect(planMaxReplicasFor(raw)).toBe(cap);
      expect(PLAN_LABELS[canonical]).toBe(label);
    }
    expect(PLAN_MAX_REPLICAS.pro).toBe(10);
    expect(PLAN_MAX_REPLICAS.pro_plus).toBe(50);
    expect(PLAN_MAX_REPLICAS.contract).toBe("unlimited");
    expect(PLAN_MAX_REPLICAS.byoc).toBe("unlimited");
  });

  it("fails safe to developer (2 replicas) instead of team on missing or unknown plans", () => {
    expect(DEFAULT_UNKNOWN_DEPLOYMENT_PLAN).toBe("developer");

    for (const unknown of [undefined, "", "   ", "mystery-tier", "legacy_v0", 123]) {
      expect(normalizeDeploymentPlan(unknown)).toBe("developer");
      expect(planMaxReplicasFor(unknown)).toBe(2);
      expect(defaultScalingForPlan(unknown)).toMatchObject({
        minReplicas: 0,
        maxReplicas: 2,
      });
      expect(
        scalingProblems({ ...DEFAULT_SCALING, maxReplicas: 3 }, { plan: unknown }),
      ).toEqual({ maxReplicas: "Exceeds plan cap of 2 replicas." });
      expect(
        scalingProblems({ ...DEFAULT_SCALING, maxReplicas: 2 }, { plan: unknown }),
      ).toEqual({});
    }

    // Omitting plan entirely also fails safe to developer (2), never team (10)
    expect(scalingProblems({ ...DEFAULT_SCALING, maxReplicas: 3 })).toEqual({
      maxReplicas: "Exceeds plan cap of 2 replicas.",
    });
    expect(scalingProblems({ ...DEFAULT_SCALING, maxReplicas: 2 })).toEqual({});

    const { rerender } = renderScaling({
      value: undefined,
      onChange: vi.fn(),
    });
    expect(screen.getByTestId("scaling-max-replicas")).toHaveValue(2);
    expect(screen.getByTestId("scaling-max-replicas")).toHaveAttribute("max", "2");
    expect(
      screen.getByText("Up to 2 replicas for this workspace"),
    ).toBeInTheDocument();

    rerender(
      <ThemeProvider theme={theme}>
        <ScalingControlsSection
          value={{ ...DEFAULT_SCALING, minReplicas: 0, maxReplicas: 3 }}
          plan="unknown-tier"
          onChange={vi.fn()}
        />
      </ThemeProvider>,
    );
    expect(screen.getByTestId("scaling-max-replicas")).toHaveAttribute("max", "2");
    expect(
      screen.getByText("Exceeds plan cap of 2 replicas."),
    ).toBeInTheDocument();
  });

  it("extracts tier fallback field in extractWorkspacePlan", () => {
    expect(extractWorkspacePlan({ tier: "team" })).toBe("team");
    expect(extractWorkspacePlan({ plan: "enterprise" })).toBe("enterprise");
    expect(extractWorkspacePlan({})).toBeNull();
  });
});
