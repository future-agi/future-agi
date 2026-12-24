import React, { useContext, useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Autocomplete from "@mui/material/Autocomplete";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Checkbox from "@mui/material/Checkbox";
import Chip from "@mui/material/Chip";
import FormControlLabel from "@mui/material/FormControlLabel";
import IconButton from "@mui/material/IconButton";
import Stack from "@mui/material/Stack";
import TextField from "@mui/material/TextField";
import Typography from "@mui/material/Typography";
import { QueryClientContext } from "@tanstack/react-query";

import SvgColor from "src/components/svg-color";
import { addTypedOnBlur } from "../components/addTypedOnBlur";
import { useApiKeys } from "../keys/hooks/useApiKeys";
import useMetadataValues from "../logs/hooks/useMetadataValues";
import { Glyph } from "../settings/ui";
import {
  STATUS_CLASSES,
  cleanFilters,
  describeFilters,
  hasFilters,
  keyChoices,
  keyLabeler,
  keyValueFor,
  otherMetadataRows,
} from "./filterModel";

const KEY_CHOICE = PropTypes.shape({
  id: PropTypes.string.isRequired,
  name: PropTypes.string.isRequired,
});

// The API key part: offers the org's keys by name and stores each one's
// gateway key id, the id the gateway and the request logs match on. Two keys
// of one name are told apart by the id shown under the name. A value saved
// by name before shows as that name; typed text naming exactly one key is
// stored as its id.
function KeysField({ value, choices, onChange }) {
  const label = keyLabeler(choices);
  const byId = new Map(choices.map((c) => [c.id, c]));
  const picked = value.map((v) => byId.get(v) ?? v);
  const change = (next) =>
    onChange(
      next
        .map((item) =>
          typeof item === "string" ? keyValueFor(choices, item) : item.id,
        )
        .filter(Boolean),
    );
  return (
    <Autocomplete
      multiple
      freeSolo
      disableCloseOnSelect
      clearOnBlur
      filterSelectedOptions
      options={choices}
      value={picked}
      getOptionLabel={(option) =>
        typeof option === "string" ? label(option) : option.name
      }
      isOptionEqualToValue={(option, selected) =>
        option.id === (typeof selected === "string" ? selected : selected.id)
      }
      onChange={(_, next) => change(next)}
      onBlur={addTypedOnBlur((typed) => change([...picked, typed]))}
      renderOption={({ key, ...optionProps }, option) => (
        <li key={key ?? option.id} {...optionProps}>
          <Box sx={{ minWidth: 0 }}>
            <Typography typography="s1" component="div">
              {option.name}
            </Typography>
            <Typography
              typography="s3"
              color="text.secondary"
              component="div"
              sx={{ overflowWrap: "anywhere" }}
            >
              {option.id}
            </Typography>
          </Box>
        </li>
      )}
      renderTags={(tags, getTagProps) =>
        tags.map((tag, index) => {
          const { key, ...tagProps } = getTagProps({ index });
          const id = typeof tag === "string" ? tag : tag.id;
          return (
            <Chip
              key={key}
              size="small"
              variant="outlined"
              label={typeof tag === "string" ? label(tag) : tag.name}
              title={id}
              {...tagProps}
            />
          );
        })
      }
      renderInput={(params) => (
        <TextField
          {...params}
          size="small"
          label="API keys"
          helperText="Pick keys by name; each is matched by its gateway key id, so renaming a key keeps its filter. A request of any one of them matches."
          inputProps={{
            ...params.inputProps,
            "data-testid": "filter-api-keys",
          }}
        />
      )}
    />
  );
}

KeysField.propTypes = {
  value: PropTypes.arrayOf(PropTypes.string).isRequired,
  choices: PropTypes.arrayOf(KEY_CHOICE).isRequired,
  onChange: PropTypes.func.isRequired,
};

function ValuesField({ label, value, options, onChange, helperText, testId }) {
  return (
    <Autocomplete
      multiple
      freeSolo
      disableCloseOnSelect
      clearOnBlur
      options={options}
      value={value}
      onChange={(_, next) => onChange(next)}
      onBlur={addTypedOnBlur((typed) => onChange([...value, typed]))}
      renderTags={(tags, getTagProps) =>
        tags.map((tag, index) => {
          const { key, ...tagProps } = getTagProps({ index });
          return (
            <Chip
              key={key}
              size="small"
              variant="outlined"
              label={tag}
              {...tagProps}
            />
          );
        })
      }
      renderInput={(params) => (
        <TextField
          {...params}
          size="small"
          label={label}
          helperText={helperText}
          inputProps={{ ...params.inputProps, "data-testid": testId }}
        />
      )}
    />
  );
}

ValuesField.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.arrayOf(PropTypes.string).isRequired,
  options: PropTypes.arrayOf(PropTypes.string).isRequired,
  onChange: PropTypes.func.isRequired,
  helperText: PropTypes.node,
  testId: PropTypes.string,
};

