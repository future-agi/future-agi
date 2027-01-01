import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import DialogActions from "@mui/material/DialogActions";
import DialogContent from "@mui/material/DialogContent";
import DialogTitle from "@mui/material/DialogTitle";
import FormControlLabel from "@mui/material/FormControlLabel";
import IconButton from "@mui/material/IconButton";
import Stack from "@mui/material/Stack";
import Switch from "@mui/material/Switch";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";

import { ClosableDialog } from "src/components/custom-dialog";
import SvgColor from "src/components/svg-color";
import { replayBlockProps } from "src/utils/replay-block";
import { Glyph } from "../settings/ui";

import RecordedOnly from "../settings/ui/RecordedOnly";
import NotificationFilters from "../notification-filters/NotificationFilters";
import { cleanFilters } from "../notification-filters/filterModel";
import {
  WEBHOOK_EVENTS,
  offeredWebhookEvents,
  onlyUnproduced,
} from "./webhookEvents";
import { smallFieldSx } from "../components/frame/fieldRow";

const HTTP_WARNING =
  "This URL uses HTTP, so payloads with your organization's event data travel unencrypted. Use an HTTPS URL.";

// The server's rule for a webhook name (futureagi/agentcc/validators.py),
// checked on the trimmed name: it refuses any other name with a 400.
const NAME_PATTERN = /^[A-Za-z0-9_-]+$/;
const NAME_RULE = "Letters, digits, _ and -, like prod-alerts";

const EMPTY_FORM = {
  name: "",
  url: "",
  secret: "",
  events: [],
  description: "",
  is_active: true,
  filters: {},
};

// A new webhook offers every event the gateway produces, including guardrail
// events while the node pipeline is off. Their description states when they
// fire. Opening or saving a webhook never changes its existing subscriptions.

function urlError(url) {
  const value = url.trim();
  if (!value) return "";
  try {
    const parsed = new URL(value);
    if (parsed.protocol === "https:" || parsed.protocol === "http:") return "";
  } catch {
    // fall through
  }
  return "Enter a full URL, like https://example.com/webhook.";
}

function fieldHelp(message, refusal, currentRejection) {
  if (!refusal?.staleAtReply || currentRejection) return message;
  return (
    <>
      {message}
      <Box
        component="span"
        role="status"
        sx={{
          display: "block",
          color: "text.secondary",
          overflowWrap: "anywhere",
        }}
      >
        The server refused “{refusal.submittedValue}”: {refusal.message}
      </Box>
    </>
  );
}

