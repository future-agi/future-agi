import React from "react";
import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, within } from "src/utils/test-utils";

import AddOnsSection, { AddOnDialog } from "../AddOnsSection";
import { resolveCatalogAddons, SECURITY_PACK_ADDON } from "../hostedSandboxPricing";

describe("AddOnsSection — Pricing V2 Dedicated Warm Pool copy (C0897)", () => {
  it("renders honest Dedicated Warm Pool copy with zero legacy '+50 concurrent sandboxes' concurrency-tax text", () => {
    const onRequest = vi.fn();
    render(
      <AddOnsSection
        plan="team"
        securityPackActive={false}
        warmPools={0}
        warmPoolPurchaseEnabled
        onRequest={onRequest}
      />,
    );

    const card = screen.getByTestId("burst-pack-card");
    expect(card).toHaveTextContent("Dedicated Warm Pool");
    expect(card).toHaveTextContent(
      "Reserves 50 warm-pool isolated containers per pack · elastic burst concurrency is included on your plan ($0 slot fee)",
    );
    expect(card).toHaveTextContent("+$200/mo");
    expect(card.textContent).not.toMatch(/\+50 concurrent sandboxes/i);
    expect(card.textContent).not.toMatch(/concurrency limit/i);

    fireEvent.click(
      within(card).getByRole("button", { name: "Add Dedicated Warm Pool" }),
    );
    expect(onRequest).toHaveBeenCalledWith({
      addon: "concurrency_burst_pack",
      action: "add",
    });
  });

  it("displays active warm-pool isolated container totals from warmPools / burstPacks without concurrency-tax wording", () => {
    const onRequest = vi.fn();
    render(
      <AddOnsSection
        plan="business"
        securityPackActive={false}
        warmPools={2}
        onRequest={onRequest}
      />,
    );

    const card = screen.getByTestId("burst-pack-card");
    expect(card).toHaveTextContent("Active × 2");
    expect(card).toHaveTextContent("2 pools · 100 warm-pool isolated containers · $400/mo");
    expect(card.textContent).not.toMatch(/concurrent sandboxes/i);

    fireEvent.click(
      within(card).getByRole("button", { name: "Remove Dedicated Warm Pool" }),
    );
    expect(onRequest).toHaveBeenCalledWith({
      addon: "concurrency_burst_pack",
      action: "remove",
    });
  });

  it("overlays live pricing_v2 catalog values while preserving Dedicated Warm Pool copy", () => {
    render(
      <AddOnsSection
        plan="team"
        securityPackActive={false}
        warmPools={0}
        pricingV2={{
          burst_pack_sandboxes: 75,
          addons: [
            {
              key: "sandbox_burst",
              display_name: "Dedicated Warm Pool",
              monthly_usd: 250,
              sandboxes_per_pack: 75,
              max_quantity: 10,
            },
          ],
        }}
        warmPoolPurchaseEnabled
        onRequest={vi.fn()}
      />,
    );

    const card = screen.getByTestId("burst-pack-card");
    expect(card).toHaveTextContent("Dedicated Warm Pool");
    expect(card).toHaveTextContent("Reserves 75 warm-pool isolated containers per pack");
    expect(card).toHaveTextContent("+$250/mo");
    expect(card).toHaveTextContent("stackable up to 10 packs");
    expect(card.textContent).not.toMatch(/concurrent sandboxes/i);
  });

  it("confirms adding and removing a Dedicated Warm Pool without concurrency-tax copy", () => {
    const onConfirm = vi.fn();
    const { rerender } = render(
      <AddOnDialog
        request={{ addon: "concurrency_burst_pack", action: "add" }}
        plan="team"
        warmPools={0}
        loading={false}
        onClose={vi.fn()}
        onConfirm={onConfirm}
      />,
    );

    expect(screen.getByText("Add Dedicated Warm Pool ($200/mo)")).toBeInTheDocument();
    const addDialog = screen.getByTestId("addon-dialog");
    expect(addDialog).toHaveTextContent(
      "Reserves 50 warm-pool isolated containers on your Team plan (elastic burst concurrency is already included at $0 slot fee).",
    );
    expect(addDialog.textContent).not.toMatch(/concurrent sandboxes/i);
    expect(addDialog.textContent).not.toMatch(/concurrency limit/i);

    rerender(
      <AddOnDialog
        request={{ addon: "concurrency_burst_pack", action: "remove" }}
        plan="business"
        warmPools={2}
        loading={false}
        onClose={vi.fn()}
        onConfirm={onConfirm}
      />,
    );

    expect(screen.getByText("Remove Dedicated Warm Pool?")).toBeInTheDocument();
    const removeDialog = screen.getByTestId("addon-dialog");
    expect(removeDialog).toHaveTextContent(
      "Your dedicated warm pool drops by 50 isolated containers now (elastic burst concurrency remains included at $0 slot fee).",
    );
    expect(removeDialog).toHaveTextContent("1 pool (50 warm-pool isolated containers, $200.00/mo)");
    expect(removeDialog.textContent).not.toMatch(/concurrent sandboxes/i);
    expect(removeDialog.textContent).not.toMatch(/concurrency limit/i);
  });

  it("omits unshipped SCIM from Security Pack card/dialogs and explains immediate removal with proration", () => {
    const onRequest = vi.fn();
    render(
      <AddOnsSection
        plan="business"
        securityPackActive
        warmPools={0}
        onRequest={onRequest}
      />,
    );

    const card = screen.getByTestId("security-pack-card");
    expect(card).toHaveTextContent("SAML SSO");
    expect(card.textContent).not.toMatch(/\bSCIM\b/i);

    const { rerender } = render(
      <AddOnDialog
        request={{ addon: "security_pack", action: "add" }}
        plan="business"
        warmPools={0}
        loading={false}
        onClose={vi.fn()}
        onConfirm={vi.fn()}
      />,
    );
    const addDialog = screen.getByTestId("addon-dialog");
    expect(addDialog.textContent).not.toMatch(/\bSCIM\b/i);

    rerender(
      <AddOnDialog
        request={{ addon: "security_pack", action: "remove" }}
        plan="business"
        warmPools={0}
        loading={false}
        onClose={vi.fn()}
        onConfirm={vi.fn()}
      />,
    );
    const removeDialog = screen.getByTestId("addon-dialog");
    expect(removeDialog).toHaveTextContent(/turn off immediately/i);
    expect(removeDialog).toHaveTextContent(/prorated on your next invoice/i);
    expect(removeDialog.textContent).not.toMatch(/\bSCIM\b/i);
    expect(removeDialog.textContent).not.toMatch(/end of.*billing period/i);
  });

  it("does not advertise IP allow-listing, which no Security Pack entitlement enforces", () => {
    render(
      <AddOnsSection
        plan="business"
        securityPackActive
        warmPools={0}
        onRequest={vi.fn()}
      />,
    );
    expect(screen.getByTestId("security-pack-card").textContent).not.toMatch(
      /allow-?list/i,
    );
    expect(SECURITY_PACK_ADDON.bullets.join(" ")).not.toMatch(/allow-?list/i);

    const { rerender } = render(
      <AddOnDialog
        request={{ addon: "security_pack", action: "add" }}
        plan="business"
        warmPools={0}
        loading={false}
        onClose={vi.fn()}
        onConfirm={vi.fn()}
      />,
    );
    expect(screen.getByTestId("addon-dialog")).toHaveTextContent(
      "Adds SAML single sign-on, a HIPAA BAA, custom roles, PII masking and audit-log export to your Business plan.",
    );
    expect(screen.getByTestId("addon-dialog").textContent).not.toMatch(
      /allow-?list/i,
    );

    rerender(
      <AddOnDialog
        request={{ addon: "security_pack", action: "remove" }}
        plan="business"
        warmPools={0}
        loading={false}
        onClose={vi.fn()}
        onConfirm={vi.fn()}
      />,
    );
    expect(screen.getByTestId("addon-dialog")).toHaveTextContent(
      "SAML SSO, the HIPAA BAA, custom roles, PII masking, and audit-log export turn off immediately.",
    );
    expect(screen.getByTestId("addon-dialog").textContent).not.toMatch(
      /allow-?list/i,
    );

    const entitledPricingV2 = {
      addons: [
        {
          key: "security_pack",
          monthly_usd: 250,
          features: ["saml_sso", "ip_allowlist"],
        },
      ],
    };
    expect(
      resolveCatalogAddons(entitledPricingV2).securityPack.bullets.join(" "),
    ).toMatch(/IP allow-list/);

    rerender(
      <AddOnDialog
        request={{ addon: "security_pack", action: "add" }}
        plan="business"
        warmPools={0}
        pricingV2={entitledPricingV2}
        loading={false}
        onClose={vi.fn()}
        onConfirm={vi.fn()}
      />,
    );
    expect(screen.getByTestId("addon-dialog")).toHaveTextContent(
      "IP allow-listing",
    );
  });
});