function splitValues(text) {
  return String(text || "")
    .split(",")
    .map((value) => value.trim())
    .filter(Boolean);
}

function incompleteRowError(row) {
  const hasKey = Boolean(row.key.trim());
  const hasValues = splitValues(row.text).length > 0;
  if (hasKey && !hasValues)
    return "Add at least one value or remove this filter";
  if (!hasKey && hasValues) return "Add a key or remove this filter";
  return null;
}

function FilterFields({
  value,
  onChange,
  onIncompleteChange,
  keyOptions,
  applicationOptions,
  serviceOptions,
  statusNote,
}) {
  // Free-form metadata rows keep a key being typed (or one with no values
  // yet) until it is complete; only complete rows reach the filter.
  const [rows, setRows] = useState(() =>
    otherMetadataRows(value).map((row) => ({
      key: row.key,
      text: row.values.join(", "),
    })),
  );
  const metadata = value.metadata || {};

  // A filter set from outside (the saved one, read after the form opened)
  // replaces the rows; the rows' own edits always agree with the filter.
  const savedRows = JSON.stringify(otherMetadataRows(value));
  useEffect(() => {
    setRows((current) => {
      const complete = current
        .map((row) => ({ key: row.key.trim(), values: splitValues(row.text) }))
        .filter((row) => row.key && row.values.length);
      if (JSON.stringify(complete) === savedRows) return current;
      return JSON.parse(savedRows).map((row) => ({
        key: row.key,
        text: row.values.join(", "),
      }));
    });
  }, [savedRows]);

  const incomplete = rows.some((row) => incompleteRowError(row));
  useEffect(() => {
    onIncompleteChange?.(incomplete);
  }, [incomplete, onIncompleteChange]);
  useEffect(() => () => onIncompleteChange?.(false), [onIncompleteChange]);

  const emit = (next, nextRows = rows) => {
    const merged = { ...next, metadata: {} };
    ["application", "service"].forEach((name) => {
      const list = (next.metadata || {})[name];
      if (list?.length) merged.metadata[name] = list;
    });
    nextRows.forEach((row) => {
      const key = row.key.trim();
      const values = splitValues(row.text);
      if (key && values.length) merged.metadata[key] = values;
    });
    onChange(cleanFilters(merged));
  };

  const setNamed = (name) => (list) =>
    emit({ ...value, metadata: { ...metadata, [name]: list } });

  const setRow = (index, field, text) => {
    const nextRows = rows.map((row, i) =>
      i === index ? { ...row, [field]: text } : row,
    );
    setRows(nextRows);
    emit(value, nextRows);
  };

  const touchRow = (index) =>
    setRows((current) =>
      current.map((row, i) => (i === index ? { ...row, touched: true } : row)),
    );

  const removeRow = (index) => {
    const nextRows = rows.filter((_, i) => i !== index);
    setRows(nextRows);
    emit(value, nextRows);
  };

  const classes = value.status_classes || [];
  const toggleClass = (cls) =>
    emit({
      ...value,
      status_classes: classes.includes(cls)
        ? classes.filter((c) => c !== cls)
        : [...classes, cls],
    });

  return (
    <Stack
      spacing={2}
      sx={{ mt: 1.5 }}
      data-testid="notification-filter-fields"
    >
      <KeysField
        value={value.api_keys || []}
        choices={keyOptions}
        onChange={(list) => emit({ ...value, api_keys: list })}
      />
      <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <ValuesField
            label="Application"
            value={metadata.application || []}
            options={applicationOptions}
            onChange={setNamed("application")}
            helperText="x-agentcc-metadata application"
            testId="filter-application"
          />
        </Box>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <ValuesField
            label="Service"
            value={metadata.service || []}
            options={serviceOptions}
            onChange={setNamed("service")}
            helperText="x-agentcc-metadata service"
            testId="filter-service"
          />
        </Box>
      </Stack>

      <Box>
        <Stack
          direction="row"
          justifyContent="space-between"
          alignItems="center"
        >
          <Typography typography="s2" color="text.secondary">
            Other metadata, like featureId. Separate values with commas.
          </Typography>
          <Button
            size="small"
            startIcon={<Glyph name="add" />}
            sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
            onClick={() => setRows((r) => [...r, { key: "", text: "" }])}
          >
            Add metadata filter
          </Button>
        </Stack>
        {rows.map((row, index) => {
          const rowError =
            onIncompleteChange && row.touched ? incompleteRowError(row) : null;
          const keyMissing = rowError && !row.key.trim();
          return (
            <Stack
              key={index}
              direction="row"
              spacing={1}
              alignItems="flex-start"
              sx={{ mt: 1 }}
            >
              <TextField
                size="small"
                placeholder="Metadata key"
                value={row.key}
                onChange={(e) => setRow(index, "key", e.target.value)}
                onBlur={() => touchRow(index)}
                error={Boolean(keyMissing)}
                helperText={keyMissing ? rowError : undefined}
                inputProps={{
                  "aria-label": `Metadata filter ${index + 1} key`,
                }}
                sx={{ flex: 1 }}
              />
              <TextField
                size="small"
                placeholder="Values"
                value={row.text}
                onChange={(e) => setRow(index, "text", e.target.value)}
                onBlur={() => touchRow(index)}
                error={Boolean(rowError && !keyMissing)}
                helperText={rowError && !keyMissing ? rowError : undefined}
                inputProps={{
                  "aria-label": `Metadata filter ${index + 1} values`,
                }}
                sx={{ flex: 2 }}
              />
              <IconButton
                size="small"
                aria-label={`Remove metadata filter ${index + 1}`}
                onClick={() => removeRow(index)}
                sx={{ mt: 0.5 }}
              >
                <SvgColor
                  src="/assets/icons/ic_delete.svg"
                  aria-hidden
                  sx={{ width: 16, height: 16 }}
                />
              </IconButton>
            </Stack>
          );
        })}
      </Box>

      <Box>
        <Typography typography="s2" fontWeight={500}>
          Status class
        </Typography>
        {statusNote && (
          <Typography typography="s2" color="text.secondary">
            {statusNote}
          </Typography>
        )}
        <Stack>
          {STATUS_CLASSES.map((cls) => (
            <FormControlLabel
              key={cls.value}
              control={
                <Checkbox
                  size="small"
                  checked={classes.includes(cls.value)}
                  onChange={() => toggleClass(cls.value)}
                  inputProps={{ "aria-label": `Status class ${cls.label}` }}
                />
              }
              label={
                <Typography typography="s1" component="span">
                  {cls.label}{" "}
                  <Typography
                    component="span"
                    typography="s2"
                    color="text.secondary"
                  >
                    {cls.description}
                  </Typography>
                </Typography>
              }
            />
          ))}
        </Stack>
      </Box>
    </Stack>
  );
}

