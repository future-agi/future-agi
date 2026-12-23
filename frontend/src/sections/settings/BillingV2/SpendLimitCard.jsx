import { useEffect, useRef, useState } from "react";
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
import Section from "src/components/section";
import { ConfirmDialog } from "src/components/custom-dialog";
import axios from "src/utils/axios";
import { fCurrency } from "src/utils/format-number";
import { formatExactMoney } from "src/sections/common/format/money";
import { getBillingV2Endpoint } from "./retentionConstants";

const SPEND_LIMIT_ENDPOINT = () => getBillingV2Endpoint("spendLimit");

// Dollars with at most two decimals. Number() alone also reads 1e3 and 0x64.
const AMOUNT = /^\d+(\.\d{1,2})?$/;

function removalText({ hard_cap_usd: hardCap, alert_thresholds: thresholds }) {
  // 100 is the limit itself, not a warning before it.
  const early = (thresholds ?? []).filter((pct) => pct < 100);
  const list = new Intl.ListFormat("en").format(early.map((p) => `${p}%`));
  const amount = formatExactMoney(hardCap, { grouping: true });
  return `Usage is then no longer paused at ${amount}.${
    list ? ` The warnings at ${list} are removed too.` : ""
  }`;
}

function parseSuggestedHardCap() {
  if (typeof window === "undefined") return null;
  const params = new URLSearchParams(window.location.search || "");
  const raw = params.get("suggested_hard_cap");
  if (!raw) return null;
  const num = Number(raw);
  return Number.isFinite(num) && num > 0 ? num : null;
}

export default function SpendLimitCard() {
  const queryClient = useQueryClient();
  const suggestedHardCap = parseSuggestedHardCap();

  const { data, isLoading, isError } = useQuery({
    queryKey: ["v2-spend-limit"],
    queryFn: () => axios.get(SPEND_LIMIT_ENDPOINT()),
    select: (res) => res?.data?.result ?? null,
    retry: false,
  });

  const [hardCapInput, setHardCapInput] = useState(() =>
    suggestedHardCap != null ? String(suggestedHardCap) : "",
  );
  const [errorMessage, setErrorMessage] = useState("");
  const [askingToRemove, setAskingToRemove] = useState(false);
  // The question names the limit as it is now. Its last text stays while the
  // dialog closes, when the limit is already gone.
  const question = useRef("");
  if (data?.hard_cap_usd != null) question.current = removalText(data);
  const amountField = useRef(null);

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
    meta: { errorHandled: true },
    onSettled: () => setAskingToRemove(false),
    onSuccess: (res, variables) => {
      setErrorMessage("");
      if (variables?.hard_cap_usd == null) {
        setHardCapInput("");
      }
      queryClient.setQueryData(["v2-spend-limit"], res);
      queryClient.invalidateQueries({ queryKey: ["v2-spend-limit"] });
      queryClient.invalidateQueries({ queryKey: ["v2-budgets"] });
      enqueueSnackbar(
        variables?.hard_cap_usd == null
          ? "Monthly spend limit removed"
          : "Monthly spend limit updated",
        { variant: "success" },
      );
    },
    onError: (err) => {
      const msg =
        err?.result ||
        err?.response?.data?.result ||
        err?.response?.data?.message ||
        err?.message ||
        "Could not update monthly spend limit.";
      setErrorMessage(typeof msg === "string" ? msg : "Validation failed.");
    },
  });

  if (isLoading && suggestedHardCap == null) {
    return <Skeleton variant="rounded" height={120} />;
  }

  if ((isError || !data) && suggestedHardCap == null) {
    return null;
  }

  const currentHardCap = data?.hard_cap_usd ?? null;
  const trimmedInput = hardCapInput.trim();
  // The server does not remove a limit that a contract asks for.
  const canRemove =
    currentHardCap != null && data?.contract_hard_cap_usd == null;
  const canClearViaSave = trimmedInput === "" && canRemove;

  const askToRemove = () => {
    setErrorMessage("");
    setAskingToRemove(true);
  };

  const keepLimit = () => {
    if (saveMutation.isPending) return;
    setAskingToRemove(false);
    // An empty field would read as if there were no limit.
    if (trimmedInput === "") setHardCapInput(String(currentHardCap));
  };

  const handleSave = () => {
    if (trimmedInput === "") {
      askToRemove();
      return;
    }
    setErrorMessage("");
    const parsed = Number(trimmedInput);
    // More digits than a number can hold become Infinity, which JSON sends as
    // null, and null removes the limit.
    if (!AMOUNT.test(trimmedInput) || !Number.isFinite(parsed) || parsed <= 0) {
      setErrorMessage("Enter the limit in dollars, for example 150 or 150.50.");
      return;
    }
    saveMutation.mutate({ hard_cap_usd: parsed });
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
            inputRef={amountField}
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
          {canRemove && (
            <Button
              variant="outlined"
              color="inherit"
              size="small"
              onClick={askToRemove}
              disabled={saveMutation.isPending}
              sx={{ whiteSpace: "nowrap" }}
            >
              Remove limit
            </Button>
          )}
        </Stack>
      </Stack>

      <ConfirmDialog
        open={askingToRemove}
        onClose={keepLimit}
        closeDisabled={saveMutation.isPending}
        focusCancel
        TransitionProps={{
          // The button that opened the question is gone with the limit.
          onExited: () => {
            if (currentHardCap == null) amountField.current?.focus();
          },
        }}
        title="Remove the monthly spend limit?"
        content={question.current}
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            disabled={saveMutation.isPending}
            onClick={() => saveMutation.mutate({ hard_cap_usd: null })}
          >
            {saveMutation.isPending ? "Removing..." : "Remove limit"}
          </Button>
        }
      />
    </Section>
  );
}