describe("AddOnsSection — warm pool is not sold until reservations work (OME-1592)", () => {
  const UNAVAILABLE =
    "Dedicated Warm Pool reservations are temporarily unavailable. Elastic burst concurrency is included on your plan ($0 slot fee).";

  it("fails closed: with no purchase flag the warm pool cannot be added", () => {
    const onRequest = vi.fn();
    render(
      <AddOnsSection
        plan="team"
        securityPackActive={false}
        warmPools={0}
        onRequest={onRequest}
      />,
    );

    const card = screen.getByTestId("burst-pack-card");
    expect(
      within(card).queryByRole("button", { name: "Add Dedicated Warm Pool" }),
    ).not.toBeInTheDocument();
    expect(
      within(card).getByRole("button", { name: "Unavailable" }),
    ).toBeDisabled();
    expect(card).toHaveTextContent(UNAVAILABLE);
    expect(onRequest).not.toHaveBeenCalled();
  });

  it("follows the live catalog entry's purchase_enabled flag", () => {
    const liveCatalog = (purchaseEnabled) => ({
      addons: [
        {
          key: "sandbox_burst",
          display_name: "Dedicated Warm Pool",
          features: { purchase_enabled: purchaseEnabled },
        },
      ],
    });
    const { rerender } = render(
      <AddOnsSection
        plan="business"
        securityPackActive={false}
        warmPools={0}
        pricingV2={liveCatalog(false)}
        onRequest={vi.fn()}
      />,
    );
    let card = screen.getByTestId("burst-pack-card");
    expect(
      within(card).queryByRole("button", { name: "Add Dedicated Warm Pool" }),
    ).not.toBeInTheDocument();
    expect(card).toHaveTextContent(UNAVAILABLE);

    rerender(
      <AddOnsSection
        plan="business"
        securityPackActive={false}
        warmPools={0}
        pricingV2={liveCatalog(true)}
        onRequest={vi.fn()}
      />,
    );
    card = screen.getByTestId("burst-pack-card");
    expect(
      within(card).getByRole("button", { name: "Add Dedicated Warm Pool" }),
    ).toBeEnabled();
    expect(card.textContent).not.toContain(UNAVAILABLE);
  });

  it("keeps Remove working for an active pool but offers no Add another while purchase is off", () => {
    const onRequest = vi.fn();
    render(
      <AddOnsSection
        plan="business"
        securityPackActive={false}
        warmPools={2}
        warmPoolPurchaseEnabled={false}
        onRequest={onRequest}
      />,
    );

    const card = screen.getByTestId("burst-pack-card");
    expect(
      within(card).queryByRole("button", { name: "Add Dedicated Warm Pool" }),
    ).not.toBeInTheDocument();
    fireEvent.click(
      within(card).getByRole("button", { name: "Remove Dedicated Warm Pool" }),
    );
    expect(onRequest).toHaveBeenCalledWith({
      addon: "concurrency_burst_pack",
      action: "remove",
    });
  });
});
