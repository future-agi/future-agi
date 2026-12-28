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
import { getBillingV2Endpoint, getHttpStatus } from "./retentionConstants";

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

function parseSuggestedHardCap() {
  if (typeof window === "undefined") return null;
  const params = new URLSearchParams(window.location.search || "");
  const raw = params.get("suggested_hard_cap");
  if (!raw) return null;
  const num = Number(raw);
  return Number.isFinite(num) && num > 0 ? num : null;
}

const GROUPED_AMOUNT = /^\d{1,3}(,\d{3})+(\.\d*)?$/;
const PLAIN_AMOUNT = /^\d{1,10}(\.\d{0,2})?$/;

export const AMOUNT_IN_WORDS =
  "Enter a positive amount in US dollars, such as 250 or 99.50.";

// The amount in dollars that was typed, or null. Number() alone would also read
// 1e3 as 1,000 and 0x64 as 100.
export function typedDollars(text) {
  const typed = text.trim();
  const plain = GROUPED_AMOUNT.test(typed) ? typed.replaceAll(",", "") : typed;
  const amount = PLAIN_AMOUNT.test(plain) ? Number(plain) : 0;
  return amount > 0 ? amount : null;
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

const LIMIT_COUNTS =
  "It counts this month's usage charges, without your platform fee and AI Gateway model spend paid with AI Gateway credits.";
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
  const isSaving = saveMutation.isPending || warningsMutation.isPending;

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

  const handleSave = () => {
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
    saveMutation.mutate({ hard_cap_usd: String(parsed) });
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
            {saveMutation.isPending ? "Saving..." : "Save spend limit"}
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
