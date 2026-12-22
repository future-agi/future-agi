import { useEffect, useState } from "react";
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
import Section from "src/components/section";
import axios from "src/utils/axios";
import { fCurrency } from "src/utils/format-number";
import { getBillingV2Endpoint } from "./retentionConstants";

const SPEND_LIMIT_ENDPOINT = () => getBillingV2Endpoint("spendLimit");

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

  const saveMutation = useMutation({
    mutationFn: (payload) => axios.put(SPEND_LIMIT_ENDPOINT(), payload),
    meta: { errorHandled: true },
    onSuccess: (res, variables) => {
      setRemoveOpen(false);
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
      setRemoveOpen(false);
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
  const canRemoveLimit =
    currentHardCap != null && data?.contract_hard_cap_usd == null;
  const canClearViaSave = trimmedInput === "" && canRemoveLimit;

  const handleSave = () => {
    setErrorMessage("");
    if (trimmedInput === "") {
      setRemoveOpen(true);
      return;
    }
    const parsed = Number(trimmedInput);
    if (!Number.isFinite(parsed) || parsed <= 0) {
      setErrorMessage("Enter a valid positive spend limit in USD.");
      return;
    }
    saveMutation.mutate({ hard_cap_usd: String(parsed) });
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
          <Fade in={canRemoveLimit} unmountOnExit>
            <Button
              variant="outlined"
              color="inherit"
              size="small"
              onClick={() => setRemoveOpen(true)}
              disabled={saveMutation.isPending}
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
