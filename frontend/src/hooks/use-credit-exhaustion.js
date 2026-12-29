import { useCallback, useState } from "react";
import { useNavigate } from "react-router-dom";
import { paths } from "src/routes/paths";
import { trackPostHogEvent } from "src/utils/PostHog/posthog";

const CREDIT_ERROR_CODES = [
  "FREE_TIER_LIMIT",
  "DEVELOPER_CREDITS_EXHAUSTED",
  "BUDGET_PAUSED",
  "ENTITLEMENT_LIMIT",
  "ENTITLEMENT_DENIED",
  "PAYMENT_REQUIRED",
];

/**
 * Extract the billing/usage error code from an API error.
 *
 * The axios layer spreads the response body onto the rejected error, so the
 * backend envelope's top-level `code` ("FREE_TIER_LIMIT", …) is what arrives
 * here, with nested `result` shapes as fallbacks. There is deliberately no
 * `error.errorCode` read: the axios layer never sets that field, so keying
 * off it (the previous implementation) matched nothing for real responses.
 */
function extractCreditErrorCode(error) {
  if (!error) return undefined;
  return (
    error.code ||
    error.error_code ||
    error.result?.error_code ||
    error.result?.errorCode
  );
}

/**
 * Check if an API error is a credit/usage exhaustion error.
 */
export function isCreditExhaustionError(error) {
  if (!error) return false;
  return (
    error.statusCode === 402 ||
    CREDIT_ERROR_CODES.includes(extractCreditErrorCode(error))
  );
}

/**
 * Normalize a credit exhaustion API error into the shape
 * CreditExhaustionBanner reads (camelCase `errorCode`, `currentUsage`, …).
 * `errorCode` comes from the same lookup as isCreditExhaustionError, so the
 * banner's "Usage paused by budget" / "Payment required" titles see the code
 * the backend actually sent.
 */
export function toCreditExhaustion(error) {
  return {
    ...error,
    errorCode: extractCreditErrorCode(error),
    currentUsage: error.current_usage,
    upgradeCta: error.upgrade_cta,
    result: error.result || error.reason,
  };
}

/**
 * Reusable hook for handling credit exhaustion errors from API calls.
 *
 * Usage:
 *   const { exhaustionError, handleError, handleUpgradeClick, handleDismiss } =
 *     useCreditExhaustion({ feature: "evals" });
 *
 *   // In mutation onError or catch block:
 *   if (!handleError(err)) {
 *     enqueueSnackbar(err.message, { variant: "error" });
 *   }
 *
 *   // In render:
 *   <CreditExhaustionBanner error={exhaustionError} onUpgrade={handleUpgradeClick} onDismiss={handleDismiss} />
 *
 * @param {Object} options
 * @param {string} options.feature - Feature name for analytics segmentation (e.g., "evals", "gateway")
 * @param {boolean} options.openUpgradeInNewTab - Open the pricing page in a new tab instead of navigating away
 */
export function useCreditExhaustion({
  feature = "unknown",
  openUpgradeInNewTab = false,
} = {}) {
  const navigate = useNavigate();
  const [exhaustionError, setExhaustionError] = useState(null);

  const handleError = useCallback(
    (error) => {
      if (isCreditExhaustionError(error)) {
        const exhaustion = toCreditExhaustion(error);
        setExhaustionError(exhaustion);
        trackPostHogEvent("credits_nudge_shown", {
          feature,
          error_code: extractCreditErrorCode(exhaustion),
          dimension: exhaustion.dimension ?? error.dimension,
          current_usage: exhaustion.currentUsage ?? error.currentUsage,
          limit: exhaustion.limit ?? error.limit,
        });
        return true;
      }
      return false;
    },
    [feature],
  );

  const handleUpgradeClick = useCallback(() => {
    // Budgets and the spend limit are on the Billing page, not on Plans & Pricing.
    const route =
      extractCreditErrorCode(exhaustionError) === "BUDGET_PAUSED"
        ? paths.dashboard.settings.billing
        : paths.dashboard.settings.pricing;
    // The route is a frontend concern; don't accept a URL from the
    // server — it can rot when routes move, and would be an open-redirect
    // if an attacker-controlled string ever landed in the payload.
    trackPostHogEvent("credits_upgrade_clicked", {
      feature,
      error_code: extractCreditErrorCode(exhaustionError),
      target_plan: exhaustionError?.upgradeCta?.plan,
    });
    if (openUpgradeInNewTab) {
      window.open(route, "_blank", "noopener,noreferrer");
    } else {
      navigate(route);
    }
    setExhaustionError(null);
  }, [exhaustionError, feature, navigate, openUpgradeInNewTab]);

  const handleDismiss = useCallback(() => {
    trackPostHogEvent("credits_nudge_dismissed", {
      feature,
      error_code: extractCreditErrorCode(exhaustionError),
    });
    setExhaustionError(null);
  }, [exhaustionError, feature]);

  const clearError = useCallback(() => {
    setExhaustionError(null);
  }, []);

  return {
    exhaustionError,
    isExhausted: !!exhaustionError,
    handleError,
    handleUpgradeClick,
    handleDismiss,
    clearError,
  };
}
