/**
 * Budget Manager — CRUD UI for per-dimension usage budgets.
 *
 * Users can set spending limits per dimension with actions:
 * - notify: email/slack alert only
 * - warn: alert + in-app banner
 * - pause: block further usage
 *
 * The budgets reply lists what a budget can watch on the organization's plan and
 * says which saved budgets watch a name the plan counts nothing under. Those say
 * that they are not compared with the usage, or, when they were reached earlier
 * this month and still pause it, that they do and how to lift the pause. For a
 * billing package whose reply says neither, the organization's plan decides.
 *
 * Where the installed billing package does not act on a total-spend budget,
 * or sends no budget e-mails to a budget that lists no recipients of its own,
 * the budget says so. Where that cannot be checked, the section says so once
 * and no budget claims either way. A budget that is turned off says so and
 * makes no claim about what reaching it does. Where the package acts on
 * total-spend budgets, a total-spend pause budget that fired in this billing
 * period says, while total spend holds usage paused, that usage is paused and
 * what lifts it. In the budget dialog a total-spend budget always says what it
 * counts, and that line describes the Threshold input.
 */

import EmptyState from "src/components/empty-state";
import PropTypes from "prop-types";
import React, {
  useState,
  useCallback,
  useEffect,
  useId,
  useMemo,
  useRef,
} from "react";
import { useQuery, useMutation, useQueryClient } from "@tanstack/react-query";
import {
  Box,
  Typography,
  Stack,
  Button,
  Chip,
  TextField,
  Select,
  MenuItem,
  FormControl,
  FormHelperText,
  InputLabel,
  IconButton,
  InputAdornment,
  DialogTitle,
  DialogContent,
  DialogActions,
  Skeleton,
} from "@mui/material";
import Section from "src/components/section";
import { useGatewayAdmin } from "src/sections/gateway/hooks/useGatewayAdmin";
import { formatExactMoney } from "src/sections/common/format/money";
import Iconify from "src/components/iconify";
import LoadFailedState from "src/components/load-failed-state";
import { ClosableDialog, ConfirmDialog } from "src/components/custom-dialog";
import { LoadingButton } from "@mui/lab";
import axios, { endpoints } from "src/utils/axios";
import { replayBlockProps } from "src/utils/replay-block";
import { enqueueSnackbar } from "notistack";

// The notices about budgets, on this page and in e-mails, link to this place.
const BUDGETS_ANCHOR = "budgets";

const ACTION_LABELS = {
  notify: { label: "Notify", color: "info", icon: "solar:bell-linear" },
  warn: {
    label: "Warn",
    color: "warning",
    icon: "solar:danger-triangle-linear",
  },
  pause: {
    label: "Pause Usage",
    color: "error",
    icon: "solar:pause-circle-linear",
  },
};

// A dimension's threshold is set in its display unit (the backend's
// display_unit: credits, GB, requests, hits, tokens, minutes, events). A
// total-spend threshold is in US dollars: budget enforcement compares it with
// this billing period's usage charges so far, the Usage charges figure on the
// Usage summary page, which includes AI Credits usage and leaves out the
// platform fee and AI Gateway model spend paid with Future AGI credits.
// The reply's own list is used where it has one. This one is for a billing
// package that sends none, and names saved budgets under an older name.
// "AI Credits" is the usage meter, not the $1 credits of the credit balance.
const SCOPE_OPTIONS = [
  { value: "ai_credits", label: "AI Credits", unit: "credits" },
  { value: "storage", label: "Storage", unit: "GB" },
  { value: "gateway_requests", label: "Gateway Requests", unit: "requests" },
  { value: "gateway_cache_hits", label: "Cache Hits", unit: "hits" },
  { value: "text_sim_tokens", label: "Text Sim Tokens", unit: "tokens" },
  { value: "voice_sim_minutes", label: "Voice Sim Minutes", unit: "minutes" },
  { value: "tracing_events", label: "Tracing Events", unit: "events" },
  { value: "total_spend", label: "Total Spend", unit: "USD" },
];

const scopeOption = (scopes, scope) =>
  scopes.find((s) => s.value === scope) ||
  SCOPE_OPTIONS.find((s) => s.value === scope) || {
    value: scope,
    label: scope,
    unit: "",
  };

// For a billing package that sends no list and does not say what it counts:
// meters the current plans record under other names. On a Team or Business
// subscription a budget on one of them never sees that usage.
const RETIRED_SCOPES = new Set(["ai_credits", "storage", "text_sim_tokens"]);
// Then not offered on the current plans. Tracing events are recorded only for
// an organization billed by events instead of by GB, which this page cannot
// see, so a saved budget on them makes no claim.
const NOT_OFFERED_SCOPES = new Set([...RETIRED_SCOPES, "tracing_events"]);

// A scope that lists its actions offers only those.
const canPause = (scope) => !scope.actions || scope.actions.includes("pause");

// "500 credits" for a dimension, singular at exactly one ("1 credit"); a limit
// in dollars written as Current Period writes its total, grouped and with every
// digit kept ("$2,500.00").
function thresholdText({ unit }, value) {
  if (unit === "USD") {
    return formatExactMoney(value, { grouping: true });
  }
  const amount = Number(value);
  const unitText = amount === 1 ? unit.replace(/s$/, "") : unit;
  return `${amount.toLocaleString()}${unitText ? ` ${unitText}` : ""}`;
}

// The same usage, counted under one name or the other as the plan has it.
const OTHER_NAME = {
  text_sim_tokens: "simulate_text_tokens",
  simulate_text_tokens: "text_sim_tokens",
};

