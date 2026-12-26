/**
 * Billing details: whose name, address and tax ID stand on the organization's
 * invoices. The form sends only the fields that were changed; the server
 * leaves the others as they are.
 */

import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Autocomplete,
  Box,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  Skeleton,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import { LoadingButton } from "@mui/lab";
import { enqueueSnackbar } from "notistack";
import { countries } from "src/assets/data";
import { ClosableDialog } from "src/components/custom-dialog";
import LoadFailedState from "src/components/load-failed-state";
import Section from "src/components/section";
import { useUpdateBillingSettings } from "src/hooks/use-billing-settings";
import { useGatewayAdmin } from "src/sections/gateway/hooks/useGatewayAdmin";
import { endpoints } from "src/utils/axios";
import { getInlineActionErrorMessage } from "src/utils/errorUtils";
import { replayBlockProps } from "src/utils/replay-block";
import { DETAILS_ANCHOR } from "./billingDetailsLink";
import { getHttpStatus } from "./retentionConstants";
import { useRawBillingSettings } from "./useRawBillingSettings";

const DETAILS_EDIT_REASON =
  "Only an organization Owner or Admin can change the billing details.";

// The server's names of the fields, with the longest text it stores for each.
const FIELD_LENGTHS = Object.freeze({
  company: 100,
  name: 100,
  email: 254,
  billing_address1: 255,
  billing_address2: 255,
  city: 100,
  state: 100,
  postal_code: 20,
  country: 100,
  tax_id: 50,
});
const FIELD_NAMES = Object.keys(FIELD_LENGTHS);

// The server takes the countries of ISO 3166, which has no code for Kosovo.
const COUNTRY_OPTIONS = countries.filter(({ code }) => code && code !== "XK");

// The server keeps a country as it was sent: two letters or an English name.
// One that is not in the list is shown as it stands there.
function countryOption(stored) {
  if (!stored) return null;
  const text = stored.toLowerCase();
  return (
    COUNTRY_OPTIONS.find(
      ({ code, label }) =>
        code.toLowerCase() === text || label.toLowerCase() === text,
    ) || { code: stored, label: stored }
  );
}

function changedFields(form, before) {
  return Object.fromEntries(
    FIELD_NAMES.map((field) => [field, form[field].trim()]).filter(
      ([field, value]) => value !== before[field].trim(),
    ),
  );
}

function addressLine(details) {
  return [
    details.billing_address1,
    details.billing_address2,
    details.city,
    details.state,
    details.postal_code,
    countryOption(details.country)?.label,
  ]
    .filter(Boolean)
    .join(", ");
}

function BillingDetailsForm({ details, onClose, onBusy }) {
  const [before, setBefore] = useState(() =>
    Object.fromEntries(FIELD_NAMES.map((name) => [name, details[name] || ""])),
  );
  const [form, setForm] = useState(before);
  const [fieldErrors, setFieldErrors] = useState({});
  const [refusal, setRefusal] = useState("");
  // Saved, but the server asks to look at the tax ID again.
  const [note, setNote] = useState("");

  const save = useUpdateBillingSettings({
    meta: { errorHandled: true },
    onSuccess: (reply) => {
      enqueueSnackbar("Billing details saved", { variant: "success" });
      const asked = reply?.data?.result?.tax_id_note;
      if (!asked) {
        onClose();
        return;
      }
      setBefore(form);
      setNote(asked);
    },
    onError: (error) => {
      const named = Object.fromEntries(
        FIELD_NAMES.filter((field) => error?.details?.[field]?.[0]).map(
          (field) => [field, error.details[field][0]],
        ),
      );
      setFieldErrors(named);
      setRefusal(
        Object.keys(named).length
          ? ""
          : getInlineActionErrorMessage(
              error,
              "The billing details couldn't be saved. Try again in a moment.",
            ),
      );
    },
    onSettled: () => onBusy(false),
  });

  const changes = changedFields(form, before);
  const nothingChanged = Object.keys(changes).length === 0;

  const setField = (field, value) => {
    setForm((prev) => ({ ...prev, [field]: value }));
    setFieldErrors({});
    setRefusal("");
    setNote("");
  };

  const handleSubmit = (event) => {
    event.preventDefault();
    if (nothingChanged || save.isPending) return;
    // The number is checked against the rules of its country.
    if (
      form.tax_id.trim() &&
      !form.country &&
      ("tax_id" in changes || "country" in changes)
    ) {
      setFieldErrors({ country: "Choose the country of the tax ID." });
      return;
    }
    setFieldErrors({});
    setRefusal("");
    onBusy(true);
    save.mutate(changes);
  };

  const field = (name, label, { helperText, ...props } = {}) => (
    <TextField
      label={label}
      size="small"
      fullWidth
      value={form[name]}
      onChange={(event) => setField(name, event.target.value)}
      error={Boolean(fieldErrors[name])}
      helperText={fieldErrors[name] || helperText}
      inputProps={{ maxLength: FIELD_LENGTHS[name] }}
      {...props}
    />
  );
  const twoColumns = {
    display: "grid",
    gap: 2,
    gridTemplateColumns: { xs: "1fr", sm: "1fr 1fr" },
  };

  return (
    // A flex column, so that the fields scroll and the buttons stay in view.
    <Box
      component="form"
      onSubmit={handleSubmit}
      noValidate
      sx={{ display: "flex", flexDirection: "column", minHeight: 0 }}
    >
      <DialogContent>
        <Stack spacing={2} mt={1} {...replayBlockProps()}>
          {field("company", "Company", {
            helperText:
              "The name on the invoice. Without a company it is the contact name.",
            autoComplete: "organization",
            autoFocus: true,
          })}
          <Box sx={twoColumns}>
            {field("name", "Contact name", { autoComplete: "name" })}
            {field("email", "Billing email", {
              type: "email",
              autoComplete: "email",
            })}
          </Box>
          {field("billing_address1", "Address", {
            autoComplete: "address-line1",
          })}
          {field("billing_address2", "Address, second line", {
            autoComplete: "address-line2",
          })}
          <Box sx={twoColumns}>
            {field("city", "City", { autoComplete: "address-level2" })}
            {field("postal_code", "Postal code", {
              autoComplete: "postal-code",
            })}
            {field("state", "State or region", {
              autoComplete: "address-level1",
            })}
            <Autocomplete
              size="small"
              options={COUNTRY_OPTIONS}
              value={countryOption(form.country)}
              onChange={(_event, option) =>
                setField("country", option?.code || "")
              }
              isOptionEqualToValue={(option, value) =>
                option.code === value.code
              }
              renderInput={(params) => (
                <TextField
                  {...params}
                  label="Country"
                  error={Boolean(fieldErrors.country)}
                  helperText={fieldErrors.country}
                />
              )}
            />
          </Box>
          {field("tax_id", "Tax ID", {
            helperText: form.country
              ? `The tax number of your company in ${countryOption(form.country).label}.`
              : "The VAT, GST or EIN number, such as DE123456789.",
          })}
        </Stack>
      </DialogContent>
      {/* Below the fields, which scroll on a small screen. */}
      {refusal && (
        <Alert severity="error" sx={{ mx: 2.5, mt: 1, flexShrink: 0 }}>
          {refusal}
        </Alert>
      )}
      {note && (
        <Alert severity="warning" sx={{ mx: 2.5, mt: 1, flexShrink: 0 }}>
          {note}
        </Alert>
      )}
      <DialogActions>
        <Button onClick={onClose} disabled={save.isPending}>
          {note ? "Done" : "Cancel"}
        </Button>
        <LoadingButton
          type="submit"
          variant="contained"
          size="small"
          loading={save.isPending}
          disabled={nothingChanged}
        >
          Save details
        </LoadingButton>
      </DialogActions>
    </Box>
  );
}

