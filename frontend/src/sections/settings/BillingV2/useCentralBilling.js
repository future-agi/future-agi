import { endpoints } from "src/utils/axios";
import { useAuthContext } from "src/auth/hooks";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";
import { isGatewayControlHidden } from "src/sections/gateway/shell/page-status";

import { useGatewayCreditSummary } from "./gateway-credits/api";

// Credit surfaces share this availability check. Only organization billing
// administrators request the ledger; a cloud workspace administrator can
// still use platform billing without making a credit request.
const CREDITS_HIDDEN = isGatewayControlHidden("managedCredits");

// New managed-credit surfaces require explicit organization enablement.
// Credit history and deployment purchasing capability do not enable a wallet.
export function hasEnabledCredits(summary) {
  return summary?.enabled === true;
}

// On Cloud Billing, any org with platform billing enabled or a recorded credit
// balance/grant (such as $10 signup + $10 card credits) should see its wallet,
// Add credits action, and Credit activity tab even before opting into managed models.
export function hasPlatformWallet(summary, isCloud) {
  if (hasEnabledCredits(summary)) return true;
  if (!summary || typeof summary !== "object") return false;
  if (summary.wallet_enabled === true && isCloud) return true;
  if (!isCloud) return false;
  const granted = Number(summary.granted_usd || 0);
  const available = Number(summary.available_usd || 0);
  return (
    summary.billing_available === true ||
    (Number.isFinite(granted) && granted > 0) ||
    (Number.isFinite(available) && available > 0)
  );
}

// Shared visibility predicate for GatewayCreditsSection and CreditActivity:
// visible whenever managed models are opted in, the backend marks the org's
// wallet active (`wallet_enabled`), Cloud billing is installed (`billing_available`),
// or a Cloud org holds signup/card credits or balance.
export function hasVisibleWallet(summary, isCloud = false) {
  if (!summary || typeof summary !== "object") return false;
  if (summary.enabled === true || summary.wallet_enabled === true) return true;
  if (summary.billing_available === true) return true;
  if (!isCloud) return false;
  const granted = Number(summary.granted_usd || 0);
  const available = Number(summary.available_usd || 0);
  return (
    (Number.isFinite(granted) && granted > 0) ||
    (Number.isFinite(available) && available > 0)
  );
}

function isLedgerUnavailable(error) {
  const status = error?.statusCode ?? error?.response?.status;
  const data = error?.response?.data ?? error;
  if (data?.code === "billing_unavailable") {
    // The summary uses this same 503 code for dependency failures. Only the
    // missing-ledger reply proves absence; an operation failure needs Retry.
    return (
      status === 501 ||
      (status === 503 &&
        data.result ===
          "The managed credit ledger is not installed in this build.")
    );
  }
  // Older callers represented the unsupported-ledger signal as an Error.
  // Never treat a generic 503 carrying this message as proof of absence.
  return (
    error instanceof Error &&
    error.message === "billing_unavailable" &&
    !error.response &&
    (status === undefined || status === 501)
  );
}

/**
 * Whether the org has a central billing page: on cloud (the platform plan),
 * or wherever the gateway's managed-credit ledger answers (self-hosted EE
 * included). A failed read keeps the link available for recovery, without
 * enabling a wallet. `enabled` gates the ledger read, so pages that never
 * show the link do not ask.
 */
function resolveMode({ isCloud, isLoading }) {
  const hasDeploymentInfoEndpoint = Boolean(
    endpoints?.settings?.v2?.deploymentInfo,
  );
  return {
    isCloud: hasDeploymentInfoEndpoint ? isCloud : true,
    isLoading: hasDeploymentInfoEndpoint && isLoading,
  };
}

export function useCentralBilling({ enabled = true } = {}) {
  const { isCloud, isLoading: modeLoading } = resolveMode(useDeploymentMode());
  const { user } = useAuthContext();
  const hasManagedCreditsEndpoint = Boolean(
    endpoints?.gateway?.managedCredits,
  );
  const askLedger =
    enabled &&
    !CREDITS_HIDDEN &&
    hasManagedCreditsEndpoint &&
    ["Owner", "Admin"].includes(user?.organization_role);
  const credits = useGatewayCreditSummary({ enabled: askLedger });
  const ledgerUnavailable =
    credits.isError && isLedgerUnavailable(credits.error);
  const creditsAvailable =
    askLedger && !ledgerUnavailable && hasEnabledCredits(credits.data);
  const platformWalletAvailable =
    askLedger && !ledgerUnavailable && hasPlatformWallet(credits.data, isCloud);
  const creditsError = Boolean(
    askLedger &&
      !ledgerUnavailable &&
      (credits.isError ||
        (credits.isSuccess && typeof credits.data?.enabled !== "boolean")),
  );
  return {
    isCloud,
    credits: creditsAvailable ? credits.data : null,
    creditsAvailable,
    platformWalletAvailable,
    creditsError,
    retryCredits: credits.refetch,
    creditsRetrying: credits.isFetching,
    visible: isCloud || creditsAvailable || creditsError,
    isLoading: modeLoading || (askLedger && credits.isLoading),
  };
}
