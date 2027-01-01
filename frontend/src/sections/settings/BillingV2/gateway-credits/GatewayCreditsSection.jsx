import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import Alert from "@mui/material/Alert";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import Divider from "@mui/material/Divider";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";

import Section from "src/components/section";
import { ClosableDialog } from "src/components/custom-dialog";
import { useDeploymentMode } from "src/hooks/useDeploymentMode";

import { reloadReasonText } from "../reloadReason";
import {
  chargedCardGone,
  earlierReloadOn,
  useReloadSettings,
} from "../reloadSettings";
import { hasVisibleWallet } from "../useCentralBilling";
import { useGatewayCreditSummary } from "./api";
import AutoReloadForm from "./AutoReloadForm";
import {
  AUTO_RELOAD_NOT_RUNNING_TEXT,
  AUTO_RELOAD_UNAVAILABLE_TEXT,
  autoReloadUnavailable,
  EARLIER_RELOAD_STATUS,
} from "./autoReloadConsent";
import CreditLedger from "./CreditLedger";
import CreditStatement from "./CreditStatement";
import TopUpDialog from "./TopUpDialog";
import { CREDITS_ANCHOR } from "./links";
import { lowBalanceStatus } from "./lowBalanceAlert";
import { moneySign } from "src/sections/common/format/money";
import { balanceTooltip, formatAmount, formatBalance } from "./format";
import { useCheckoutReturn } from "./useCheckoutReturn";

const CREDITS_TEXT =
  "1 credit = $1. Pays for Future AGI models as you use them, and for platform usage above your monthly commitment when the month closes.";

const GATEWAY_WARNINGS = {
  syncing:
    "The gateway is receiving this balance now; its live figures appear in a moment.",
  unreachable:
    "The gateway's live balance could not be read. The balance shown is the ledger's, which is the record.",
  managed_models_disabled:
    "The gateway serves no Future AGI models right now, so no credit is spent on them. Your credits still pay for platform usage.",
};

// At or below zero the gateway refuses Future AGI model calls (402
// managed_credits_exhausted). "Empty", not "used up": an org never credited
// is at zero too. The next step
// this deployment allows: Add credits where it sells credit, else a grant,
// which only the deployment's staff or gateway administrator can make.
const OUT_OF_CREDIT = {
  buy: "Your Future AGI credit balance is empty. The gateway refuses requests to Future AGI models until credit is added; select Add credits to top up. Requests through your own provider keys are not affected.",
  grant:
    "Your Future AGI credit balance is empty. The gateway refuses requests to Future AGI models until credit is added; ask the administrator of this deployment to add credit. Requests through your own provider keys are not affected.",
};

// Back from checkout, the landing read answers "pending" alike for an unpaid
// session and for a paid one not yet credited, so this says only that the
// payment is being confirmed, never whether it was taken.
const CONFIRMING =
  "Confirming your payment. Your balance updates here once the top-up is credited.";

function Figure({ label, value, caption, title, large = false }) {
  return (
    <Box sx={{ minWidth: 0 }}>
      <Typography typography="s2" color="text.secondary">
        {label}
      </Typography>
      <Typography
        typography={large ? "m1" : "m3"}
        fontWeight={large ? "fontWeightMedium" : "fontWeightRegular"}
        color="text.primary"
        noWrap
        title={title || undefined}
      >
        {value}
      </Typography>
      {caption && (
        <Typography typography="s2" color="text.secondary">
          {caption}
        </Typography>
      )}
    </Box>
  );
}

Figure.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  caption: PropTypes.node,
  title: PropTypes.string,
  large: PropTypes.bool,
};

