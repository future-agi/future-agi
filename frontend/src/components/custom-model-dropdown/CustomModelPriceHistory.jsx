import {
  Alert,
  Box,
  Button,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Typography,
} from "@mui/material";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import PropTypes from "prop-types";
import React, { useMemo, useState } from "react";
import axios, { endpoints } from "src/utils/axios";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import Section from "src/components/section";

const RATE_FIELDS = [
  ["input_token_cost", "Input per 1M tokens", true],
  ["output_token_cost", "Output per 1M tokens", true],
  ["cache_read_token_cost", "Cache read per 1M tokens", false],
  ["cache_write_token_cost", "Cache write per 1M tokens", false],
  ["reasoning_token_cost", "Reasoning per 1M tokens", false],
];

// Blank detail rates are priced at the input (cache) or output (reasoning) rate.
const COLUMNS = [
  ["input_token_cost", "Input"],
  ["output_token_cost", "Output"],
  ["cache_read_token_cost", "Cache read", "Uses input rate"],
  ["cache_write_token_cost", "Cache write", "Uses input rate"],
  ["reasoning_token_cost", "Reasoning", "Uses output rate"],
];

const EMPTY_FORM = {
  effective_from: "",
  ...Object.fromEntries(RATE_FIELDS.map(([field]) => [field, ""])),
};

const priceQueryKey = (modelId) => ["custom-model-prices", modelId];

const byEffectiveFrom = (a, b) =>
  new Date(a.effective_from) - new Date(b.effective_from);

// Mirrors ingest selection: the latest price that has started, else the earliest.
const currentPriceIndex = (rows, now = Date.now()) => {
  let index = rows.length ? 0 : -1;
  rows.forEach((row, i) => {
    if (new Date(row.effective_from).getTime() <= now) index = i;
  });
  return index;
};

// The server takes a start up to five minutes old (PRICE_BACKDATE_SKEW in
// custom_model_prices.py), so the current minute is always accepted.
const START_TOLERANCE_MS = 5 * 60 * 1000;
const START_IN_PAST =
  "Choose the current time or a later one. A price can't start in the past, because costs already stored don't change.";

const validate = (form) => {
  const errors = {};
  const start = new Date(form.effective_from).getTime();
  if (!form.effective_from || Number.isNaN(start)) {
    errors.effective_from = "Effective date is required";
  } else if (start < Date.now() - START_TOLERANCE_MS) {
    errors.effective_from = START_IN_PAST;
  }
  RATE_FIELDS.forEach(([field, , required]) => {
    const value = form[field].trim();
    if (value === "") {
      if (required) errors[field] = "Rate is required";
    } else if (!Number.isFinite(Number(value))) {
      errors[field] = "Enter a number";
    } else if (Number(value) < 0) {
      errors[field] = "Rate must be 0 or more";
    }
  });
  return errors;
};

const serverMessage = (error) => {
  const data = error?.response?.data;
  const candidates = [
    data?.message,
    data?.result,
    data?.detail,
    error?.message,
  ];
  if (data && typeof data === "object") {
    Object.values(data).forEach((value) => {
      if (Array.isArray(value) && typeof value[0] === "string") {
        candidates.push(value[0]);
      }
    });
  }
  const message = candidates.find(
    (value) => typeof value === "string" && value,
  );
  // The server's sentence for a past start tells API users which field to
  // send. The form has no such choice; a slow clock here can still get it.
  if (message?.includes("late_spans_only")) return START_IN_PAST;
  return message ?? "Could not add the price. Please try again.";
};

