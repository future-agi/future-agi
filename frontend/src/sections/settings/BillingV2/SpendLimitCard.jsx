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
import Section from "src/components/section";
import axios from "src/utils/axios";
import { fCurrency } from "src/utils/format-number";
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

export default function SpendLimitCard() {
  const queryClient = useQueryClient();
  const suggestedHardCap = parseSuggestedHardCap();

  const { data, isLoading, isError } = useQuery({
    queryKey: ["v2-spend-limit"],
    queryFn: async () => {
      try {
        return await axios.get(SPEND_LIMIT_ENDPOINT());
      } catch (err) {
        // The server refuses plans whose usage this limit cannot count. That
        // is an answer, not a failure: no error toast on every visit.
        if (getHttpStatus(err) === 400) return null;
        throw err;
      }
    },
    select: (res) => res?.data?.result ?? null,
    retry: false,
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
    if (data?.hard_cap_usd != null) {
      setHardCapInput(String(data.hard_cap_usd));
    }
  }, [data?.hard_cap_usd, suggestedHardCap]);

  const saveMutation = useMutation({
    mutationFn: (payload) => axios.put(SPEND_LIMIT_ENDPOINT(), payload),
    onSuccess: (res) => {
      setErrorMessage("");
      queryClient.setQueryData(["v2-spend-limit"], res);
      queryClient.invalidateQueries({ queryKey: ["v2-spend-limit"] });
      enqueueSnackbar("Monthly spend limit updated", { variant: "success" });
    },
    onError: (err) => {
      // The shared client rejects with the response body itself.
      const msg =
        err?.result ||
        err?.response?.data?.result ||
        err?.response?.data?.message ||
        err?.message ||
        "Could not update monthly spend limit.";
      setErrorMessage(typeof msg === "string" ? msg : "Validation failed.");
    },
  });

  if (isLoading) {
    return <Skeleton variant="rounded" height={120} />;
  }

  // null: this plan has no spend limit, so a suggested one is not offered
  // either. A read that only failed still lets a suggested limit be saved.
  if (data === null || ((isError || !data) && suggestedHardCap == null)) {
    return null;
  }

  const currentHardCap = data?.hard_cap_usd ?? null;

  const handleSave = () => {
    setErrorMessage("");
    const parsed = Number(hardCapInput);
    if (!Number.isFinite(parsed) || parsed <= 0) {
      setErrorMessage("Enter a valid positive spend limit in USD.");
      return;
    }
    saveMutation.mutate({ hard_cap_usd: parsed });
  };

  return (
    <Section variant="panel" sx={{ p: 3 }} data-testid="spend-limit-card">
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
          alignItems={{ xs: "stretch", sm: "flex-start" }}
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
            size="medium"
            onClick={handleSave}
            disabled={saveMutation.isPending || !hardCapInput.trim()}
          >
            {saveMutation.isPending ? "Saving..." : "Save spend limit"}
          </Button>
        </Stack>
      </Stack>
    </Section>
  );
}
