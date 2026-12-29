import PropTypes from "prop-types";
import { useState } from "react";
import {
  Alert,
  Autocomplete,
  Checkbox,
  FormControlLabel,
  MenuItem,
  Stack,
  TextField,
} from "@mui/material";
import {
  useDevelopDatasetList,
  useGetDatasetColumns,
} from "src/api/develop/develop-detail";
import { replayBlockProps } from "src/utils/replay-block";
import { isPairwiseQueue } from "../constants";
import { getDatasetOptionId } from "../utils/automation-rule-utils";

export const defaultDestination = {
  destination: "queue",
  sampling_rate: 100,
  dataset: null,
  column_span_mapping: [],
};

const SPAN_SOURCES = ["trace", "observation_span"];
const DEFAULT_WEBHOOK_CONFIG = { include_io: false, rate_limit_per_hour: 100 };
const MAX_RATE_LIMIT = 10000;

export function parseTags(text) {
  return [
    ...new Set(
      String(text || "")
        .split(",")
        .map((tag) => tag.trim())
        .filter(Boolean),
    ),
  ];
}

// Form state for a saved rule. The signing secret is write-only: the API
// returns only has_webhook_secret, and a blank field keeps the stored one.
export function destinationFromRule(rule) {
  return {
    destination: rule.destination || "queue",
    sampling_rate: rule.sampling_rate ?? 100,
    dataset: rule.dataset || null,
    column_span_mapping: rule.column_span_mapping || [],
    webhook_url: rule.webhook_url || "",
    webhook_secret: "",
    has_webhook_secret: Boolean(rule.has_webhook_secret),
    action_config: rule.action_config || {},
  };
}

// Only the selected action's fields, so stale values never reach the API.
export function destinationPayload(value) {
  const base = {
    destination: value.destination,
    sampling_rate: value.sampling_rate,
  };
  if (value.destination === "dataset")
    return {
      ...base,
      dataset: value.dataset,
      column_span_mapping: value.column_span_mapping || [],
    };
  if (value.destination === "webhook")
    return {
      ...base,
      webhook_url: value.webhook_url,
      ...(value.webhook_secret ? { webhook_secret: value.webhook_secret } : {}),
      action_config: { ...DEFAULT_WEBHOOK_CONFIG, ...value.action_config },
    };
  if (value.destination === "add_tags")
    return { ...base, action_config: { tags: value.action_config?.tags || [] } };
  return base;
}

export function destinationReady(value, sourceType) {
  if (
    !Number.isFinite(value.sampling_rate) ||
    value.sampling_rate < 0 ||
    value.sampling_rate > 100
  )
    return false;
  if (value.destination === "webhook") {
    const limit =
      value.action_config?.rate_limit_per_hour ??
      DEFAULT_WEBHOOK_CONFIG.rate_limit_per_hour;
    return (
      SPAN_SOURCES.includes(sourceType) &&
      /^https:\/\/[^\s]+$/i.test(value.webhook_url || "") &&
      (Boolean(value.webhook_secret) || Boolean(value.has_webhook_secret)) &&
      Number.isInteger(limit) &&
      limit >= 1 &&
      limit <= MAX_RATE_LIMIT
    );
  }
  if (value.destination === "add_tags")
    return sourceType === "trace" && value.action_config?.tags?.length > 0;
  return (
    value.destination !== "dataset" ||
    (SPAN_SOURCES.includes(sourceType) &&
      Boolean(value.dataset) &&
      value.column_span_mapping?.length > 0)
  );
}

function WebhookFields({ value, onChange }) {
  const config = { ...DEFAULT_WEBHOOK_CONFIG, ...value.action_config };
  const setConfig = (patch) =>
    onChange({ ...value, action_config: { ...config, ...patch } });
  return (
    <Stack spacing={1.5}>
      <TextField
        {...replayBlockProps()}
        size="small"
        label="Webhook URL"
        required
        value={value.webhook_url || ""}
        placeholder="https://example.com/hooks/futureagi"
        helperText="Public https endpoint. Each match is sent as a signed JSON POST."
        onChange={(event) =>
          onChange({ ...value, webhook_url: event.target.value })
        }
      />
      <TextField
        size="small"
        type="password"
        label="Signing secret"
        required={!value.has_webhook_secret}
        autoComplete="new-password"
        value={value.webhook_secret || ""}
        helperText={
          value.has_webhook_secret
            ? "Leave blank to keep the current secret."
            : "At least 16 characters. Used for the X-FutureAGI-Signature HMAC."
        }
        onChange={(event) =>
          onChange({ ...value, webhook_secret: event.target.value })
        }
      />
      <FormControlLabel
        control={
          <Checkbox
            checked={Boolean(config.include_io)}
            onChange={(event) => setConfig({ include_io: event.target.checked })}
          />
        }
        label="Include span input and output (omitted when the project redacts PII or hides I/O)"
      />
      <TextField
        size="small"
        type="number"
        label="Max deliveries per hour"
        value={config.rate_limit_per_hour}
        inputProps={{ min: 1, max: MAX_RATE_LIMIT, step: 1 }}
        helperText="Matches over this cap wait for the next run."
        onChange={(event) =>
          setConfig({
            rate_limit_per_hour:
              event.target.value === "" ? "" : Number(event.target.value),
          })
        }
      />
    </Stack>
  );
}
WebhookFields.propTypes = {
  value: PropTypes.object.isRequired,
  onChange: PropTypes.func.isRequired,
};