const CustomModelPriceHistory = ({ modelId }) => {
  const queryClient = useQueryClient();
  const url = endpoints.settings.customModal.customModelPrices(modelId);
  const [form, setForm] = useState(EMPTY_FORM);
  const [errors, setErrors] = useState({});

  const { data, isLoading, isError } = useQuery({
    queryKey: priceQueryKey(modelId),
    queryFn: () => axios.get(url),
    select: (response) => response.data?.result ?? [],
    enabled: !!modelId,
  });
  const rows = useMemo(
    () => (Array.isArray(data) ? [...data].sort(byEffectiveFrom) : []),
    [data],
  );
  const currentIndex = currentPriceIndex(rows);

  const {
    mutate,
    isPending,
    error: submitError,
    reset: resetSubmit,
  } = useMutation({
    mutationFn: (payload) => axios.post(url, payload),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: priceQueryKey(modelId) });
      ["model-list", "custom-models", "customModals"].forEach((key) =>
        queryClient.invalidateQueries({ queryKey: [key] }),
      );
      setForm(EMPTY_FORM);
      enqueueSnackbar("Price added", { variant: "success" });
    },
  });

  const onChange = ({ target: { name, value } }) => {
    setForm((current) => ({ ...current, [name]: value }));
    setErrors((current) => ({ ...current, [name]: undefined }));
  };

  const onSubmit = (event) => {
    event.preventDefault();
    event.stopPropagation();
    if (isPending) return;
    const nextErrors = validate(form);
    setErrors(nextErrors);
    if (Object.keys(nextErrors).length) return;
    resetSubmit();
    mutate({
      // datetime-local is the user's local time; send an absolute instant.
      effective_from: new Date(form.effective_from).toISOString(),
      ...Object.fromEntries(
        RATE_FIELDS.filter(([field]) => form[field].trim() !== "").map(
          ([field]) => [field, Number(form[field])],
        ),
      ),
    });
  };

  return (
    <Section
      title="Price history"
      description="Rates are USD per 1M tokens. Spans are priced at ingest with the price in effect at their start time; past spans are never re-priced."
    >
      {isError ? (
        <Alert severity="error">Could not load price history.</Alert>
      ) : (
        <Table size="small" aria-label="Price history">
          <TableHead>
            <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
              <TableCell>Effective from</TableCell>
              {COLUMNS.map(([field, label]) => (
                <TableCell key={field} align="right">
                  {label}
                </TableCell>
              ))}
              <TableCell>Status</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {rows.map((row, index) => (
              <TableRow
                key={row.id}
                hover
                data-price-id={row.id}
                selected={index === currentIndex}
                sx={{ height: ROW_HEIGHT.default }}
              >
                <TableCell>
                  <Typography typography="s1">
                    {new Date(row.effective_from).toLocaleString()}
                  </Typography>
                </TableCell>
                {COLUMNS.map(([field, , fallback]) => (
                  <TableCell key={field} align="right">
                    {row[field] === null || row[field] === undefined ? (
                      <Typography typography="s3" color="text.secondary">
                        {fallback ?? "-"}
                      </Typography>
                    ) : (
                      <Typography typography="s1">
                        {String(row[field])}
                      </Typography>
                    )}
                  </TableCell>
                ))}
                <TableCell>
                  <Typography
                    typography="s3"
                    color={
                      index === currentIndex ? "text.primary" : "text.secondary"
                    }
                  >
                    {index === currentIndex
                      ? "In effect"
                      : index > currentIndex
                        ? "Scheduled"
                        : "Past"}
                  </Typography>
                </TableCell>
              </TableRow>
            ))}
            {!isLoading && rows.length === 0 && (
              <TableRow sx={{ height: ROW_HEIGHT.default }}>
                <TableCell colSpan={COLUMNS.length + 2}>
                  <Typography typography="s1" color="text.secondary">
                    No price history yet. The model&apos;s saved input and
                    output prices are used.
                  </Typography>
                </TableCell>
              </TableRow>
            )}
          </TableBody>
        </Table>
      )}

      <Box
        component="form"
        noValidate
        aria-label="Add price"
        onSubmit={onSubmit}
        sx={{ display: "flex", flexDirection: "column", gap: 1.5, mt: 2 }}
      >
        <Typography typography="m3" color="text.primary">
          Add price
        </Typography>
        {submitError && (
          <Alert severity="error">{serverMessage(submitError)}</Alert>
        )}
        <TextField
          id={`price-effective-from-${modelId}`}
          name="effective_from"
          label="Effective from"
          type="datetime-local"
          size="small"
          fullWidth
          disabled={isPending}
          InputLabelProps={{ shrink: true }}
          value={form.effective_from}
          onChange={onChange}
          error={!!errors.effective_from}
          helperText={errors.effective_from}
        />
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fill, minmax(180px, 1fr))",
            gap: 1.5,
          }}
        >
          {RATE_FIELDS.map(([field, label, required]) => (
            <TextField
              key={field}
              id={`price-${field}-${modelId}`}
              name={field}
              label={label}
              type="number"
              size="small"
              disabled={isPending}
              inputProps={{ min: 0, step: "any" }}
              value={form[field]}
              onChange={onChange}
              error={!!errors[field]}
              helperText={
                errors[field] ??
                (required
                  ? undefined
                  : field === "reasoning_token_cost"
                    ? "Blank uses output rate"
                    : "Blank uses input rate")
              }
            />
          ))}
        </Box>
        <Button
          type="submit"
          variant="outlined"
          size="small"
          disabled={isPending}
          sx={{ alignSelf: "flex-start" }}
        >
          Add price
        </Button>
      </Box>
    </Section>
  );
};

CustomModelPriceHistory.propTypes = {
  modelId: PropTypes.string.isRequired,
};

export default CustomModelPriceHistory;
