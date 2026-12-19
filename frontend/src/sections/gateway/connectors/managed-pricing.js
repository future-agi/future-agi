// Display helpers for backend-supplied managed connector pricing.
// Pricing always comes from the catalog API (`provider.managed_pricing` or
// `app.managed_pricing`); never fall back to a client-side rate table.

export const MANAGED_PRICE_UNAVAILABLE_LABEL = "Price unavailable";

export function resolveManagedPricing(app, provider) {
  return provider?.managed_pricing || app?.managed_pricing || null;
}

export function formatManagedPrice(pricing) {
  if (!pricing || typeof pricing !== "object") return null;
  const raw = Number(pricing.billed_usd_per_unit);
  if (!Number.isFinite(raw) || raw < 0) return null;
  const formatted =
    raw === 0
      ? "$0"
      : raw >= 0.01
        ? `$${raw.toFixed(4).replace(/0+$/, "").replace(/\.$/, "")}`
        : `$${raw.toFixed(6).replace(/0+$/, "").replace(/\.$/, "")}`;
  const unit = String(pricing.unit || "call").trim();
  return `${formatted} / ${unit}`;
}
