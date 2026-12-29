import React, { useState, useEffect, useCallback, useId } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Drawer,
  Stack,
  Typography,
  TextField,
  Button,
  IconButton,
  MenuItem,
  InputAdornment,
  Autocomplete,
  Checkbox,
  Chip,
} from "@mui/material";
import { GatewayIcon } from "../shell/gateway-icons";
import GatewayDateTimeField from "../components/GatewayDateTimeField";
import { useAvailableModels } from "../hooks/useAvailableModels";
import { CUSTOM_TAG_SEPARATOR } from "../constants/requestTags";
import useMetadataValues from "./hooks/useMetadataValues";
import AgentBillingFilters from "./AgentBillingFilters";
import {
  EMPTY_AGENT_BILLING_FILTERS,
  dateFilterParam,
  isoToLocalInput,
  localInputToIso,
  readAgentBillingFilters,
  timeZoneLabel,
  writeAgentBillingFilters,
} from "./explorerFilters";
import { MANAGED_PROVIDER_LABEL } from "../utils/providerLabel";
import { ERROR_CATEGORIES, categoryLabel } from "./enforcement";
import { coveredDrawerSx, useDrawerCovered } from "src/hooks/use-drawer-stack";
import {
  smallFieldSx,
  transparentBackdropModalProps,
} from "../components/frame/fieldRow";

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

const PANEL_WIDTH = 480;
const INCOMPLETE_DATE_MESSAGE = "Enter a full date and time.";

const EMPTY_STATE = {
  startedAfter: "",
  startedBefore: "",
  model: [],
  provider: [],
  application: [],
  service: [],
  tags: [],
  errorCategory: [],
  statusCodeMin: "",
  statusCodeMax: "",
  minLatency: "",
  maxLatency: "",
  minCost: "",
  maxCost: "",
  userId: "",
  sessionId: "",
  isError: "",
  cacheHit: "",
  guardrailTriggered: "",
  ...EMPTY_AGENT_BILLING_FILTERS,
};

const splitList = (value) => (value ? value.split(",").filter(Boolean) : []);
const booleanValue = (value) =>
  ["true", "false"].includes(value) ? value : "";

// The label managed calls carry, offered beside the gateway's own providers.
const MANAGED_PROVIDER_OPTIONS = [MANAGED_PROVIDER_LABEL];
const NO_PROVIDER_OPTIONS = [];

// The text field this replaced took "openai, anthropic": a typed list still
// becomes one pick per name.
const providerPicks = (values) => [
  ...new Set(
    values
      .flatMap((value) => String(value).split(","))
      .map((value) => value.trim())
      .filter(Boolean),
  ),
];

const isCustomTag = (tag) => tag.indexOf(CUSTOM_TAG_SEPARATOR) > 0;

// ---------------------------------------------------------------------------
// Component
// ---------------------------------------------------------------------------

// Who stopped a failed request (the API's error_category): any of Denied,
// Budget limit, Rate limited by your gateway or Provider error. A
// value from a shared URL that is not one of the four is still listed as
// written, so the field shows what is applied and Apply keeps it. The menu
// closes on each pick so Apply stays in reach; reopen it to pick another.
const CategoryField = ({ value, onChange }) => {
  const headingId = useId();
  const [open, setOpen] = useState(false);
  const listed = [
    ...ERROR_CATEGORIES,
    ...value.filter((category) => !ERROR_CATEGORIES.includes(category)),
  ];
  const nameOf = (category) => categoryLabel(category) || category;
  return (
    <Box>
      <Typography
        component="h3"
        typography="s1"
        fontWeight="fontWeightMedium"
        gutterBottom
        id={headingId}
      >
        Category
      </Typography>
      <TextField
        select
        size="small"
        fullWidth
        value={value}
        onChange={(event) => {
          const picked = event.target.value;
          onChange(typeof picked === "string" ? splitList(picked) : picked);
          setOpen(false);
        }}
        SelectProps={{
          multiple: true,
          displayEmpty: true,
          labelId: headingId,
          open,
          onOpen: () => setOpen(true),
          onClose: () => setOpen(false),
          renderValue: (picked) =>
            picked.length ? picked.map(nameOf).join(", ") : "Any",
        }}
        helperText="Who stopped the request. Pick more than one to match any of them."
      >
        {listed.map((category) => (
          <MenuItem key={category} value={category}>
            <Checkbox
              size="small"
              checked={value.includes(category)}
              sx={{ mr: 1 }}
            />
            {nameOf(category)}
          </MenuItem>
        ))}
      </TextField>
    </Box>
  );
};