function TagFields({ value, onChange }) {
  const [text, setText] = useState((value.action_config?.tags || []).join(", "));
  return (
    <TextField
      size="small"
      label="Tags to add"
      required
      value={text}
      helperText="Comma separated. Existing trace tags are kept."
      onChange={(event) => {
        setText(event.target.value);
        onChange({
          ...value,
          action_config: { tags: parseTags(event.target.value) },
        });
      }}
    />
  );
}
TagFields.propTypes = {
  value: PropTypes.object.isRequired,
  onChange: PropTypes.func.isRequired,
};

function DatasetMapping({ value, onChange }) {
  const [search, setSearch] = useState("");
  const datasets = useDevelopDatasetList(search, [], { enabled: true });
  const columns = useGetDatasetColumns(value.dataset, {
    enabled: Boolean(value.dataset),
  });
  const options = datasets.data || [];
  const selected =
    options.find((dataset) => getDatasetOptionId(dataset) === value.dataset) ||
    null;
  return (
    <Stack spacing={1.5}>
      {(datasets.isError || columns.isError) && (
        <Alert severity="error">
          Could not load dataset columns. Reopen this form to retry.
        </Alert>
      )}
      <Autocomplete
        options={options}
        value={selected}
        loading={datasets.isLoading}
        getOptionLabel={(option) =>
          option.name || option.dataset_name || "Dataset"
        }
        isOptionEqualToValue={(a, b) =>
          getDatasetOptionId(a) === getDatasetOptionId(b)
        }
        onInputChange={(_, text, reason) => {
          if (reason === "input") setSearch(text);
        }}
        onChange={(_, dataset) =>
          onChange({
            ...value,
            dataset: dataset ? getDatasetOptionId(dataset) : null,
            column_span_mapping: [],
          })
        }
        renderInput={(params) => (
          <TextField
            {...params}
            size="small"
            label="Destination dataset"
            required
          />
        )}
      />
      {(columns.data || []).map((column) => {
        const id = column.id || column.column_id;
        const name = column.name || column.column_name;
        return (
          <TextField
            key={id}
            select
            size="small"
            label={`${name} source`}
            value={
              (value.column_span_mapping || []).find(
                (mapping) => mapping.column_id === id,
              )?.span_field || ""
            }
            onChange={(event) => {
              const mapping = (value.column_span_mapping || []).filter(
                (item) => item.column_id !== id,
              );
              if (event.target.value)
                mapping.push({ column_id: id, span_field: event.target.value });
              onChange({ ...value, column_span_mapping: mapping });
            }}
          >
            <MenuItem value="">Do not copy</MenuItem>
            <MenuItem value="input">Span input</MenuItem>
            <MenuItem value="output">Span output</MenuItem>
          </TextField>
        );
      })}
    </Stack>
  );
}
DatasetMapping.propTypes = {
  value: PropTypes.object.isRequired,
  onChange: PropTypes.func.isRequired,
};

// What a new rule of this queue does before anything is chosen. A rule finds
// single items, and nothing says which two of them would make a pair.
// eslint-disable-next-line react-refresh/only-export-components
export const defaultDestinationFor = (queue) =>
  isPairwiseQueue(queue)
    ? { ...defaultDestination, destination: "dataset" }
    : defaultDestination;

export default function RuleDestinationFields({
  value,
  onChange,
  sourceType,
  queueTakesItems = true,
}) {
  const supportsDataset = SPAN_SOURCES.includes(sourceType);
  return (
    <Stack spacing={1.5}>
      <TextField
        label="Sampling rate (%)"
        type="number"
        size="small"
        value={value.sampling_rate}
        inputProps={{ min: 0, max: 100, step: "any" }}
        helperText="The same item always gets the same sample decision. Zero routes nothing."
        onChange={(event) =>
          onChange({
            ...value,
            sampling_rate:
              event.target.value === "" ? "" : Number(event.target.value),
          })
        }
      />
      <TextField
        select
        size="small"
        label="Destination"
        helperText={
          queueTakesItems
            ? undefined
            : "A pairwise queue takes pairs, so a rule cannot add its matches to it."
        }
        value={value.destination}
        onChange={(event) =>
          onChange({
            ...value,
            destination: event.target.value,
            dataset: null,
            column_span_mapping: [],
            action_config:
              event.target.value === "webhook"
                ? { ...DEFAULT_WEBHOOK_CONFIG }
                : event.target.value === "add_tags"
                  ? { tags: [] }
                  : {},
          })
        }
      >
        <MenuItem value="queue" disabled={!queueTakesItems}>
          Annotation queue
        </MenuItem>
        <MenuItem value="dataset" disabled={!supportsDataset}>
          Dataset
        </MenuItem>
        <MenuItem value="webhook" disabled={!supportsDataset}>
          Webhook
        </MenuItem>
        <MenuItem value="add_tags" disabled={sourceType !== "trace"}>
          Add tags to traces
        </MenuItem>
      </TextField>
      {value.destination === "dataset" && (
        <DatasetMapping value={value} onChange={onChange} />
      )}
      {value.destination === "webhook" && (
        <WebhookFields value={value} onChange={onChange} />
      )}
      {value.destination === "add_tags" && (
        <TagFields value={value} onChange={onChange} />
      )}
    </Stack>
  );
}
RuleDestinationFields.propTypes = {
  value: PropTypes.object.isRequired,
  onChange: PropTypes.func.isRequired,
  sourceType: PropTypes.string.isRequired,
  queueTakesItems: PropTypes.bool,
};