const CreateEditWebhookDialog = ({
  open,
  onClose,
  onSubmit,
  onDraftChange,
  webhook,
  currentName,
  createdId,
  isPending,
  timedOut,
  createCheck,
  saveMessage,
  saveUnavailable,
  fieldRefusals,
}) => {
  const offered = offeredWebhookEvents();
  const [form, setForm] = useState(EMPTY_FORM);
  const [headerEntries, setHeaderEntries] = useState([{ key: "", value: "" }]);
  const nameInput = useRef(null);
  const nameEdited = useRef(false);
  const urlInput = useRef(null);
  const announcedRefusals = useRef(null);
  const editId = webhook?.id ?? createdId;
  const isEdit = webhook != null || createdId != null;

  useEffect(() => {
    nameEdited.current = false;
    if (webhook) {
      setForm({
        name: webhook.name || "",
        url: webhook.url || "",
        secret: "",
        events: webhook.events || [],
        description: webhook.description || "",
        is_active: webhook.is_active !== false,
        filters: webhook.filters || {},
      });
      const entries = Object.entries(webhook.headers || {});
      setHeaderEntries(
        entries.length
          ? entries.map(([key, value]) => ({ key, value }))
          : [{ key: "", value: "" }],
      );
    } else {
      setForm(EMPTY_FORM);
      setHeaderEntries([{ key: "", value: "" }]);
    }
  }, [webhook, open]);

  useEffect(() => {
    // A deliberate edit can return the field to its original value. Only
    // follow the list if the person hasn't edited Name in this draft.
    if (currentName == null || nameEdited.current) return;
    setForm((draft) =>
      draft.name === currentName ? draft : { ...draft, name: currentName },
    );
  }, [currentName, webhook, open]);

  useLayoutEffect(() => {
    onDraftChange?.({ form, headerEntries });
  }, [form, headerEntries, onDraftChange]);

  const trimmedName = form.name.trim();
  const trimmedUrl = form.url.trim();
  const nameRefusal = fieldRefusals?.name;
  const urlRefusal = fieldRefusals?.url;
  const nameRejection =
    nameRefusal?.submittedValue === trimmedName ? nameRefusal.message : "";
  const urlRejection =
    urlRefusal?.submittedValue === trimmedUrl ? urlRefusal.message : "";

  // Only an active error moves focus, and only when its reply first arrives.
  // Correcting one field must not move focus to the other one mid-typing.
  useEffect(() => {
    if (!fieldRefusals || announcedRefusals.current === fieldRefusals) return;
    announcedRefusals.current = fieldRefusals;
    if (nameRejection) nameInput.current?.focus();
    else if (urlRejection) urlInput.current?.focus();
  }, [fieldRefusals, nameRejection, urlRejection]);

  const field = (name) => (event) => {
    if (name === "name") nameEdited.current = true;
    setForm((f) => ({ ...f, [name]: event.target.value }));
  };

  const toggleEvent = (value) =>
    setForm((f) => ({
      ...f,
      events: f.events.includes(value)
        ? f.events.filter((e) => e !== value)
        : [...f.events, value],
    }));

  const setHeader = (idx, key, value) =>
    setHeaderEntries((entries) =>
      entries.map((e, i) => (i === idx ? { ...e, [key]: value } : e)),
    );

  const submit = () => {
    const headers = {};
    headerEntries.forEach(({ key, value }) => {
      if (key.trim()) headers[key.trim()] = value;
    });
    const payload = {
      ...form,
      name: trimmedName,
      url: trimmedUrl,
      headers,
      filters: cleanFilters(form.filters),
    };
    if (isEdit) payload.id = editId;
    if (!payload.secret) delete payload.secret;
    onSubmit(payload);
  };

  const storedUnsent = WEBHOOK_EVENTS.filter(
    (e) => !e.produced && form.events.includes(e.value),
  );
  const badUrl = urlRejection || urlError(trimmedUrl);
  const httpWarning = !badUrl && /^http:/i.test(trimmedUrl);
  const neverCalled = onlyUnproduced(form.events);
  const nameOk = NAME_PATTERN.test(trimmedName);
  // A name that breaks the rule is in error before submit; an empty name is
  // only missing.
  const nameError = nameRejection || (trimmedName && !nameOk ? NAME_RULE : "");
  const isValid =
    nameOk && !nameRejection && trimmedUrl && !badUrl && form.events.length > 0;
  // A Create with no reply may still land. Until its outcome is known the
  // button only checks the list again: it never sends the webhook twice.
  const checking = createCheck === "checking";
  const checkOnly = createCheck === "waiting" || createCheck === "unread";
  const saveAlert = createCheck
    ? createCheck === "unread" || createCheck === "failed"
    : timedOut;
  // Why Create is blocked, in the order the form reads.
  let blockedReason = "";
  if (!trimmedName) blockedReason = "Enter a name to continue";
  else if (nameRejection) blockedReason = "Change the name to continue";
  else if (!nameOk) blockedReason = "Fix the name to continue";
  else if (!trimmedUrl) blockedReason = "Enter a URL to continue";
  else if (urlRejection) blockedReason = "Change the URL to continue";
  else if (badUrl) blockedReason = "Fix the URL to continue";
  else if (form.events.length === 0)
    blockedReason = "Pick at least one event to continue";

  return (
    <ClosableDialog
      open={open}
      onClose={onClose}
      maxWidth={false}
      PaperProps={{ sx: { maxWidth: 720, ...smallFieldSx } }}
      fullWidth
    >
      <DialogTitle>{isEdit ? "Edit webhook" : "Create webhook"}</DialogTitle>
      <DialogContent
        dividers
        sx={{
          "& .MuiOutlinedInput-root.Mui-error:hover:not(.Mui-focused) .MuiOutlinedInput-notchedOutline":
            { borderColor: "error.main" },
        }}
      >
        <Stack spacing={2.5} sx={{ mt: 1 }}>
          <TextField
            label="Name"
            value={form.name}
            onChange={field("name")}
            inputRef={nameInput}
            fullWidth
            required
            size="small"
            error={Boolean(nameError)}
            helperText={fieldHelp(
              nameError || NAME_RULE,
              nameRefusal,
              nameRejection,
            )}
          />
          <TextField
            {...replayBlockProps()}
            label="URL"
            value={form.url}
            onChange={field("url")}
            inputRef={urlInput}
            fullWidth
            required
            size="small"
            placeholder="https://example.com/webhooks/gateway"
            error={Boolean(badUrl)}
            helperText={fieldHelp(
              badUrl ||
                (httpWarning
                  ? HTTP_WARNING
                  : "The gateway POSTs each event here as JSON."),
              urlRefusal,
              urlRejection,
            )}
            FormHelperTextProps={
              httpWarning ? { sx: { color: "warning.main" } } : undefined
            }
          />
          <TextField
            label="Secret"
            value={form.secret}
            onChange={field("secret")}
            fullWidth
            size="small"
            type="password"
            autoComplete="new-password"
            placeholder={isEdit ? "Leave blank to keep the current secret" : ""}
            helperText="With a secret, every delivery carries X-Agentcc-Signature: sha256=<HMAC-SHA256 of the body>, so your endpoint can check it came from this gateway."
          />
          <TextField
            label="Description"
            value={form.description}
            onChange={field("description")}
            fullWidth
            size="small"
            multiline
            rows={2}
          />

          <Box>
            <Typography typography="s1" fontWeight={500} sx={{ mb: 0.5 }}>
              Events
              <Box component="span" aria-hidden color="error.main">
                {"\u2009*"}
              </Box>
            </Typography>
            <Stack>
              {offered.map((event) => (
                <FormControlLabel
                  key={event.value}
                  control={
                    <Checkbox
                      size="small"
                      checked={form.events.includes(event.value)}
                      onChange={() => toggleEvent(event.value)}
                    />
                  }
                  label={
                    <Typography typography="s1" component="span">
                      {event.label}{" "}
                      <Typography
                        component="span"
                        typography="s2"
                        color="text.secondary"
                      >
                        {event.description}
                      </Typography>
                    </Typography>
                  }
                />
              ))}
            </Stack>
            <RecordedOnly
              ids={storedUnsent.map((e) => e.note)}
              rows={storedUnsent.map((e) => ({
                key: e.value,
                label: e.label,
                value: e.value,
                mono: true,
              }))}
              title="Also subscribed"
              description="Stored on this webhook. The gateway never sends these events."
              testId="webhook-unsent-events"
              sx={{ mt: 1 }}
            />
            {neverCalled && (
              <Typography
                typography="s2"
                color="warning.main"
                sx={{ mt: 1 }}
                role="status"
              >
                With only these events this webhook is never called: add an
                event the gateway sends.
              </Typography>
            )}
          </Box>

          <NotificationFilters
            key={`${editId ?? "new"}-${open}`}
            value={form.filters}
            onChange={(filters) => setForm((f) => ({ ...f, filters }))}
            subject="this webhook's events"
            statusNote="Narrows Error occurred only. Each delivery names the request's API key, application, service and status class."
          />

          <Box>
            <Stack
              direction="row"
              justifyContent="space-between"
              alignItems="center"
              sx={{ mb: 1 }}
            >
              <Box>
                <Typography typography="s1" fontWeight={500}>
                  Headers
                </Typography>
                <Typography typography="s2" color="text.secondary">
                  Sent with every delivery, for example an authorization header
                  your endpoint expects.
                </Typography>
              </Box>
              <Button
                variant="outlined"
                startIcon={<Glyph name="add" />}
                sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
                onClick={() =>
                  setHeaderEntries((entries) => [
                    ...entries,
                    { key: "", value: "" },
                  ])
                }
              >
                Add header
              </Button>
            </Stack>
            {headerEntries.map((entry, idx) => (
              <Stack key={idx} direction="row" spacing={1} sx={{ mb: 1 }}>
                <TextField
                  size="small"
                  placeholder="Header name"
                  value={entry.key}
                  onChange={(e) => setHeader(idx, "key", e.target.value)}
                  inputProps={{ "aria-label": `Header ${idx + 1} name` }}
                  sx={{ flex: 1 }}
                />
                <TextField
                  {...replayBlockProps()}
                  size="small"
                  placeholder="Value"
                  value={entry.value}
                  onChange={(e) => setHeader(idx, "value", e.target.value)}
                  inputProps={{ "aria-label": `Header ${idx + 1} value` }}
                  sx={{ flex: 1 }}
                />
                <IconButton
                  size="small"
                  aria-label={`Remove header ${idx + 1}`}
                  onClick={() =>
                    setHeaderEntries((entries) =>
                      entries.filter((_, i) => i !== idx),
                    )
                  }
                  disabled={headerEntries.length === 1}
                >
                  <SvgColor
                    src="/assets/icons/ic_delete.svg"
                    aria-hidden
                    sx={{ width: 14, height: 14 }}
                  />
                </IconButton>
              </Stack>
            ))}
          </Box>

          {isEdit && (
            <FormControlLabel
              control={
                <Switch
                  checked={form.is_active}
                  onChange={(e) =>
                    setForm((f) => ({ ...f, is_active: e.target.checked }))
                  }
                />
              }
              label={
                <Typography typography="s1" component="span">
                  Active
                </Typography>
              }
            />
          )}
        </Stack>
      </DialogContent>
      {saveMessage && (
        <Typography
          role="status"
          typography="s2"
          color={saveAlert ? "error.main" : "text.secondary"}
          sx={{ px: 2.5, pt: 1.5 }}
        >
          {saveMessage}
        </Typography>
      )}
      <DialogActions
        sx={{ "& > .MuiButton-root": { minHeight: { xs: 44, sm: 0 } } }}
      >
        {blockedReason && !isPending && !checking && !checkOnly && (
          <Typography
            typography="s2"
            color="text.secondary"
            role="status"
            sx={{ mr: "auto", pl: 1 }}
          >
            {blockedReason}
          </Typography>
        )}
        <Button onClick={onClose}>Cancel</Button>
        <Button
          variant="contained"
          color="primary"
          onClick={submit}
          disabled={
            (!checkOnly && !isValid) || isPending || checking || saveUnavailable
          }
        >
          {isPending
            ? "Saving…"
            : checking
              ? "Checking…"
              : checkOnly
                ? "Check again"
                : timedOut || createCheck === "failed"
                  ? "Try again"
                  : isEdit
                    ? "Save"
                    : "Create"}
        </Button>
      </DialogActions>
    </ClosableDialog>
  );
};

const refusalType = PropTypes.shape({
  message: PropTypes.string.isRequired,
  submittedValue: PropTypes.string.isRequired,
  staleAtReply: PropTypes.bool.isRequired,
});

CreateEditWebhookDialog.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  onSubmit: PropTypes.func.isRequired,
  onDraftChange: PropTypes.func,
  webhook: PropTypes.object,
  currentName: PropTypes.string,
  createdId: PropTypes.oneOfType([PropTypes.string, PropTypes.number]),
  isPending: PropTypes.bool,
  timedOut: PropTypes.bool,
  createCheck: PropTypes.oneOf(["checking", "waiting", "unread", "failed"]),
  saveMessage: PropTypes.string,
  saveUnavailable: PropTypes.bool,
  fieldRefusals: PropTypes.shape({ name: refusalType, url: refusalType }),
};

export default CreateEditWebhookDialog;
