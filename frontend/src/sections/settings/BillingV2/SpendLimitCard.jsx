import { useEffect, useId, useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Fade,
  Skeleton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { ConfirmDialog } from "src/components/custom-dialog";
import { enqueueSnackbar } from "notistack";
import LoadFailedState from "src/components/load-failed-state";
import Section from "src/components/section";
import axios from "src/utils/axios";
import { fCurrency } from "src/utils/format-number";
import { useGatewayAdmin } from "src/sections/gateway/hooks/useGatewayAdmin";
import { fMoney } from "../UsageSummaryV2/usage-pricing";
import { getBillingV2Endpoint, getHttpStatus } from "./retentionConstants";
import { AMOUNT_IN_WORDS, typedDollars } from "./spendLimitAmount";

const SPEND_LIMIT_ENDPOINT = () => getBillingV2Endpoint("spendLimit");

const LIMIT_EDIT_REASON =
  "Only an organization Owner or Admin can change the spend limit.";

const LIMIT_QUERY = {
  queryKey: ["v2-spend-limit"],
  queryFn: () => axios.get(SPEND_LIMIT_ENDPOINT()),
};
const BUDGETS_QUERY = {
  queryKey: ["v2-budgets"],
  queryFn: () => axios.get(getBillingV2Endpoint("budgets")),
};
// The budget dialog further down the page reads the same answer.
const SPEND_QUERY = {
  queryKey: ["v2-usage-overview", "budget-dialog"],
  queryFn: () => axios.get(getBillingV2Endpoint("usageOverview")),
};

function parseSuggestedHardCap() {
  if (typeof window === "undefined") return null;
  const params = new URLSearchParams(window.location.search || "");
  const raw = params.get("suggested_hard_cap");
  if (!raw) return null;
  const num = Number(raw);
  return Number.isFinite(num) && num > 0 ? num : null;
}

// 100% is the limit itself, so only the percents below it are warnings.
const warningPercents = (thresholds) =>
  Array.isArray(thresholds) ? thresholds.filter((pct) => pct < 100) : [];

const percentList = (percents) =>
  new Intl.ListFormat("en").format(percents.map((pct) => `${pct}%`));

// A contract's cap is not a limit that somebody saved on this card.
const isOwnLimit = (limit) =>
  limit?.hard_cap_usd != null && limit.source !== "contract";

const readLimit = (res) => res?.data?.result ?? null;

// The billing service stores the limit as the budget of this name. Its owner can
// set it to notices only, under Usage budgets. Undefined where it is not listed.
const limitPausesUsage = (res) => {
  const stored = res?.data?.result?.budgets?.filter(
    (budget) => budget.name === "Spend limit (hard cap)",
  );
  return stored?.length
    ? stored.some((budget) => budget.is_active && budget.action === "pause")
    : undefined;
};

// This month's spend as the limit counts it. `isWhole` is false where it, or a
// part of it, is not known, so the real figure can be higher.
const readSpend = (res) => {
  const usage = res?.data?.result;
  const cost = usage?.total_estimated_cost ?? "";
  const isKnown =
    !usage?.amounts_unavailable && cost !== "" && Number.isFinite(Number(cost));
  return {
    used: isKnown ? Number(cost) : 0,
    isWhole: isKnown && !usage.kept_data_not_measured?.length,
  };
};

const LIMIT_COUNTS =
  "It counts this month's usage charges, without your platform fee and AI Gateway model spend paid with AI Gateway credits. Plan and add-on fees do not count toward it.";
// Usage is counted after the work, so the limit is not an exact ceiling.
const LIMIT_PAUSES =
  "After spend reaches it, usage is paused. That can take several minutes, so spend can end above the limit. Running work can stop partway.";
// Saving an amount writes the limit as a pause, whatever it was before.
const LIMIT_ONLY_TELLS =
  "This limit does not pause usage: it is set to Notify or Warn under Usage budgets. Saving it here makes it pause usage.";
const LIMIT_NOT_ENFORCED =
  "Not enforced: usage is not paused when this limit is reached.";

// What reaching the limit does. Nothing is said where that is not known, and
// about a contract's cap, which is not saved here.
const whatTheLimitDoes = (limit, pausesUsage, enforced) => {
  if (enforced === false) return LIMIT_NOT_ENFORCED;
  if (!enforced || limit?.source === "contract") return null;
  if (!isOwnLimit(limit) || pausesUsage) return LIMIT_PAUSES;
  return pausesUsage === false ? LIMIT_ONLY_TELLS : null;
};

export default function SpendLimitCard() {
  const queryClient = useQueryClient();
  const suggestedHardCap = parseSuggestedHardCap();

  const { data, isLoading, error, refetch, isRefetching } = useQuery({
    ...LIMIT_QUERY,
    select: readLimit,
    retry: false,
    meta: { errorHandled: true },
  });
  const { data: pausesUsage } = useQuery({
    ...BUDGETS_QUERY,
    select: limitPausesUsage,
  });
  const { canEdit } = useGatewayAdmin();
  const reasonId = useId();
  const describedBy = canEdit ? undefined : reasonId;
  const { data: billingPackage } = useQuery({
    queryKey: ["deployment-info"],
    queryFn: () => axios.get(getBillingV2Endpoint("deploymentInfo")),
    select: (res) => res?.data?.result,
    staleTime: Infinity,
  });

  const [hardCapInput, setHardCapInput] = useState(() =>
    suggestedHardCap != null ? String(suggestedHardCap) : "",
  );
  const [errorMessage, setErrorMessage] = useState("");
  const [removeOpen, setRemoveOpen] = useState(false);
  // The new limit that has to be confirmed: { amount, used }, with `used` null
  // where the spend could not be read. Kept while its dialog fades out.
  const [reached, setReached] = useState(null);
  const [reachedOpen, setReachedOpen] = useState(false);
  const checkingSpend = useRef(false);
  const [isChecking, setIsChecking] = useState(false);

  useEffect(() => {
    if (suggestedHardCap != null) {
      setHardCapInput(String(suggestedHardCap));
      return;
    }
    setHardCapInput(
      data?.hard_cap_usd != null ? String(data.hard_cap_usd) : "",
    );
  }, [data?.hard_cap_usd, suggestedHardCap]);

  const readAgain = () => {
    queryClient.invalidateQueries({ queryKey: LIMIT_QUERY.queryKey });
    queryClient.invalidateQueries({ queryKey: BUDGETS_QUERY.queryKey });
    // The page's notices name a pause that this limit can start or end.
    queryClient.invalidateQueries({ queryKey: ["v2-notifications"] });
  };
  const showError = (err) => {
    setRemoveOpen(false);
    setReachedOpen(false);
    const msg =
      err?.result ||
      err?.response?.data?.result ||
      err?.response?.data?.message ||
      err?.message ||
      "Could not update monthly spend limit.";
    setErrorMessage(typeof msg === "string" ? msg : "Validation failed.");
    // The limit may have been changed or removed since this page read it.
    readAgain();
  };

  const saveMutation = useMutation({
    mutationFn: (payload) => axios.put(SPEND_LIMIT_ENDPOINT(), payload),
    meta: { errorHandled: true },
    onSuccess: (res, variables) => {
      setRemoveOpen(false);
      setReachedOpen(false);
      setErrorMessage("");
      if (variables?.hard_cap_usd === null) {
        setHardCapInput("");
      }
      queryClient.setQueryData(LIMIT_QUERY.queryKey, res);
      readAgain();
      enqueueSnackbar(
        variables?.hard_cap_usd === null
          ? "Monthly spend limit removed"
          : "Monthly spend limit updated",
        { variant: "success" },
      );
    },
    onError: showError,
  });

  const addingWarnings = useRef(false);
  const warningsMutation = useMutation({
    mutationFn: async (thresholds) => {
      // Read both again: since this page did, somebody may have removed the
      // limit, chosen other warnings, or set the limit to notices only. Saving
      // warnings makes the limit pause usage, so it is done only where it does.
      const fresh = { staleTime: 0, meta: { errorHandled: true } };
      const [limit, budgets] = await Promise.all([
        queryClient.fetchQuery({ ...LIMIT_QUERY, ...fresh }),
        queryClient.fetchQuery({ ...BUDGETS_QUERY, ...fresh }),
      ]);
      const saved = readLimit(limit);
      const unchanged =
        isOwnLimit(saved) &&
        limitPausesUsage(budgets) &&
        !warningPercents(saved.alert_thresholds).length;
      // Without the amount: the saved one must stay as it is.
      return unchanged
        ? axios.put(SPEND_LIMIT_ENDPOINT(), { alert_thresholds: thresholds })
        : null;
    },
    onSuccess: (res) => {
      setErrorMessage("");
      if (!res) {
        enqueueSnackbar(
          "The limit was changed after this page was opened. No warnings were added.",
          { variant: "info" },
        );
        return;
      }
      queryClient.setQueryData(LIMIT_QUERY.queryKey, res);
      readAgain();
      enqueueSnackbar("Early warnings added", { variant: "success" });
    },
    onError: showError,
    onSettled: () => {
      addingWarnings.current = false;
    },
  });
  const isSaving =
    isChecking || saveMutation.isPending || warningsMutation.isPending;

  if (isLoading && suggestedHardCap == null) {
    return <Skeleton variant="rounded" height={120} />;
  }

  if (!data && suggestedHardCap == null) {
    // Not served here, or not for this person: no card. Any other failure has
    // to say so, or it reads as "nothing is set".
    if (!error || [403, 404, 501].includes(getHttpStatus(error))) return null;
    return (
      <LoadFailedState
        title="Monthly spend limit couldn't be loaded"
        onRetry={refetch}
        retrying={isRefetching}
      />
    );
  }

  const currentHardCap = data?.hard_cap_usd ?? null;
  // Where no notices are sent, the rows under Usage budgets say so.
  const canWarn =
    isOwnLimit(data) && billingPackage?.budget_notices_delivered !== false;
  const warnings = warningPercents(data?.alert_thresholds);
  const usualWarnings = warningPercents(data?.default?.alert_thresholds);
  const trimmedInput = hardCapInput.trim();
  const canRemoveLimit =
    currentHardCap != null && data?.contract_hard_cap_usd == null;
  const canClearViaSave = trimmedInput === "" && canRemoveLimit;

  const saveAmount = (amount) =>
    saveMutation.mutate({ hard_cap_usd: String(amount) });

  const handleSave = async () => {
    if (checkingSpend.current) return;
    setErrorMessage("");
    if (trimmedInput === "") {
      setRemoveOpen(true);
      return;
    }
    const parsed = typedDollars(trimmedInput);
    if (parsed == null) {
      setErrorMessage(AMOUNT_IN_WORDS);
      return;
    }
    if (billingPackage?.total_spend_budgets_enforced === false) {
      saveAmount(parsed);
      return;
    }
    checkingSpend.current = true;
    setIsChecking(true);
    let spend;
    try {
      spend = readSpend(
        await queryClient.fetchQuery({
          ...SPEND_QUERY,
          staleTime: 0,
          meta: { errorHandled: true },
        }),
      );
    } catch {
      spend = { used: 0, isWhole: false };
    } finally {
      checkingSpend.current = false;
      setIsChecking(false);
    }
    const isReached = spend.used >= parsed;
    if (!isReached && spend.isWhole) {
      saveAmount(parsed);
      return;
    }
    setReached({ amount: parsed, used: isReached ? spend.used : null });
    setReachedOpen(true);
  };

  const handleAddWarnings = () => {
    if (addingWarnings.current) return;
    addingWarnings.current = true;
    warningsMutation.mutate(data.default.alert_thresholds);
  };

  return (
    <Section variant="panel" data-testid="spend-limit-card">
      <Stack spacing={2}>
        <Box>
          <Typography variant="subtitle1" fontWeight={600}>
            Monthly Spend Limit
          </Typography>
          <Typography variant="body2" color="text.secondary">
            Set a monthly limit in USD for your organization&apos;s billable
            usage.{" "}
            {whatTheLimitDoes(
              data,
              pausesUsage,
              billingPackage?.total_spend_budgets_enforced,
            )}
          </Typography>
          <Typography variant="caption" component="p" color="text.secondary">
            {LIMIT_COUNTS}
          </Typography>
          {!canEdit && (
            <Typography id={reasonId} variant="caption" color="text.secondary">
              {LIMIT_EDIT_REASON}
            </Typography>
          )}
        </Box>

        {suggestedHardCap != null && (
          <Alert severity="info" data-testid="suggested-hard-cap-banner">
            Suggested monthly spend limit:{" "}
            <strong>{fCurrency(suggestedHardCap)}</strong>
            {currentHardCap != null
              ? ` (current limit: ${fCurrency(currentHardCap)})`
              : ""}
            {canEdit
              ? ". Save below to apply this limit before enabling your add-on."
              : ". Ask an organization Owner or Admin to save it before the add-on is enabled."}
          </Alert>
        )}

        {errorMessage && <Alert severity="error">{errorMessage}</Alert>}

        {canWarn && warnings.length > 0 && (
          <Typography variant="body2" color="text.secondary">
            {`Early warnings are set at ${percentList(warnings)} of this limit.`}
          </Typography>
        )}
        {canWarn && !warnings.length && usualWarnings.length > 0 && (
          <Stack direction="row" spacing={1} alignItems="center">
            <Typography variant="body2" color="text.secondary">
              No early warning is set for this limit.
            </Typography>
            {canEdit && pausesUsage && (
              <Button
                variant="outlined"
                color="inherit"
                size="small"
                disabled={isSaving}
                onClick={handleAddWarnings}
              >
                {`Warn at ${percentList(usualWarnings)}`}
              </Button>
            )}
          </Stack>
        )}

        <Stack
          direction={{ xs: "column", sm: "row" }}
          spacing={1.5}
          alignItems={{ xs: "stretch", sm: "center" }}
        >
          <TextField
            label="Monthly spend limit (USD)"
            type="text"
            inputMode="decimal"
            size="small"
            value={hardCapInput}
            onChange={(e) => {
              setHardCapInput(e.target.value);
              setErrorMessage("");
            }}
            disabled={!canEdit}
            sx={{ maxWidth: 260 }}
            inputProps={{
              "aria-label": "Monthly spend limit (USD)",
              "aria-describedby": describedBy,
            }}
          />
          <Button
            variant="contained"
            size="small"
            onClick={handleSave}
            aria-describedby={describedBy}
            disabled={
              !canEdit || isSaving || (!trimmedInput && !canClearViaSave)
            }
            sx={{ whiteSpace: "nowrap" }}
          >
            {isChecking || saveMutation.isPending
              ? "Saving..."
              : "Save spend limit"}
          </Button>
          <Fade in={canRemoveLimit} unmountOnExit>
            <Button
              variant="outlined"
              color="inherit"
              size="small"
              onClick={() => setRemoveOpen(true)}
              aria-describedby={describedBy}
              disabled={!canEdit || isSaving}
              sx={{ whiteSpace: "nowrap" }}
            >
              Remove limit
            </Button>
          </Fade>
        </Stack>
      </Stack>

      <ConfirmDialog
        open={reachedOpen}
        onClose={() => {
          if (saveMutation.isPending) return;
          setReachedOpen(false);
        }}
        closeDisabled={saveMutation.isPending}
        title={
          reached?.used == null
            ? "This month's spend couldn't be checked"
            : "This limit is already reached"
        }
        content={
          reached?.used == null
            ? `If you have already used ${fMoney(reached?.amount)} or more this month, usage will be paused after you save this limit. Running work can stop partway.`
            : `You have used ${fMoney(reached.used)} this month, and this limit is ${fMoney(reached.amount)}. Usage will be paused after you save it. Running work can stop partway.`
        }
        action={
          <LoadingButton
            size="small"
            variant="contained"
            color="error"
            loading={saveMutation.isPending}
            onClick={() => saveAmount(reached.amount)}
          >
            {reached?.used == null ? "Save anyway" : "Save and pause usage"}
          </LoadingButton>
        }
      />

      <ConfirmDialog
        open={removeOpen}
        onClose={() => {
          if (saveMutation.isPending) return;
          setRemoveOpen(false);
        }}
        closeDisabled={saveMutation.isPending}
        title="Remove spend limit?"
        content="Usage will no longer pause at a monthly limit. The limit and its alerts are also removed from Usage budgets."
        action={
          <LoadingButton
            size="small"
            variant="contained"
            color="error"
            loading={saveMutation.isPending}
            onClick={() => saveMutation.mutate({ hard_cap_usd: null })}
          >
            Remove
          </LoadingButton>
        }
      />
    </Section>
  );
}