// What a budget on this scope is compared with this month, as the Usage & Billing
// page has it. Null where that is not known or nothing: a zero can also stand for
// usage that is not charged.
function usedThisMonth(usage, scope) {
  if (!usage || usage.amounts_unavailable) return null;
  if (scope === "total_spend") {
    return usage.kept_data_not_measured?.length
      ? null
      : usage.total_estimated_cost || null;
  }
  const amounts = [scope, OTHER_NAME[scope]]
    .map((name) => usage.dimensions?.find((d) => d.key === name))
    .map((dimension) => dimension?.current_usage)
    .filter((amount) => amount > 0);
  // Both names after a change of plan: the parts can overlap.
  return amounts.length === 1 ? amounts[0] : null;
}

function usedText(scope, used, threshold) {
  const amount =
    scope.unit !== "USD" && used < 1
      ? `${used.toLocaleString(undefined, { maximumSignificantDigits: 2 })} ${scope.unit}`
      : thresholdText(scope, used);
  const reached = threshold > 0 && used >= threshold;
  return `Used so far this month: ${amount}.${reached ? " This threshold is already reached." : ""}`;
}

const MONTHS = [
  "Jan",
  "Feb",
  "Mar",
  "Apr",
  "May",
  "Jun",
  "Jul",
  "Aug",
  "Sep",
  "Oct",
  "Nov",
  "Dec",
];

// The backend stores the period as "YYYY-MM"; show "Oct 2026".
function periodText(period) {
  const match = /^(\d{4})-(\d{2})$/.exec(period || "");
  const month = match && MONTHS[Number(match[2]) - 1];
  return month ? `${month} ${match[1]}` : period;
}

// The billing period now, named as the backend names it: the UTC month,
// "YYYY-MM" (budget enforcement's current_period and the budget catch-up
// both take the UTC month).
function currentPeriod() {
  return new Date().toISOString().slice(0, 7);
}

const MAX_BUDGET_NAME_LENGTH = 100;
const MAX_THRESHOLD_INTEGER_DIGITS = 12;
const THRESHOLD_INVALID_TEXT = "Enter a positive number";
const THRESHOLD_TOO_MANY_DIGITS_TEXT = "Use 12 digits or fewer";
const SCOPE_LOCKED_HELPER_TEXT =
  "Scope can't be changed. To use a different one, create a new budget.";

const COMMA_GROUPED_NUMBER = /^\d{1,3}(,\d{3})+(\.\d*)?$/;

function normalizeThresholdInput(raw) {
  const trimmed = String(raw ?? "").trim();
  return COMMA_GROUPED_NUMBER.test(trimmed)
    ? trimmed.replaceAll(",", "")
    : trimmed;
}

// No scope yet means the first one offered.
const EMPTY_BUDGET = {
  name: "",
  scope: "",
  threshold_value: "",
  action: "notify",
  notify_slack_webhook: "",
};

const MAX_SLACK_ADDRESS_LENGTH = 200;
const SLACK_ADDRESS_INVALID_TEXT =
  "Enter the address of an incoming webhook in Slack. It starts with https://hooks.slack.com/";
// The address lets anybody post to the channel, so no reply contains it.
const SLACK_ADDRESS_KEPT_TEXT =
  "An address that is saved is not shown here. Leave this empty to keep it.";

// The server's own rule for where a notice may be sent.
function isSlackAddress(address) {
  try {
    const { protocol, hostname } = new URL(address);
    return (
      protocol === "https:" &&
      /(^|\.)hooks\.slack(-gov)?\.com$/.test(hostname) &&
      address.length <= MAX_SLACK_ADDRESS_LENGTH
    );
  } catch {
    return false;
  }
}

// Every member sees the budget controls; changing a budget needs an
// organization Owner or Admin, so below that they show disabled with this.
const BUDGET_EDIT_REASON =
  "Only an organization Owner or Admin can change budgets.";

// What a budget says when the installed billing package does not do what it
// asks: a total-spend budget is not acted on when reached (the sentence
// follows its action), or a budget's e-mails reach no one.
const TOTAL_SPEND_NOT_PAUSED =
  "Not enforced: usage is not paused when this budget is reached.";
const TOTAL_SPEND_NOT_RAISED =
  "Not enforced: no notice or warning is raised when this budget is reached.";
const NOTICES_NOT_SENT = "Email notices are not sent for this budget.";
// Said once for the whole section when the check gives no answer.
const ENFORCEMENT_NOT_CHECKED =
  "Couldn't check whether budgets are enforced. Reload the page.";
// What a budget that is turned off says under its threshold line.
const BUDGET_OFF = "This budget is off. Reaching it does nothing.";
// What a budget says when the plan counts nothing under its name, as after a
// plan change: the same usage may be counted under other names.
const budgetNotCompared = (label) =>
  `Your plan counts no usage under the name "${label}", so what you have used is not compared with this limit. Delete this budget and add one from the current list.`;
// What a budget says when the plan counts a part of its usage under other names.
const budgetMisses = (labels) => {
  const names = new Intl.ListFormat("en").format(labels);
  return `This budget misses the usage that your plan counts as ${names}. Add ${labels.length === 1 ? "a budget" : "budgets"} on ${names} too.`;
};
// Such a budget that was reached earlier this month goes on pausing.
const NOT_COMPARED_BUT_PAUSING =
  "Reached this month: it pauses this usage until the month ends. Delete it to lift the pause, then add a budget from the current list.";
