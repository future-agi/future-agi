import { useEffect, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Box,
  Button,
  Skeleton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import LoadFailedState from "src/components/load-failed-state";
import Section from "src/components/section";
import axios from "src/utils/axios";
import { fCurrency } from "src/utils/format-number";
import { useGatewayAdmin } from "src/sections/gateway/hooks/useGatewayAdmin";
import { getBillingV2Endpoint, getHttpStatus } from "./retentionConstants";

const SPEND_LIMIT_ENDPOINT = () => getBillingV2Endpoint("spendLimit");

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

export default function SpendLimitCard() {
  const queryClient = useQueryClient();
  const suggestedHardCap = parseSuggestedHardCap();

  const { data, isLoading, error, refetch, isRefetching } = useQuery({
    queryKey: ["v2-spend-limit"],
    queryFn: () => axios.get(SPEND_LIMIT_ENDPOINT()),
    select: (res) => res?.data?.result ?? null,
    retry: false,
    meta: { errorHandled: true },
  });
  const { canEdit } = useGatewayAdmin();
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

  useEffect(() => {
    if (suggestedHardCap != null) {
      setHardCapInput(String(suggestedHardCap));
      return;
    }
    setHardCapInput(
      data?.hard_cap_usd != null ? String(data.hard_cap_usd) : "",
    );
  }, [data?.hard_cap_usd, suggestedHardCap]);

  const saveMutation = useMutation({
    mutationFn: (payload) => axios.put(SPEND_LIMIT_ENDPOINT(), payload),
    onSuccess: (res, variables) => {
      setErrorMessage("");
      if (variables?.hard_cap_usd === null) {
        setHardCapInput("");
      }
      queryClient.setQueryData(["v2-spend-limit"], res);
      queryClient.invalidateQueries({ queryKey: ["v2-spend-limit"] });
      queryClient.invalidateQueries({ queryKey: ["v2-budgets"] });
      enqueueSnackbar(
        variables?.hard_cap_usd === null
          ? "Monthly spend limit removed"
          : "Monthly spend limit updated",
        { variant: "success" },
      );
    },
    onError: (err) => {
      const msg =
        err?.response?.data?.result ||
        err?.response?.data?.message ||
        err?.message ||
        "Could not update monthly spend limit.";
      setErrorMessage(typeof msg === "string" ? msg : "Validation failed.");
      // The limit may have been changed or removed since this page read it.
      queryClient.invalidateQueries({ queryKey: ["v2-spend-limit"] });
      queryClient.invalidateQueries({ queryKey: ["v2-budgets"] });
    },
  });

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
  // A contract's cap is not a limit that somebody saved on this card.
  const hasOwnLimit = currentHardCap != null && data?.source !== "contract";
  // Where no notices are sent, the rows under Usage budgets say so.
  const canWarn =
    hasOwnLimit && billingPackage?.budget_notices_delivered !== false;
  const warnings = warningPercents(data?.alert_thresholds);
  const usualWarnings = warningPercents(data?.default?.alert_thresholds);
  const trimmedInput = hardCapInput.trim();
  const canClearViaSave = trimmedInput === "" && currentHardCap != null;

  const handleSave = () => {
    setErrorMessage("");
    if (trimmedInput === "") {
      if (currentHardCap != null) {
        saveMutation.mutate({ hard_cap_usd: null });
      }
      return;
    }
    const parsed = Number(trimmedInput);
    if (!Number.isFinite(parsed) || parsed <= 0) {
      setErrorMessage("Enter a valid positive spend limit in USD.");
      return;
    }
    saveMutation.mutate({ hard_cap_usd: parsed });
  };

  const handleRemove = () => {
    if (currentHardCap == null || saveMutation.isPending) return;
    setErrorMessage("");
    saveMutation.mutate({ hard_cap_usd: null });
  };

  return (
    <Section variant="panel" data-testid="spend-limit-card">
      <Stack spacing={2}>
        <Box>
          <Typography variant="subtitle1" fontWeight={600}>
            Monthly Spend Limit
          </Typography>
          <Typography variant="body2" color="text.secondary">
            Set a hard monthly USD cap across your organization&apos;s billable
            usage.
          </Typography>
        </Box>

        {suggestedHardCap != null && (
          <Alert severity="info" data-testid="suggested-hard-cap-banner">
            Suggested monthly spend limit:{" "}
            <strong>{fCurrency(suggestedHardCap)}</strong>
            {currentHardCap != null
              ? ` (current limit: ${fCurrency(currentHardCap)})`
              : ""}
            . Save below to apply this limit before enabling your add-on.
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
            {canEdit && (
              <Button
                variant="outlined"
                color="inherit"
                size="small"
                disabled={saveMutation.isPending}
                onClick={() =>
                  // Without the amount: the saved one may have changed since
                  // this page read it, and must stay as it is.
                  saveMutation.mutate({
                    alert_thresholds: data.default.alert_thresholds,
                  })
                }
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
            label="Monthly hard cap (USD)"
            type="text"
            inputMode="decimal"
            size="small"
            value={hardCapInput}
            onChange={(e) => {
              setHardCapInput(e.target.value);
              setErrorMessage("");
            }}
            sx={{ maxWidth: 260 }}
            inputProps={{ "aria-label": "Monthly hard cap (USD)" }}
          />
          <Button
            variant="contained"
            size="small"
            onClick={handleSave}
            disabled={
              saveMutation.isPending || (!trimmedInput && !canClearViaSave)
            }
            sx={{ whiteSpace: "nowrap" }}
          >
            {saveMutation.isPending ? "Saving..." : "Save spend limit"}
          </Button>
          {currentHardCap != null && (
            <Button
              variant="outlined"
              color="inherit"
              size="small"
              onClick={handleRemove}
              disabled={saveMutation.isPending}
              sx={{ whiteSpace: "nowrap" }}
            >
              Remove limit
            </Button>
          )}
        </Stack>
      </Stack>
    </Section>
  );
}