CategoryField.propTypes = {
  value: PropTypes.arrayOf(PropTypes.string).isRequired,
  onChange: PropTypes.func.isRequired,
};

const MultiValuePicker = ({
  label,
  options,
  value,
  onChange,
  placeholder,
  helperText,
}) => (
  <Box>
    <Autocomplete
      multiple
      freeSolo
      autoSelect
      disableCloseOnSelect
      size="small"
      options={options}
      value={value}
      onChange={(event, val, reason) => {
        // autoSelect re-picks the highlighted option on blur, which would untick it
        if (reason === "removeOption" && event?.type === "blur") return;
        onChange(val);
      }}
      renderOption={(props, option, { selected }) => (
        <li {...props} key={option}>
          <Checkbox size="small" checked={selected} sx={{ mr: 1 }} />
          {option}
        </li>
      )}
      renderTags={(tags, getTagProps) =>
        tags.map((option, index) => (
          <Chip
            variant="outlined"
            label={option}
            size="small"
            {...getTagProps({ index })}
            key={option}
          />
        ))
      }
      renderInput={(params) => (
        <TextField
          {...params}
          label={label}
          placeholder={value.length ? "" : placeholder}
          helperText={helperText}
        />
      )}
    />
  </Box>
);

MultiValuePicker.propTypes = {
  label: PropTypes.string.isRequired,
  options: PropTypes.arrayOf(PropTypes.string).isRequired,
  value: PropTypes.arrayOf(PropTypes.string).isRequired,
  onChange: PropTypes.func.isRequired,
  placeholder: PropTypes.string,
  helperText: PropTypes.string,
};