// One line saying what the saved low-balance and auto-reload settings do,
// read from the summary. Two things are not in it and come from `answer`, cloud
// billing's own: that the card a reload charges is gone, and a reload from
// before these settings. Nothing here is a default.
function autoReloadStatus(summary, answer) {
  const reload = summary.auto_reload || {};
  const cardGone = reload.enabled === true && chargedCardGone(answer);
  if (autoReloadUnavailable(summary)) {
    return reload.enabled === true
      ? AUTO_RELOAD_NOT_RUNNING_TEXT
      : AUTO_RELOAD_UNAVAILABLE_TEXT;
  }
  if (earlierReloadOn(answer, reload.enabled === true)) {
    // Its amount fills the balance up to a level, so no figure is named here.
    return (
      reloadReasonText(answer.idle_reason, {
        enabled: true,
        canTurnOn: false,
      }) || EARLIER_RELOAD_STATUS
    );
  }
  const reason = reloadReasonText(
    cardGone ? "payment_method_removed" : reload.disabled_reason,
    { enabled: reload.enabled === true && !cardGone, canTurnOn: false },
  );
  if (reason) return reason;
  if (reload.enabled === true) {
    const amount = reload.amount_usd;
    const threshold = reload.threshold_usd;
    return amount != null && threshold != null
      ? `Auto-reload on · adds ${formatAmount(amount)} when the balance is at or below ${formatAmount(threshold)}`
      : "Auto-reload on";
  }
  return "Auto-reload off";
}

