import React from "react";
import PropTypes from "prop-types";
import { Alert } from "@mui/material";

// The cards the gateway reports as near stale (inside the 14-day lead before
// the 90-day cutoff) or stale, each with the sentence the banner shows.
export function priceCardWarnings(expiry) {
  if (!Array.isArray(expiry)) return [];
  return expiry
    .filter((card) => card && (card.stale || card.near_stale))
    .map((card) => {
      const provider = card.provider || "unknown provider";
      const asOf = card.as_of || "unknown date";
      if (card.stale) {
        return {
          provider,
          severity: "error",
          text: `The ${provider} price card (prices as of ${asOf}) is stale. Its models are not available on Future AGI credits until the card is re-verified.`,
        };
      }
      const days = Number(card.days_until_stale);
      const when =
        Number.isFinite(days) && days >= 0
          ? `in ${days} ${days === 1 ? "day" : "days"}`
          : "soon";
      return {
        provider,
        severity: "warning",
        text: `The ${provider} price card (prices as of ${asOf}) goes stale ${when}. Re-verify its prices before then, or its models stop being available on Future AGI credits.`,
      };
    });
}

// Warns on the Models page before a bundled price card goes stale and drops
// its models from managed routing.
export default function PriceCardExpiryBanner({ expiry }) {
  const warnings = priceCardWarnings(expiry);
  if (!warnings.length) return null;
  return warnings.map((w) => (
    <Alert
      key={w.provider}
      severity={w.severity}
      data-testid="price-card-expiry-banner"
    >
      {w.text}
    </Alert>
  ));
}

PriceCardExpiryBanner.propTypes = { expiry: PropTypes.array };