FilterFields.propTypes = {
  value: PropTypes.object.isRequired,
  onChange: PropTypes.func.isRequired,
  onIncompleteChange: PropTypes.func,
  keyOptions: PropTypes.arrayOf(KEY_CHOICE).isRequired,
  applicationOptions: PropTypes.arrayOf(PropTypes.string).isRequired,
  serviceOptions: PropTypes.arrayOf(PropTypes.string).isRequired,
  statusNote: PropTypes.node,
};

// Suggests the application and service values seen in recent request logs.
// Mounted only when a query client is there, so a form rendered on its own
// still works (it just offers no suggestions).
function SuggestedFilterFields(props) {
  const { data: seen } = useMetadataValues();
  return (
    <FilterFields
      {...props}
      applicationOptions={seen?.application ?? []}
      serviceOptions={seen?.service ?? []}
    />
  );
}

function FiltersPanel({
  value,
  onChange,
  onIncompleteChange,
  subject,
  statusNote,
  keys,
  suggest,
}) {
  const filters = value || {};
  const [open, setOpen] = useState(() => hasFilters(filters));
  const toggled = useRef(false);
  const filtered = hasFilters(filters);
  // Saved filters read after the form opened show their fields too.
  useEffect(() => {
    if (filtered && !toggled.current) setOpen(true);
  }, [filtered]);
  const summary = describeFilters(filters, keyLabeler(keys));
  const fieldProps = {
    value: filters,
    onChange,
    onIncompleteChange,
    statusNote,
    keyOptions: keys,
  };

  return (
    <Box data-testid="notification-filters">
      <Stack
        direction="row"
        justifyContent="space-between"
        alignItems="flex-start"
        spacing={1}
      >
        <Box sx={{ minWidth: 0 }}>
          <Typography typography="s1" fontWeight={500}>
            Filters
          </Typography>
          <Typography
            typography="s2"
            color="text.secondary"
            data-testid="notification-filters-summary"
            sx={{ overflowWrap: "anywhere" }}
          >
            {summary
              ? `Only requests matching: ${summary}`
              : `Every request of the organization. Add filters to send ${subject} only for some keys, applications, services or status classes.`}
          </Typography>
        </Box>
        <Button
          size="small"
          sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
          onClick={() => {
            toggled.current = true;
            setOpen((o) => !o);
          }}
          aria-expanded={open}
        >
          {open ? "Hide filters" : summary ? "Edit filters" : "Add filters"}
        </Button>
      </Stack>
      {open &&
        (suggest ? (
          <SuggestedFilterFields {...fieldProps} />
        ) : (
          <FilterFields
            {...fieldProps}
            applicationOptions={[]}
            serviceOptions={[]}
          />
        ))}
    </Box>
  );
}