BillingDetailsForm.propTypes = {
  details: PropTypes.object.isRequired,
  onClose: PropTypes.func.isRequired,
  onBusy: PropTypes.func.isRequired,
};

export default function BillingDetails() {
  const { canEdit } = useGatewayAdmin();
  const headingId = useId();
  const reasonId = useId();
  const [open, setOpen] = useState(
    () => window.location.hash === `#${DETAILS_ANCHOR}`,
  );
  const [busy, setBusy] = useState(false);
  const {
    data: details,
    isLoading,
    error,
    refetch,
    isRefetching,
  } = useRawBillingSettings();

  if (!endpoints?.stripe?.updateBillingDetails) return null;

  const close = () => {
    if (!busy) setOpen(false);
  };
  const rows = details && [
    ["Company", details.company],
    ["Contact name", details.name],
    ["Billing email", details.email],
    ["Address", addressLine(details)],
    ["Tax ID", details.tax_id],
  ];

  let body = null;
  if (rows) {
    body = (
      <Section variant="panel" sx={{ p: 2, borderRadius: 2 }}>
        <Box
          component="dl"
          {...replayBlockProps()}
          sx={{
            m: 0,
            display: "grid",
            gridTemplateColumns: { xs: "1fr", sm: "160px minmax(0, 1fr)" },
            columnGap: 2,
            rowGap: { xs: 0.25, sm: 1 },
          }}
        >
          {rows.map(([label, value]) => (
            <React.Fragment key={label}>
              <Typography component="dt" variant="body2" color="text.secondary">
                {label}
              </Typography>
              <Typography
                component="dd"
                variant="body2"
                color={value ? "text.primary" : "text.secondary"}
                sx={{
                  m: 0,
                  mb: { xs: 1, sm: 0 },
                  overflowWrap: "anywhere",
                }}
              >
                {value || "Not set"}
              </Typography>
            </React.Fragment>
          ))}
        </Box>
      </Section>
    );
  } else if (isLoading) {
    body = <Skeleton variant="rounded" height={140} />;
  } else if ([403, 404, 501].includes(getHttpStatus(error))) {
    // Not served here, or not for this person.
    return null;
  } else {
    body = (
      <LoadFailedState
        title="Billing details couldn't be loaded"
        onRetry={refetch}
        retrying={isRefetching}
      />
    );
  }

  return (
    <Box
      component="section"
      aria-labelledby={headingId}
      data-testid="billing-details"
    >
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="flex-start"
        spacing={2}
        mb={2}
      >
        <Box minWidth={0}>
          <Typography id={headingId} variant="subtitle1" fontWeight={600}>
            Billing details
          </Typography>
          <Typography variant="body2" color="text.secondary">
            They stand on your next invoices. Invoices you already have keep
            their company name and tax ID.
          </Typography>
          {!canEdit && (
            <Typography id={reasonId} variant="caption" color="text.secondary">
              {DETAILS_EDIT_REASON}
            </Typography>
          )}
        </Box>
        <Button
          variant="outlined"
          size="small"
          onClick={() => setOpen(true)}
          disabled={!canEdit || !details}
          aria-describedby={canEdit ? undefined : reasonId}
          sx={{ flexShrink: 0 }}
        >
          Edit details
        </Button>
      </Stack>
      {body}
      <ClosableDialog
        open={canEdit && open && Boolean(details)}
        onClose={close}
        maxWidth="sm"
        fullWidth
      >
        <DialogTitle>Edit billing details</DialogTitle>
        <BillingDetailsForm
          details={details || {}}
          onClose={() => setOpen(false)}
          onBusy={setBusy}
        />
      </ClosableDialog>
    </Box>
  );
}