// `managedOffered` false: the deployment offers no managed models, so the
// Provider field's help names provider names only. Its Future AGI managed
// option is offered where managed models are offered, or where
// `managedLogged` says the loaded logs hold a managed call (one from before
// managed models were turned off); otherwise no request shown has that
// provider, and the field offers none.
const FilterPanel = ({
  open,
  onClose,
  filters,
  onApply,
  managedOffered = true,
  managedLogged = false,
  providerOptions = NO_PROVIDER_OPTIONS,
  hideCacheHits = false,
  hideGuardrails = false,
}) => {
  const availableModels = useAvailableModels();
  const { data: metadataValues } = useMetadataValues({ enabled: open });
  const covered = useDrawerCovered(open);
  const [local, setLocal] = useState({ ...EMPTY_STATE });
  // Date fields whose typed text is not a whole date and time yet.
  const [incompleteDates, setIncompleteDates] = useState({});
  // Bumped to drop half-typed date text on open and on Clear all.
  const [dateFieldsKey, setDateFieldsKey] = useState(0);

  // Sync props -> local state when the panel opens
  useEffect(() => {
    if (open) {
      setIncompleteDates({});
      setDateFieldsKey((n) => n + 1);
      setLocal({
        // The inputs hold local time; the applied filter holds ISO 8601 with
        // an offset.
        startedAfter: isoToLocalInput(filters.startedAfter),
        startedBefore: isoToLocalInput(filters.startedBefore),
        model: providerPicks(splitList(filters.model)),
        provider: providerPicks(splitList(filters.provider)),
        application: splitList(filters.application),
        service: splitList(filters.service),
        tags: splitList(filters.tags),
        errorCategory: splitList(filters.errorCategory),
        statusCodeMin: filters.statusCodeMin || "",
        statusCodeMax: filters.statusCodeMax || "",
        minLatency: filters.minLatency || "",
        maxLatency: filters.maxLatency || "",
        minCost: filters.minCost || "",
        maxCost: filters.maxCost || "",
        userId: filters.userId || "",
        sessionId: filters.sessionId || "",
        isError: booleanValue(filters.isError),
        cacheHit: booleanValue(filters.cacheHit),
        guardrailTriggered: booleanValue(filters.guardrailTriggered),
        ...readAgentBillingFilters(filters),
      });
    }
  }, [open, filters]);

  // --- Field updaters -------------------------------------------------------
  const handleText = useCallback(
    (key) => (event) => {
      setLocal((prev) => ({ ...prev, [key]: event.target.value }));
    },
    [],
  );

  const handleList = useCallback(
    (key) => (values) => {
      setLocal((prev) => ({ ...prev, [key]: values }));
    },
    [],
  );

  const handleDate = useCallback(
    (key) =>
      (value, { invalid } = {}) => {
        setLocal((prev) => ({ ...prev, [key]: value }));
        setIncompleteDates((prev) => ({ ...prev, [key]: Boolean(invalid) }));
      },
    [],
  );

  const handlePatch = useCallback((patch) => {
    setLocal((prev) => ({ ...prev, ...patch }));
  }, []);

  // Keep seconds and the original DST offset when the minute-resolution input
  // is unchanged. An edited input still uses the existing local-zone converter.
  const dateValue = (key) =>
    local[key] && local[key] === isoToLocalInput(filters[key])
      ? dateFilterParam(filters[key]) || ""
      : localInputToIso(local[key]);
  const startedAfter = dateValue("startedAfter");
  const startedBefore = dateValue("startedBefore");
  const reversedRange = Boolean(
    startedAfter &&
      startedBefore &&
      new Date(startedBefore).getTime() < new Date(startedAfter).getTime(),
  );
  const incompleteDate = Boolean(
    incompleteDates.startedAfter || incompleteDates.startedBefore,
  );
  const latencyError = (raw) => {
    const trimmed = String(raw ?? "").trim();
    if (!trimmed) return "";
    return /^\d+$/.test(trimmed)
      ? ""
      : "Enter a whole number of milliseconds (0 or more)";
  };
  const minLatencyError = latencyError(local.minLatency);
  const maxLatencyError = latencyError(local.maxLatency);
  const invalidLatency = Boolean(minLatencyError || maxLatencyError);
  const cannotApply = reversedRange || incompleteDate || invalidLatency;

  // --- Apply ----------------------------------------------------------------
  const handleApply = useCallback(() => {
    if (cannotApply) return;
    // Keep what this panel does not edit (search, sort, quick filters such as
    // fallbacks or streaming); a page number no longer applies.
    const out = {};
    Object.entries(filters).forEach(([key, value]) => {
      if (key in EMPTY_STATE || key === "page") return;
      out[key] = value;
    });

    // An instant with its zone, so the range is the one the viewer picked.
    if (startedAfter) out.startedAfter = startedAfter;
    if (startedBefore) out.startedBefore = startedBefore;
    if (local.model.length) out.model = local.model.join(",");
    if (local.provider.length) out.provider = local.provider.join(",");
    if (local.application.length) out.application = local.application.join(",");
    if (local.service.length) out.service = local.service.join(",");
    if (local.tags.length) out.tags = local.tags.join(",");
    if (local.errorCategory.length)
      out.errorCategory = local.errorCategory.join(",");
    if (local.statusCodeMin) out.statusCodeMin = local.statusCodeMin;
    if (local.statusCodeMax) out.statusCodeMax = local.statusCodeMax;
    const minLatency = String(local.minLatency ?? "").trim();
    const maxLatency = String(local.maxLatency ?? "").trim();
    if (minLatency) out.minLatency = minLatency;
    if (maxLatency) out.maxLatency = maxLatency;
    if (local.minCost) out.minCost = local.minCost;
    if (local.maxCost) out.maxCost = local.maxCost;
    if (local.userId) out.userId = local.userId;
    if (local.sessionId) out.sessionId = local.sessionId;
    if (local.isError) out.isError = local.isError;
    if (local.cacheHit) out.cacheHit = local.cacheHit;
    if (local.guardrailTriggered)
      out.guardrailTriggered = local.guardrailTriggered;
    Object.assign(out, writeAgentBillingFilters(local));

    onApply(out);
  }, [local, filters, onApply, cannotApply, startedAfter, startedBefore]);

  // --- Clear ----------------------------------------------------------------
  const handleClear = useCallback(() => {
    setLocal({ ...EMPTY_STATE });
    setIncompleteDates({});
    setDateFieldsKey((n) => n + 1);
  }, []);

  // =========================================================================
  // Render
  // =========================================================================

  return (
    <Drawer
      anchor="right"
      open={open}
      onClose={onClose}
      ModalProps={transparentBackdropModalProps}
      sx={{
        ...coveredDrawerSx(covered),
        "& .MuiDrawer-paper": {
          width: { xs: "100%", sm: PANEL_WIDTH },
          ...smallFieldSx,
        },
      }}
    >
      {/* ---- Header ---- */}
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="center"
        p={2}
        borderBottom={1}
        borderColor="divider"
      >
        <Typography component="h2" typography="m1">
          Filters
        </Typography>
        <IconButton onClick={onClose} edge="end" aria-label="Close filters">
          <GatewayIcon name="close" size={16} />
        </IconButton>
      </Stack>

      {/* ---- Body ---- */}
      <Box p={2} sx={{ overflowY: "auto", flex: 1 }}>
        <Stack spacing={3}>
          {/* Date range */}
          <Box>
            <Typography
              component="h3"
              typography="s1"
              fontWeight="fontWeightMedium"
              gutterBottom
            >
              Date range
            </Typography>
            <Stack spacing={1.5}>
              <GatewayDateTimeField
                key={`start-${dateFieldsKey}`}
                label="Start date"
                value={local.startedAfter}
                onChange={handleDate("startedAfter")}
                error={Boolean(incompleteDates.startedAfter)}
                helperText={
                  incompleteDates.startedAfter
                    ? INCOMPLETE_DATE_MESSAGE
                    : undefined
                }
              />
              <GatewayDateTimeField
                key={`end-${dateFieldsKey}`}
                label="End date"
                value={local.startedBefore}
                onChange={handleDate("startedBefore")}
                error={Boolean(incompleteDates.startedBefore) || reversedRange}
                helperText={
                  incompleteDates.startedBefore
                    ? INCOMPLETE_DATE_MESSAGE
                    : reversedRange
                      ? "End time must be on or after start time."
                      : undefined
                }
              />
              <Typography variant="caption" color="text.secondary">
                Times are in {timeZoneLabel()}, as the table shows them.
              </Typography>
            </Stack>
          </Box>

          {/* Model: the gateway's configured models, or a typed name. */}
          <MultiValuePicker
            label="Model"
            options={availableModels}
            value={local.model}
            onChange={(values) => handleList("model")(providerPicks(values))}
            placeholder="Select or type models..."
          />

          {/* Provider: the gateway's configured providers, and, where managed
              calls can be logged, the label the Provider column names them
              with ("Future AGI managed"), which the API's provider filter
              takes for the managed rows. A provider name can be typed. */}
          <MultiValuePicker
            label="Provider"
            options={
              managedOffered || managedLogged
                ? [
                    ...MANAGED_PROVIDER_OPTIONS,
                    ...providerOptions.filter(
                      (name) => name !== MANAGED_PROVIDER_LABEL,
                    ),
                  ]
                : providerOptions
            }
            value={local.provider}
            onChange={(values) => handleList("provider")(providerPicks(values))}
            placeholder="Select or type providers..."
            helperText={
              managedOffered
                ? `${MANAGED_PROVIDER_LABEL} for managed calls, or type provider names`
                : undefined
            }
          />

          <MultiValuePicker
            label="Application"
            options={metadataValues?.application ?? []}
            value={local.application}
            onChange={handleList("application")}
            placeholder="Select applications..."
          />

          <MultiValuePicker
            label="Service"
            options={metadataValues?.service ?? []}
            value={local.service}
            onChange={handleList("service")}
            placeholder="Select services..."
          />

          <MultiValuePicker
            label="Custom tags"
            options={metadataValues?.tags ?? []}
            value={local.tags}
            onChange={(values) =>
              handleList("tags")(values.filter(isCustomTag))
            }
            placeholder="Select or type key:value..."
            helperText="Any value of a key matches; every key must match"
          />

          {/* Status code range */}
          <Box>
            <Typography
              component="h3"
              typography="s1"
              fontWeight="fontWeightMedium"
              gutterBottom
            >
              Status code
            </Typography>
            <Stack direction="row" spacing={1}>
              <TextField
                label="Min"
                type="number"
                size="small"
                fullWidth
                value={local.statusCodeMin}
                onChange={handleText("statusCodeMin")}
                inputProps={{ min: 100, max: 599 }}
              />
              <TextField
                label="Max"
                type="number"
                size="small"
                fullWidth
                value={local.statusCodeMax}
                onChange={handleText("statusCodeMax")}
                inputProps={{ min: 100, max: 599 }}
              />
            </Stack>
          </Box>

          <CategoryField
            value={local.errorCategory}
            onChange={handleList("errorCategory")}
          />

          {/* Latency range */}
          <Box>
            <Typography
              component="h3"
              typography="s1"
              fontWeight="fontWeightMedium"
              gutterBottom
            >
              Latency
            </Typography>
            <Stack direction="row" spacing={1}>
              <TextField
                label="Min (ms)"
                type="number"
                size="small"
                fullWidth
                value={local.minLatency}
                onChange={handleText("minLatency")}
                error={Boolean(minLatencyError)}
                helperText={minLatencyError || undefined}
                inputProps={{ min: 0, step: 1 }}
                InputProps={{
                  endAdornment: (
                    <InputAdornment position="end">ms</InputAdornment>
                  ),
                }}
              />
              <TextField
                label="Max (ms)"
                type="number"
                size="small"
                fullWidth
                value={local.maxLatency}
                onChange={handleText("maxLatency")}
                error={Boolean(maxLatencyError)}
                helperText={maxLatencyError || undefined}
                inputProps={{ min: 0, step: 1 }}
                InputProps={{
                  endAdornment: (
                    <InputAdornment position="end">ms</InputAdornment>
                  ),
                }}
              />
            </Stack>
          </Box>

          {/* Cost range */}
          <Box>
            <Typography
              component="h3"
              typography="s1"
              fontWeight="fontWeightMedium"
              gutterBottom
            >
              Cost
            </Typography>
            <Stack direction="row" spacing={1}>
              <TextField
                label="Min ($)"
                type="number"
                size="small"
                fullWidth
                value={local.minCost}
                onChange={handleText("minCost")}
                inputProps={{ step: "0.001" }}
                InputProps={{
                  startAdornment: (
                    <InputAdornment position="start">$</InputAdornment>
                  ),
                }}
              />
              <TextField
                label="Max ($)"
                type="number"
                size="small"
                fullWidth
                value={local.maxCost}
                onChange={handleText("maxCost")}
                inputProps={{ step: "0.001" }}
                InputProps={{
                  startAdornment: (
                    <InputAdornment position="start">$</InputAdornment>
                  ),
                }}
              />
            </Stack>
          </Box>

          {/* User ID */}
          <Box>
            <TextField
              label="User ID"
              size="small"
              fullWidth
              placeholder="e.g., user_123"
              value={local.userId}
              onChange={handleText("userId")}
            />
          </Box>

          {/* Session ID */}
          <Box>
            <TextField
              label="Session ID"
              size="small"
              fullWidth
              placeholder="e.g., sess_abc"
              value={local.sessionId}
              onChange={handleText("sessionId")}
            />
          </Box>

          <AgentBillingFilters
            value={local}
            onChange={handlePatch}
            managedBilling={managedOffered}
          />

          {/* Any, Yes and No are distinct API conditions. */}
          <Box>
            <Typography
              component="h3"
              typography="s1"
              fontWeight="fontWeightMedium"
              gutterBottom
            >
              Flags
            </Typography>
            <Stack spacing={1.5}>
              {[
                ["isError", "Error", false],
                ["cacheHit", "Cache hit", hideCacheHits, "cache off"],
                [
                  "guardrailTriggered",
                  "Guardrail triggered",
                  hideGuardrails,
                  "guardrails off",
                ],
              ].map(([key, label, off, offText]) => {
                // Off: shown disabled and says so; a value already applied
                // stays editable so it can be turned off.
                const disabled = off && !local[key];
                return (
                  <TextField
                    key={key}
                    select
                    size="small"
                    fullWidth
                    label={label}
                    value={local[key]}
                    onChange={handleText(key)}
                    SelectProps={{ displayEmpty: true }}
                    InputLabelProps={{ shrink: true }}
                    disabled={disabled}
                    helperText={disabled ? offText : undefined}
                  >
                    <MenuItem value="">Any</MenuItem>
                    <MenuItem value="true">Yes</MenuItem>
                    <MenuItem value="false">No</MenuItem>
                  </TextField>
                );
              })}
            </Stack>
          </Box>
        </Stack>
      </Box>

      {/* ---- Footer ---- */}
      <Stack
        direction="row"
        spacing={2}
        p={2}
        borderTop={1}
        borderColor="divider"
        sx={{ position: "sticky", bottom: 0, bgcolor: "background.paper" }}
      >
        <Button
          variant="outlined"
          color="inherit"
          onClick={handleClear}
          sx={{ flex: 1 }}
        >
          Clear all
        </Button>
        <Button
          variant="contained"
          color="primary"
          onClick={handleApply}
          disabled={cannotApply}
          sx={{ flex: 1 }}
        >
          Apply
        </Button>
      </Stack>
    </Drawer>
  );
};

FilterPanel.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  filters: PropTypes.object.isRequired,
  onApply: PropTypes.func.isRequired,
  managedOffered: PropTypes.bool,
  managedLogged: PropTypes.bool,
  // Provider names the gateway has configured, offered to pick.
  providerOptions: PropTypes.arrayOf(PropTypes.string),
  // The gateway runs no response cache / no guardrail check: the flag is not
  // offered as a filter: it shows disabled, as off (one already applied stays
  // editable, so it can be turned off).
  hideCacheHits: PropTypes.bool,
  hideGuardrails: PropTypes.bool,
};

export default FilterPanel;