FiltersPanel.propTypes = {
  value: PropTypes.object,
  onChange: PropTypes.func.isRequired,
  onIncompleteChange: PropTypes.func,
  subject: PropTypes.string.isRequired,
  statusNote: PropTypes.node,
  keys: PropTypes.arrayOf(KEY_CHOICE).isRequired,
  suggest: PropTypes.bool,
};

// Reads the org's keys, so the picker and the summary can show names for
// the gateway key ids a filter stores.
function FiltersPanelWithKeys(props) {
  const { data: keys = [] } = useApiKeys(undefined, {
    enabled: true,
    meta: { errorHandled: true },
  });
  return <FiltersPanel {...props} keys={keyChoices(keys)} suggest />;
}

/**
 * Filters a notification by API key, request metadata and status class.
 * Controlled: `value` is the filter object, `onChange` gets the cleaned one.
 */
export default function NotificationFilters(props) {
  const queryClient = useContext(QueryClientContext);
  return queryClient ? (
    <FiltersPanelWithKeys {...props} />
  ) : (
    <FiltersPanel {...props} keys={[]} />
  );
}

NotificationFilters.propTypes = {
  value: PropTypes.object,
  onChange: PropTypes.func.isRequired,
  onIncompleteChange: PropTypes.func,
  // What the filters narrow, in the summary: "this webhook's events".
  subject: PropTypes.string.isRequired,
  statusNote: PropTypes.node,
};