// AI Gateway credits, inside the central Settings > Billing page: the
// managed-credit balance from the ledger (the record) and the gateway, a
// top-up through the existing checkout where this build can sell credit, the
// low-balance and auto-reload settings, the ledger and the monthly statement.
//
// variant="summary" is the cloud Billing page's Credits column: the balance,
// Add credits and a one-line auto-reload status whose Edit opens the settings
// form in a dialog. The ledger and statement then live in the page's Credit
// activity tab (CreditActivity). Either variant is the page's only owner of
// the checkout return and of the credits anchor.
export default function GatewayCreditsSection({ variant = "full" }) {
  const titleId = useId();
  const [topUpOpen, setTopUpOpen] = useState(false);
  const [settingsOpen, setSettingsOpen] = useState(false);
  const { isCloud } = useDeploymentMode();
  const { data: summary, isError } = useGatewayCreditSummary();
  const { confirming } = useCheckoutReturn();
  // Also asked while the summary says off: an earlier reload may be on.
  const reloadCanRun =
    !autoReloadUnavailable(summary) &&
    (summary?.auto_reload?.enabled === true ||
      summary?.billing_available === true);
  const { data: reload } = useReloadSettings({ enabled: reloadCanRun });

  if (isError || !hasVisibleWallet(summary, isCloud)) return null;

  const canBuy = summary.billing_available === true;
  const managedModelsOptedIn = summary.enabled === true;
  // On self-hosted deployments with managed models opted in but no gateway
  // managed providers configured, pause credit purchase. On Cloud billing
  // wallets (where credits also fund signup/card grants and platform usage
  // even before opting into managed models), keep Add credits reachable.
  const purchasePaused =
    summary.gateway_warning === "managed_models_disabled" &&
    managedModelsOptedIn &&
    summary.wallet_enabled !== true &&
    !isCloud;
  const pending = Number(summary.pending_settlement_usd || 0);
  // A build that sells no credit states no minimum top-up (nothing
  // gimmicky), and its credit was only granted.
  const fourth = pending > 0 || canBuy;
  // The ledger's exact balance, not a missing one. While the gateway serves
  // no Future AGI models its warning already says no credit is spent.
  const available =
    summary.available_usd == null || summary.available_usd === ""
      ? NaN
      : Number(summary.available_usd);
  const noManagedModelsServed =
    summary.gateway_warning === "managed_models_disabled";
  const outOfCredit =
    Number.isFinite(available) &&
    available <= 0 &&
    !purchasePaused &&
    !noManagedModelsServed;
  // Saved as on, but no automatic reload runs in this build: say so here
  // too, so the balance is never read as protected by a reload.
  const reloadNotRunning =
    summary.auto_reload?.enabled === true && autoReloadUnavailable(summary);

  const alerts = (
    <>
      {/* A build that sells no credit has no payment to confirm (its
          checkout answers 503); a stale success URL must not stack this
          above "Credit purchase is unavailable". */}
      {canBuy && confirming && (
        <Alert severity="info" role="status">
          {CONFIRMING}
        </Alert>
      )}
      {summary.gateway_warning && GATEWAY_WARNINGS[summary.gateway_warning] && (
        <Alert
          severity={
            summary.gateway_warning === "unreachable" ? "warning" : "info"
          }
        >
          {GATEWAY_WARNINGS[summary.gateway_warning]}
        </Alert>
      )}
      {outOfCredit && (
        <Alert severity="warning">
          {canBuy ? OUT_OF_CREDIT.buy : OUT_OF_CREDIT.grant}
        </Alert>
      )}
      {!canBuy && (
        <Alert severity="info">
          Credit purchase is unavailable in this deployment. Your balance,
          history and statements remain available.
        </Alert>
      )}
      {reloadNotRunning && variant !== "summary" && (
        <Alert severity="info">{AUTO_RELOAD_NOT_RUNNING_TEXT}</Alert>
      )}
    </>
  );

  const ledgerNegative = moneySign(summary.available_usd) === -1;
  const availableDisplay = ledgerNegative
    ? formatBalance("0")
    : formatBalance(summary.available_usd);
  const gatewayNegative =
    summary.gateway != null &&
    moneySign(summary.gateway.available_usd) === -1;
  const overdrawnDisplay = gatewayNegative
    ? formatBalance(summary.gateway.available_usd).replace(/^-/, "")
    : ledgerNegative
      ? formatBalance(summary.available_usd).replace(/^-/, "")
      : null;

  // The gateway's figure is the ledger's less what is still settling and
  // what requests in flight hold. Naming the settling amount (the Spent,
  // settling figure, to the digit) makes the caption add up to the headline.
  // When the balance is negative, available credit is $0.00 and the deficit is
  // stated explicitly instead of showing a contradictory negative "available".
  // The first clause keeps its own element: the e2e wallet walk
  // (e2e/lib/walk/wallet-read.ts) reads it exactly.
  const availableCaption = summary.gateway ? (
    <>
      <span>
        {gatewayNegative
          ? formatBalance("0")
          : formatBalance(summary.gateway.available_usd)}{" "}
        available now
        {overdrawnDisplay ? ` (${overdrawnDisplay} overdrawn)` : ""}, after{" "}
        {formatAmount(summary.gateway.held_usd)} held by requests in flight
      </span>
      {pending > 0 && <>, and {formatAmount(pending)} settling</>}
    </>
  ) : overdrawnDisplay ? (
    <span>{overdrawnDisplay} overdrawn</span>
  ) : undefined;

  const addCreditsButton = canBuy ? (
    <Stack
      direction={{ xs: "column", sm: "row" }}
      alignItems={{ xs: "flex-start", sm: "center" }}
      gap={1.5}
    >
      {purchasePaused && (
        <Typography
          id={`${titleId}-paused`}
          typography="s2"
          color="text.secondary"
        >
          Credit purchase is paused while no Future AGI models are served.
        </Typography>
      )}
      {variant === "summary" ? (
        <Button
          variant="outlined"
          color="primary"
          size="small"
          disabled={purchasePaused}
          sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
          aria-describedby={purchasePaused ? `${titleId}-paused` : undefined}
          onClick={() => setTopUpOpen(true)}
        >
          Add credits
        </Button>
      ) : (
        <Button
          variant="contained"
          color="primary"
          size="medium"
          disabled={purchasePaused}
          sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
          aria-describedby={purchasePaused ? `${titleId}-paused` : undefined}
          onClick={() => setTopUpOpen(true)}
        >
          Add credits
        </Button>
      )}
    </Stack>
  ) : null;

  const topUpDialog = canBuy ? (
    <TopUpDialog
      open={topUpOpen && !purchasePaused}
      onClose={() => setTopUpOpen(false)}
      minTopup={Number(summary.min_topup_usd)}
    />
  ) : null;

  if (variant === "summary") {
    return (
      <Box
        component="section"
        id={CREDITS_ANCHOR}
        aria-labelledby={titleId}
        data-testid="credits-summary"
        sx={{
          display: "flex",
          flexDirection: "column",
          gap: 1.5,
          minWidth: 0,
          scrollMarginTop: 16,
        }}
      >
        <Box>
          <Typography
            id={titleId}
            component="h3"
            variant="subtitle2"
            fontWeight={600}
          >
            Credit balance
          </Typography>
          <Typography typography="s2" color="text.secondary">
            {CREDITS_TEXT}
          </Typography>
        </Box>
        {alerts}
        <Figure
          large
          label="Available"
          value={availableDisplay}
          title={balanceTooltip(summary.available_usd)}
          caption={availableCaption}
        />
        <Stack
          direction="row"
          alignItems="center"
          gap={1}
          flexWrap="wrap"
          data-testid="auto-reload-status"
        >
          <Typography typography="s2" color="text.secondary">
            {autoReloadStatus(summary, reload)} · {lowBalanceStatus(summary)}
          </Typography>
          <Button
            size="small"
            variant="text"
            onClick={() => setSettingsOpen(true)}
            aria-label="Edit low balance and auto-reload"
            sx={{ minWidth: 0, px: 0.75 }}
          >
            Edit
          </Button>
        </Stack>
        {addCreditsButton && <Box>{addCreditsButton}</Box>}
        <ClosableDialog
          open={settingsOpen}
          onClose={() => setSettingsOpen(false)}
          maxWidth="sm"
          fullWidth
        >
          <DialogTitle>Credit settings</DialogTitle>
          <DialogContent>
            <Box pt={0.5}>
              <AutoReloadForm summary={summary} canBuy={canBuy} />
            </Box>
          </DialogContent>
        </ClosableDialog>
        {topUpDialog}
      </Box>
    );
  }

  return (
    <Section
      variant="panel"
      component="section"
      id={CREDITS_ANCHOR}
      aria-labelledby={titleId}
      sx={{ scrollMarginTop: 16 }}
    >
      <Stack spacing={2.5} sx={{ p: { xs: 0.5, sm: 1.5 } }}>
        <Stack
          direction={{ xs: "column", sm: "row" }}
          justifyContent="space-between"
          alignItems={{ xs: "flex-start", sm: "center" }}
          gap={1.5}
        >
          <Box>
            <Typography
              id={titleId}
              component="h2"
              variant="subtitle1"
              fontWeight={600}
            >
              Credit balance
            </Typography>
            <Typography typography="s1" color="text.secondary">
              {CREDITS_TEXT}
            </Typography>
          </Box>
          {addCreditsButton}
        </Stack>

        {alerts}
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: {
              xs: "1fr 1fr",
              md: `repeat(${fourth ? 4 : 3}, minmax(0, 1fr))`,
            },
            gap: 2,
          }}
        >
          <Box sx={{ gridColumn: { xs: "1 / -1", md: "auto" } }}>
            <Figure
              large
              label="Available"
              value={availableDisplay}
              title={balanceTooltip(summary.available_usd)}
              caption={availableCaption}
            />
          </Box>
          {/* granted_usd is the ledger's credit total: grants and top-ups, net
            of operator adjustments. */}
          <Figure
            label="Credited"
            value={formatAmount(summary.granted_usd)}
            caption="Grants and top-ups, after any adjustments"
          />
          <Figure
            label="Spent"
            value={formatAmount(summary.settled_spend_usd)}
            title={
              summary.settled_spend_usd == null
                ? undefined
                : `${summary.settled_spend_usd} USD`
            }
          />
          {pending > 0 && (
            <Figure
              label="Spent, settling"
              value={formatAmount(pending)}
              caption="Charged at the gateway, not yet in the ledger"
            />
          )}
          {pending <= 0 && canBuy && (
            <Figure
              label="Minimum top-up"
              value={formatAmount(summary.min_topup_usd)}
            />
          )}
        </Box>
        <Divider />
        <AutoReloadForm summary={summary} canBuy={canBuy} />
        <Divider />
        <CreditLedger />
        <Divider />
        <CreditStatement />
        {topUpDialog}
      </Stack>
    </Section>
  );
}

GatewayCreditsSection.propTypes = {
  variant: PropTypes.oneOf(["full", "summary"]),
};