const PAUSE_NOT_OFFERED = "Pause is not offered for this kind of usage.";
// What a pause budget says that was saved before Pause was taken off its scope.
// Where the pause does refuse something, that data is gone.
const PAUSE_REFUSES = {
  observe_ingest_gb: "new traces and recordings",
  object_storage_gb_month: "new call recordings",
};
const pauseNotReliable = (scope) =>
  PAUSE_REFUSES[scope]
    ? `${PAUSE_NOT_OFFERED} While this budget is reached, ${PAUSE_REFUSES[scope]} are not stored. Change it to Notify or Warn to keep them.`
    : `${PAUSE_NOT_OFFERED} Don't rely on this budget to stop it.`;
// What a budget on a retired meter says on a Team or Business subscription.
const SCOPE_RETIRED =
  "This budget no longer tracks usage on your plan. Use a Total Spend budget instead.";
// Said in the budget dialog for the AI Credits scope.
const AI_CREDITS_COUNTS =
  "AI Credits are usage units, not the $1 credits in your credit balance.";
// What a total-spend pause budget that fired in this billing period says
// under its threshold line while total spend holds usage paused: every usage
// check for the organization is refused. Raising the budget above the spend or
// removing it lifts the pause; so do the next billing period and a spend that
// falls below the budget again.
// Its second half is the refusal's own words (BUDGET_PAUSED).
const TOTAL_SPEND_PAUSED =
  "Usage is paused for your organization because total spend reached this budget. Raise or remove the budget to continue.";
// Said under Action when Pause is chosen. Usage is counted after the work, some
// kinds minutes later. The step in flight finishes; the next one is refused.
const PAUSE_IS_NOT_EXACT =
  "A pause can take several minutes to start after the threshold is reached, so usage can end above it. Running work can stop partway.";
// The Console asks before each of these, also in a sandbox that is running (a
// snapshot is restored as a new sandbox). Simulations do not ask.
const SANDBOX_PAUSE =
  "A pause refuses new sandboxes in Omega Console, and new commands, snapshots, copies, size changes and wake-ups in the ones you have. It can take several minutes to start. Simulations can still use sandbox time, so usage can end above the threshold.";
// The backend's id of the notification that total spend holds usage paused.
const TOTAL_SPEND_PAUSE = "pause-total_spend";
// What a total-spend budget counts, said under Threshold in the budget dialog
// whatever the probe answers, and read out as the Threshold input's
// description. AI Gateway → Budgets is the gateway's own Budgets page, as the
// AI Gateway rail names it.
const TOTAL_SPEND_COUNTS =
  "Total spend is this billing period's usage charges so far, AI Credits usage included: the same figure as Usage charges for this month on the Usage & Billing page. Your platform fee and AI Gateway model spend paid with AI Gateway credits are not part of it; limit AI Gateway model spend in AI Gateway → Budgets.";

// The spend limit is stored as budgets that are found by these names. Under
// another name it would go on pausing usage, out of reach of its own card.
const isSpendLimitName = (name) =>
  name === "Spend limit (hard cap)" || name.startsWith("Spend alert ");

function budgetNameHelp({ nameTooLong, isNameReserved, isSpendLimit }) {
  if (isSpendLimit)
    return "This is your monthly spend limit, so its name cannot change.";
  if (nameTooLong) return `Use ${MAX_BUDGET_NAME_LENGTH} characters or fewer`;
  return isNameReserved
    ? "This name is kept for the monthly spend limit. Set that under Monthly Spend Limit."
    : undefined;
}

const totalSpendNotEnforcedText = (action) =>
  action === "pause" ? TOTAL_SPEND_NOT_PAUSED : TOTAL_SPEND_NOT_RAISED;

// A reached budget gets its time at once, and its month only when its e-mails
// are handed over. Both are in UTC.
const reachedIn = (budget, period) =>
  budget.last_triggered_period === period ||
  Boolean(budget.last_triggered_at?.startsWith(period));

// Why the server refused a budget, where it says so.
// The shared request code rejects with the body of the reply.
const refusalText = (error, fallback) =>
  typeof error?.result === "string" && error.result ? error.result : fallback;

// A budget that lists recipients of its own is e-mailed to them; only one
// that lists none relies on the package's own recipients.
const listsOwnRecipients = (budget) => budget.notify_emails?.length > 0;

// A budget sentence with a warning tone: a warning icon announced as
// "Warning", then the text.
function BudgetWarning({ children }) {
  return (
    <Stack direction="row" alignItems="center" spacing={0.5}>
      <Box
        component="span"
        role="img"
        aria-label="Warning"
        sx={{ display: "inline-flex", flexShrink: 0, color: "warning.main" }}
      >
        <Iconify icon="solar:danger-triangle-linear" width={14} />
      </Box>
      <Typography variant="s1" color="text.primary">
        {children}
      </Typography>
    </Stack>
  );
}

BudgetWarning.propTypes = {
  children: PropTypes.node.isRequired,
};

/**
 * The budgets reply says what a budget can watch and whether a saved one is
 * counted. These props decide it where the reply does not.
 * `isPricingV2`: the organization is on the current plans, so a new budget
 * offers only the meters those plans record. `isV2Subscription`: it pays for
 * one of them. Total Spend is offered on a current plan only then: on the free
 * plan, enforcement counts no spend for such a budget unless a Monthly Spend
 * Limit is set too, and that limit is what covers spend there.
 * `keepsOldFreePlan`: it is on the free plan it had before the current plans,
 * whose usage is still recorded on the older meters, so those stay on offer.
 */
export default function BudgetManager({
  isPricingV2 = false,
  isV2Subscription = false,
  keepsOldFreePlan = false,
}) {
  const offersOldMeters = !isPricingV2 || keepsOldFreePlan;
  const planScopes = useMemo(
    () =>
      SCOPE_OPTIONS.filter(({ value }) =>
        value === "total_spend"
          ? !isPricingV2 || isV2Subscription
          : offersOldMeters || !NOT_OFFERED_SCOPES.has(value),
      ),
    [isPricingV2, isV2Subscription, offersOldMeters],
  );
  const { canEdit } = useGatewayAdmin();
  const reasonId = useId();
  const describedBy = canEdit ? undefined : reasonId;
  const thresholdErrorId = useId();
  const totalSpendCountsId = useId();
  const usedId = useId();
  const actionNoteId = useId();
  const scopeLockedId = useId();
  const [dialogOpen, setDialogOpen] = useState(false);
  const [editingId, setEditingId] = useState(null);
  // The Delete dialog keeps naming its budget while it fades out; the budget
  // is let go only once the dialog has gone (see its onExited).
  const [deleteTarget, setDeleteTarget] = useState(null);
  const [deleteOpen, setDeleteOpen] = useState(false);
  const [draft, setNewBudget] = useState(EMPTY_BUDGET);
  // The budget as it was when its form was opened.
  const [openedBudget, setOpenedBudget] = useState(EMPTY_BUDGET);

  const queryClient = useQueryClient();

  const {
    data: reply,
    isLoading,
    isError,
    refetch,
    isRefetching,
  } = useQuery({
    queryKey: ["v2-budgets"],
    queryFn: () => axios.get(endpoints.settings.v2.budgets),
    select: (res) => res.data?.result || {},
  });
  const budgets = reply && (reply.budgets || []);

  // On a fresh page the browser looks for the place before it is there.
  const sectionRef = useRef(null);
  const isShown = Boolean(budgets);
  useEffect(() => {
    if (isShown && window.location.hash === `#${BUDGETS_ANCHOR}`)
      sectionRef.current?.scrollIntoView?.({ block: "start" });
  }, [isShown]);

  const repliesWithScopes = reply?.scopes?.length > 0;
  const scopes = repliesWithScopes ? reply.scopes : planScopes;
  // With the words of saved budgets on usage that is not offered any more.
  const knownScopes = [...scopes, ...(reply?.saved_scopes || [])];
  // A paid current plan starts at Total Spend, everything else at the first.
  const defaultScope =
    !repliesWithScopes && !offersOldMeters && isV2Subscription
      ? "total_spend"
      : scopes[0].value;
  const newBudget = useMemo(
    () => ({ ...draft, scope: draft.scope || defaultScope }),
    [draft, defaultScope],
  );

  // The probe useDeploymentMode reads also says whether the installed billing
  // package acts on total-spend budgets and sends budget e-mails. A budget
  // sentence shows only on an explicit false. While it loads nothing is said.
  // If it fails, or its answer lacks either of the two, every budget reads as
  // before and the section says once that this couldn't be checked.
  const {
    data: billingPackage,
    isSuccess: probeSucceeded,
    isError: probeFailed,
  } = useQuery({
    queryKey: ["deployment-info"],
    queryFn: () => axios.get(endpoints.settings.v2.deploymentInfo),
    select: (res) => res?.data?.result,
    staleTime: Infinity,
  });
  const packageAnswered =
    typeof billingPackage?.total_spend_budgets_enforced === "boolean" &&
    typeof billingPackage?.budget_notices_delivered === "boolean";
  const enforcementNotChecked =
    (probeSucceeded || probeFailed) && !packageAnswered;
  const totalSpendNotEnforced =
    packageAnswered && billingPackage.total_spend_budgets_enforced === false;
  const totalSpendEnforced =
    packageAnswered && billingPackage.total_spend_budgets_enforced === true;
  const noticesNotSent =
    packageAnswered && billingPackage.budget_notices_delivered === false;
  const thisPeriod = currentPeriod();

  // The Billing page's own notifications: they name the total-spend pause for
  // as long as it holds. Nothing is said of a pause until they have answered.
  const { data: totalSpendPaused = false } = useQuery({
    queryKey: ["v2-notifications"],
    queryFn: () => axios.get(endpoints.settings.v2.notifications),
    select: (res) =>
      res?.data?.result?.banners?.some(({ id }) => id === TOTAL_SPEND_PAUSE) ===
      true,
  });

  // What is used already, asked for while the budget dialog is open.
  const { data: usage } = useQuery({
    queryKey: ["v2-usage-overview", "budget-dialog"],
    queryFn: () => axios.get(endpoints.settings.v2.usageOverview),
    select: (res) => res?.data?.result,
    enabled: canEdit && dialogOpen,
    meta: { errorHandled: true },
  });

  // A saved budget can end a pause, which the page's notices name.
  const readAgain = () => {
    queryClient.invalidateQueries({ queryKey: ["v2-budgets"] });
    queryClient.invalidateQueries({ queryKey: ["v2-spend-limit"] });
    queryClient.invalidateQueries({ queryKey: ["v2-notifications"] });
  };

  const createMutation = useMutation({
    mutationFn: (data) => {
      if (!canEdit) throw new Error("Organization Owner or Admin required");
      return axios.post(endpoints.settings.v2.budgets, data);
    },
    onSuccess: () => {
      readAgain();
      setDialogOpen(false);
      enqueueSnackbar("Budget created", { variant: "success" });
    },
    onError: (error) =>
      enqueueSnackbar(refusalText(error, "Failed to create budget"), {
        variant: "error",
      }),
    meta: { errorHandled: true },
  });

  const updateMutation = useMutation({
    mutationFn: ({ id, data }) => {
      if (!canEdit) throw new Error("Organization Owner or Admin required");
      return axios.put(endpoints.settings.v2.budgetDetail(id), data);
    },
    onSuccess: () => {
      readAgain();
      setDialogOpen(false);
      enqueueSnackbar("Budget updated", { variant: "success" });
    },
    onError: (error, { data }) => {
      // It may be stored although no answer came, so these fields count as
      // changed from now on, also with the value the form was opened with.
      setOpenedBudget((opened) => ({
        ...opened,
        ...Object.fromEntries(Object.keys(data).map((field) => [field, null])),
      }));
      readAgain();
      enqueueSnackbar(refusalText(error, "Failed to update budget"), {
        variant: "error",
      });
    },
    meta: { errorHandled: true },
  });

  const deleteMutation = useMutation({
    mutationFn: (id) => {
      if (!canEdit) throw new Error("Organization Owner or Admin required");
      return axios.delete(endpoints.settings.v2.budgetDetail(id));
    },
    onSuccess: () => {
      readAgain();
      setDeleteOpen(false);
      enqueueSnackbar("Budget deleted", { variant: "success" });
    },
  });

  const handleOpenAdd = () => {
    setEditingId(null);
    setNewBudget(EMPTY_BUDGET);
    setDialogOpen(true);
  };

  const handleOpenEdit = useCallback(
    (budget) => {
      if (!canEdit) return;
      const shown = {
        name: budget.name,
        scope: budget.scope,
        threshold_value: String(budget.threshold_value),
        action: budget.action,
        notify_slack_webhook: "",
      };
      setEditingId(budget.id);
      setNewBudget(shown);
      setOpenedBudget(shown);
      setDialogOpen(true);
    },
    [canEdit],
  );

  const handleCloseDialog = () => setDialogOpen(false);

  // Threshold must be a positive decimal with at most 12 integer digits.
  // HTML `type="number"` accepts `e` / `E` as scientific-notation exponents
  // (`1e5` parses as 100000), so we keep `type="text"` + `inputMode="decimal"`,
  // strip grouping commas and surrounding spaces, and validate explicitly.
  const trimmedName = newBudget.name.trim();
  const nameTooLong = newBudget.name.length > MAX_BUDGET_NAME_LENGTH;
  const isSpendLimit =
    Boolean(editingId) && isSpendLimitName(openedBudget.name);
  const isNameReserved = !isSpendLimit && isSpendLimitName(trimmedName);
  const thresholdNormalized = normalizeThresholdInput(
    newBudget.threshold_value,
  );
  const thresholdHasBasicFormat =
    /^\d+\.?\d*$/.test(thresholdNormalized) &&
    parseFloat(thresholdNormalized) > 0;
  const thresholdIntegerDigits = thresholdNormalized
    .split(".")[0]
    .replace(/^0+/, "").length;
  const thresholdTooManyDigits =
    thresholdHasBasicFormat &&
    thresholdIntegerDigits > MAX_THRESHOLD_INTEGER_DIGITS;
  const thresholdIsInvalid =
    thresholdNormalized !== "" &&
    (!thresholdHasBasicFormat || thresholdTooManyDigits);
  const thresholdErrorText = thresholdTooManyDigits
    ? THRESHOLD_TOO_MANY_DIGITS_TEXT
    : thresholdIsInvalid
      ? THRESHOLD_INVALID_TEXT
      : undefined;
  const slackAddress = newBudget.notify_slack_webhook.trim();
  const slackIsInvalid = slackAddress !== "" && !isSlackAddress(slackAddress);
  const canSubmit =
    !slackIsInvalid &&
    Boolean(trimmedName) &&
    !nameTooLong &&
    !isNameReserved &&
    Boolean(thresholdNormalized) &&
    !thresholdIsInvalid;

  const scope = scopeOption(knownScopes, newBudget.scope);
  // A saved budget keeps its scope, also one that is not offered any more.
  const scopeChoices = scopes.some((s) => s.value === scope.value)
    ? scopes
    : [...scopes, scope];

  const handleSave = useCallback(() => {
    if (!canEdit || !canSubmit) return;
    const { notify_slack_webhook: _, ...typed } = newBudget;
    const payload = {
      ...typed,
      name: trimmedName,
      threshold_value: thresholdNormalized,
      ...(slackAddress && { notify_slack_webhook: slackAddress }),
    };
    if (editingId) {
      // Only what was changed here: somebody else may have changed the rest
      // while this form was open.
      const data = Object.fromEntries(
        Object.entries(payload).filter(
          ([field, value]) => value !== openedBudget[field],
        ),
      );
      updateMutation.mutate({ id: editingId, data });
    } else {
      createMutation.mutate(payload);
    }
  }, [
    canEdit,
    canSubmit,
    editingId,
    newBudget,
    openedBudget,
    slackAddress,
    trimmedName,
    thresholdNormalized,
    updateMutation,
    createMutation,
  ]);
  // The Threshold input is described by its error while it shows and, for
  // a total-spend budget, by the line that says what total spend counts.
  // Any other valid or empty Threshold has no description.
  const isTotalSpend = newBudget.scope === "total_spend";
  // Nothing is said about when a pause starts that may never come: on a kind
  // the plan does not count, or where the billing package has not said so.
  const pauseWillCome =
    newBudget.action === "pause" &&
    (isTotalSpend
      ? totalSpendEnforced
      : reply?.scopes?.some((s) => s.value === scope.value));
  let actionNote;
  if (!canPause(scope)) actionNote = PAUSE_NOT_OFFERED;
  else if (pauseWillCome)
    actionNote =
      scope.value === "sandbox_vcpu_hours" ? SANDBOX_PAUSE : PAUSE_IS_NOT_EXACT;
  // Not for a scope that sees no usage of this plan, or only a part of it.
  const used = scopes.some((s) => s.value === scope.value)
    ? usedThisMonth(usage, scope.value)
    : null;
  const thresholdDescribedBy =
    [
      thresholdIsInvalid && thresholdErrorId,
      used != null && usedId,
      isTotalSpend && totalSpendCountsId,
    ]
      .filter(Boolean)
      .join(" ") || undefined;

  if (isLoading) return <Skeleton variant="rounded" height={150} />;

  if (isError && !budgets) {
    return (
      <LoadFailedState
        title="Usage budgets couldn't be loaded"
        onRetry={refetch}
        retrying={isRefetching}
      />
    );
  }

  return (
    <Box ref={sectionRef} id={BUDGETS_ANCHOR} sx={{ scrollMarginTop: 16 }}>
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        mb={2}
      >
        <Typography variant="subtitle1" fontWeight={600}>
          Usage budgets
        </Typography>
        <Stack direction="row" alignItems="center" spacing={1.5}>
          {!canEdit && (
            <Typography id={reasonId} variant="caption" color="text.secondary">
              {BUDGET_EDIT_REASON}
            </Typography>
          )}
          {budgets && budgets.length > 0 && (
            <Button
              variant="outlined"
              size="small"
              startIcon={<Iconify icon="solar:add-linear" />}
              onClick={handleOpenAdd}
              disabled={!canEdit}
              aria-describedby={describedBy}
              sx={{ flexShrink: 0 }}
            >
              Add Budget
            </Button>
          )}
        </Stack>
      </Stack>

      {enforcementNotChecked && (
        <Box mb={1.5}>
          <BudgetWarning>{ENFORCEMENT_NOT_CHECKED}</BudgetWarning>
        </Box>
      )}

      {!budgets || budgets.length === 0 ? (
        <Section variant="panel" sx={{ p: 0 }}>
          <EmptyState
            icon="solar:shield-check-linear"
            title="No budgets yet"
            description="Get notified or pause usage when spend thresholds are reached."
            action={
              <Button
                variant="contained"
                color="primary"
                size="small"
                onClick={handleOpenAdd}
                disabled={!canEdit}
                aria-describedby={describedBy}
              >
                Add Budget
              </Button>
            }
            sx={{ pt: 6, pb: 6 }}
          />
        </Section>
      ) : (
        <Stack spacing={1.5}>
          {budgets.map((budget) => {
            const actionConfig =
              ACTION_LABELS[budget.action] || ACTION_LABELS.notify;
            const budgetScope = scopeOption(knownScopes, budget.scope);
            // A budget that is turned off does nothing when reached, so it
            // says so and none of the sentences below (they describe what
            // reaching it does). Its Triggered chip stays: that happened.
            const isOff = budget.is_active === false;
            // Nor does one that is not compared with any usage, unless it was
            // reached earlier this month: its pause holds until the month ends.
            const notCompared = !isOff && budget.counted === false;
            const stillPausing =
              notCompared &&
              budget.action === "pause" &&
              reachedIn(budget, thisPeriod);
            // Or it is compared with only a part of its usage.
            const missed =
              isOff || notCompared ? undefined : budget.rest_counted_as;
            const pauseNotOffered =
              !isOff &&
              !notCompared &&
              budget.action === "pause" &&
              !canPause(budgetScope);
            // Where the reply does not say it, the plan does.
            const isRetired =
              !isOff &&
              typeof budget.counted !== "boolean" &&
              isPricingV2 &&
              isV2Subscription &&
              RETIRED_SCOPES.has(budget.scope);
            const spendSentence =
              !isOff && budget.scope === "total_spend" && totalSpendNotEnforced
                ? totalSpendNotEnforcedText(budget.action)
                : null;
            // A total-spend pause budget that fired in this billing period
            // says that usage is paused for the whole organization while the
            // pause holds, where the package acts on total-spend budgets. Its
            // period is recorded only once its e-mails are out, the time at
            // once, so either counts. A mark from an earlier period says
            // nothing: the first total-spend evaluation of a new period lifts
            // that pause. A warn or notify budget does not pause, and a
            // dimension's pause has the page's banner.
            const pausedNow =
              !isOff &&
              budget.scope === "total_spend" &&
              budget.action === "pause" &&
              totalSpendEnforced &&
              totalSpendPaused &&
              (budget.last_triggered_period === thisPeriod ||
                budget.last_triggered_at?.slice(0, 7) === thisPeriod);
            // A budget that lists no recipients of its own says its e-mails
            // are not sent: notify, warn and pause budgets all e-mail when
            // reached. A notify budget only e-mails, so it says so instead of
            // claiming it was Triggered; a warn budget still raises its flag
            // and banner, and a pause budget still pauses usage, so both keep
            // the chip. A pause budget says it under its threshold line (and
            // under the line that total spend is not enforced, or that usage
            // is paused, when shown).
            const notSent =
              !isOff &&
              !notCompared &&
              noticesNotSent &&
              !listsOwnRecipients(budget);
            const notSentUnderLine = notSent && budget.action === "pause";
            const triggeredShown =
              Boolean(budget.last_triggered_period) &&
              !(notSent && budget.action === "notify");

            return (
              <Section
                variant="panel"
                key={budget.id}
                data-testid="usage-budget-row"
                sx={{ p: 2 }}
              >
                <Stack
                  direction="row"
                  justifyContent="space-between"
                  alignItems="center"
                  spacing={2}
                >
                  <Stack
                    direction="row"
                    alignItems="center"
                    spacing={1.5}
                    sx={{ minWidth: 0 }}
                  >
                    <Iconify
                      icon={actionConfig.icon}
                      width={18}
                      sx={{ color: `${actionConfig.color}.main` }}
                    />
                    <Box>
                      <Typography variant="body2" fontWeight={600}>
                        {budget.name}
                      </Typography>
                      <Typography variant="caption" color="text.secondary">
                        {`${budgetScope.label}: ${thresholdText(
                          budgetScope,
                          budget.threshold_value,
                        )} → ${actionConfig.label}`}
                      </Typography>
                      {isOff && (
                        <Box mt={0.5}>
                          <BudgetWarning>{BUDGET_OFF}</BudgetWarning>
                        </Box>
                      )}
                      {notCompared && (
                        <Box mt={0.5}>
                          <BudgetWarning>
                            {stillPausing
                              ? NOT_COMPARED_BUT_PAUSING
                              : budgetNotCompared(budgetScope.label)}
                          </BudgetWarning>
                        </Box>
                      )}
                      {isRetired && (
                        <Box mt={0.5}>
                          <BudgetWarning>{SCOPE_RETIRED}</BudgetWarning>
                        </Box>
                      )}
                      {missed?.length > 0 && (
                        <Box mt={0.5}>
                          <BudgetWarning>{budgetMisses(missed)}</BudgetWarning>
                        </Box>
                      )}
                      {pauseNotOffered && (
                        <Box mt={0.5}>
                          <BudgetWarning>
                            {pauseNotReliable(budget.scope)}
                          </BudgetWarning>
                        </Box>
                      )}
                      {spendSentence && (
                        <Box mt={0.5}>
                          <BudgetWarning>{spendSentence}</BudgetWarning>
                        </Box>
                      )}
                      {pausedNow && (
                        <Box mt={0.5} data-testid="usage-budget-paused">
                          <BudgetWarning>{TOTAL_SPEND_PAUSED}</BudgetWarning>
                        </Box>
                      )}
                      {notSentUnderLine && (
                        <Box mt={0.5}>
                          <BudgetWarning>{NOTICES_NOT_SENT}</BudgetWarning>
                        </Box>
                      )}
                    </Box>
                  </Stack>
                  <Stack
                    direction="row"
                    spacing={1}
                    alignItems="center"
                    justifyContent="flex-end"
                    flexWrap="wrap"
                    useFlexGap
                  >
                    <Chip
                      label={actionConfig.label}
                      size="small"
                      color={actionConfig.color}
                      variant="outlined"
                    />
                    {isOff && (
                      <Chip label="Inactive" size="small" variant="outlined" />
                    )}
                    {notSent && !notSentUnderLine && (
                      <BudgetWarning>{NOTICES_NOT_SENT}</BudgetWarning>
                    )}
                    {triggeredShown && (
                      <Chip
                        label={`Triggered ${periodText(
                          budget.last_triggered_period,
                        )}`}
                        size="small"
                        variant="outlined"
                      />
                    )}
                    <IconButton
                      size="small"
                      onClick={() => handleOpenEdit(budget)}
                      title="Edit budget"
                      disabled={!canEdit}
                      aria-describedby={describedBy}
                    >
                      <Iconify icon="solar:pen-linear" width={18} />
                    </IconButton>
                    <IconButton
                      size="small"
                      onClick={() => {
                        setDeleteTarget(budget);
                        setDeleteOpen(true);
                      }}
                      title="Delete budget"
                      disabled={!canEdit}
                      aria-describedby={describedBy}
                    >
                      <Iconify icon="solar:trash-bin-trash-linear" width={18} />
                    </IconButton>
                  </Stack>
                </Stack>
              </Section>
            );
          })}
        </Stack>
      )}

      {/* Create / Edit Budget Dialog */}
      <ClosableDialog
        open={canEdit && dialogOpen}
        onClose={handleCloseDialog}
        maxWidth={false}
        PaperProps={{ sx: { maxWidth: 720 } }}
        fullWidth
      >
        <DialogTitle>
          {editingId ? "Edit Budget" : "Add Usage Budget"}
        </DialogTitle>
        <DialogContent>
          <Stack spacing={2.5} mt={1}>
            <TextField
              label="Budget Name"
              required
              fullWidth
              size="small"
              value={newBudget.name}
              onChange={(e) =>
                setNewBudget({
                  ...newBudget,
                  name: e.target.value.slice(0, MAX_BUDGET_NAME_LENGTH),
                })
              }
              inputProps={{ maxLength: MAX_BUDGET_NAME_LENGTH }}
              disabled={isSpendLimit}
              error={nameTooLong || isNameReserved}
              helperText={budgetNameHelp({
                nameTooLong,
                isNameReserved,
                isSpendLimit,
              })}
              placeholder="e.g., Monthly cap"
            />
            <FormControl fullWidth size="small">
              <InputLabel>Scope</InputLabel>
              <Select
                SelectDisplayProps={{
                  "aria-describedby": editingId ? scopeLockedId : undefined,
                }}
                value={newBudget.scope}
                label="Scope"
                onChange={(e) => {
                  const next = scopeOption(knownScopes, e.target.value);
                  setNewBudget({
                    ...newBudget,
                    scope: next.value,
                    action:
                      newBudget.action === "pause" && !canPause(next)
                        ? EMPTY_BUDGET.action
                        : newBudget.action,
                  });
                }}
                disabled={!!editingId}
              >
                {scopeChoices.map((opt) => (
                  <MenuItem key={opt.value} value={opt.value}>
                    {opt.label}
                  </MenuItem>
                ))}
              </Select>
              {editingId && (
                <FormHelperText id={scopeLockedId}>
                  {SCOPE_LOCKED_HELPER_TEXT}
                </FormHelperText>
              )}
            </FormControl>
            <Box>
              <TextField
                label="Threshold"
                required
                type="text"
                inputMode="decimal"
                fullWidth
                size="small"
                value={newBudget.threshold_value}
                onChange={(e) =>
                  setNewBudget({
                    ...newBudget,
                    threshold_value: e.target.value,
                  })
                }
                placeholder="e.g., 5000"
                InputProps={
                  scope.unit
                    ? {
                        endAdornment: (
                          <InputAdornment position="end">
                            {scope.unit}
                          </InputAdornment>
                        ),
                      }
                    : undefined
                }
                error={thresholdIsInvalid}
                // No blank line is reserved under a valid value, so Action
                // sits at the dialog's usual field spacing.
                helperText={thresholdErrorText}
                FormHelperTextProps={{ id: thresholdErrorId }}
                inputProps={{ "aria-describedby": thresholdDescribedBy }}
              />
              {used != null && (
                <Typography
                  id={usedId}
                  variant="s1"
                  component="p"
                  color="text.secondary"
                  mt={1}
                >
                  {usedText(
                    scope,
                    used,
                    thresholdIsInvalid ? null : Number(thresholdNormalized),
                  )}
                </Typography>
              )}
              {newBudget.scope === "ai_credits" && (
                <Typography
                  variant="s1"
                  component="p"
                  color="text.secondary"
                  mt={1}
                >
                  {AI_CREDITS_COUNTS}
                </Typography>
              )}
              {/* A total-spend budget says what it counts, whatever the
                  probe answers, and below that, when the probe says so, that
                  it is not enforced. */}
              {isTotalSpend && (
                <Stack spacing={1} mt={1}>
                  <Typography
                    id={totalSpendCountsId}
                    variant="s1"
                    component="p"
                    color="text.secondary"
                  >
                    {TOTAL_SPEND_COUNTS}
                  </Typography>
                  {totalSpendNotEnforced && (
                    <BudgetWarning>
                      {totalSpendNotEnforcedText(newBudget.action)}
                    </BudgetWarning>
                  )}
                </Stack>
              )}
            </Box>
            <FormControl fullWidth size="small">
              <InputLabel>Action</InputLabel>
              <Select
                value={newBudget.action}
                label="Action"
                SelectDisplayProps={{
                  "aria-describedby": actionNote ? actionNoteId : undefined,
                }}
                onChange={(e) =>
                  setNewBudget({ ...newBudget, action: e.target.value })
                }
              >
                <MenuItem value="notify">
                  Notify — email/Slack alert only
                </MenuItem>
                <MenuItem value="warn">Warn — alert + in-app banner</MenuItem>
                {(canPause(scope) || newBudget.action === "pause") && (
                  <MenuItem value="pause">Pause — block further usage</MenuItem>
                )}
              </Select>
              {actionNote && (
                <FormHelperText id={actionNoteId}>{actionNote}</FormHelperText>
              )}
            </FormControl>
            <TextField
              {...replayBlockProps()}
              label="Slack webhook address"
              fullWidth
              size="small"
              autoComplete="off"
              value={newBudget.notify_slack_webhook}
              onChange={(e) =>
                setNewBudget({
                  ...newBudget,
                  notify_slack_webhook: e.target.value,
                })
              }
              placeholder="https://hooks.slack.com/services/…"
              error={slackIsInvalid}
              helperText={
                slackIsInvalid
                  ? SLACK_ADDRESS_INVALID_TEXT
                  : editingId
                    ? SLACK_ADDRESS_KEPT_TEXT
                    : "Optional. Notices of this budget are also sent there."
              }
            />
          </Stack>
        </DialogContent>
        <DialogActions>
          <Button onClick={handleCloseDialog}>Cancel</Button>
          <Button
            variant="contained"
            onClick={handleSave}
            disabled={
              !canSubmit || createMutation.isPending || updateMutation.isPending
            }
          >
            {createMutation.isPending || updateMutation.isPending
              ? "Saving..."
              : editingId
                ? "Save Changes"
                : "Create Budget"}
          </Button>
        </DialogActions>
      </ClosableDialog>

      {/* Delete Confirmation */}
      <ConfirmDialog
        open={canEdit && deleteOpen}
        onClose={() => {
          if (deleteMutation.isPending) return;
          setDeleteOpen(false);
        }}
        // Once it has gone, however it closed (a role change included), the
        // dialog forgets its budget and stays shut.
        TransitionProps={{
          onExited: () => {
            setDeleteTarget(null);
            setDeleteOpen(false);
          },
        }}
        closeDisabled={deleteMutation.isPending}
        title="Delete Budget?"
        content={`Delete "${deleteTarget?.name ?? ""}"? This will remove the budget rule. If it paused usage, usage continues unless another budget pauses it too.`}
        action={
          <LoadingButton
            size="small"
            variant="contained"
            color="error"
            loading={deleteMutation.isPending}
            onClick={() => {
              if (canEdit && deleteOpen && deleteTarget)
                deleteMutation.mutate(deleteTarget.id);
            }}
          >
            Delete
          </LoadingButton>
        }
      />
    </Box>
  );
}

BudgetManager.propTypes = {
  isPricingV2: PropTypes.bool,
  isV2Subscription: PropTypes.bool,
  keepsOldFreePlan: PropTypes.bool,
};
