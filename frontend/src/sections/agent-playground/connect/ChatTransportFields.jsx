import PropTypes from "prop-types";
import { Alert, Box, Button, Stack, Tab, Typography } from "@mui/material";
import { SegmentedTabs } from "src/components/tabs/tabs";
import StatusBadge from "src/components/status-badge";
import Field from "src/sections/simulate/environments/components/Field";
import {
  CAPABILITIES,
  CHAT_TRANSPORTS,
  capabilityStatusOf,
  continuityText,
} from "./chatTransport";

/** The transport picker of a chat endpoint, and how its turns and replies map. */
export function ChatTransportPicker({ value, onChange }) {
  return (
    <Stack spacing={0.5}>
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        How the agent talks
      </Typography>
      <SegmentedTabs
        value={value}
        onChange={(_, next) => {
          if (next) onChange(next);
        }}
        aria-label="Chat transport"
      >
        {CHAT_TRANSPORTS.map((item) => (
          <Tab key={item.value} value={item.value} label={item.label} />
        ))}
      </SegmentedTabs>
    </Stack>
  );
}

ChatTransportPicker.propTypes = {
  value: PropTypes.string.isRequired,
  onChange: PropTypes.func.isRequired,
};

export function ChatTransportMapping({ transport, mapping, onChange }) {
  const set = (field) => (next) => onChange({ ...mapping, [field]: next });
  if (transport === "process") {
    return (
      <Alert severity="info">
        A process agent runs from its uploaded code in our sandbox. We start it
        once per conversation and send each turn as one line of JSON. Upload the
        agent&apos;s folder or connect its GitHub repository to use it.
      </Alert>
    );
  }
  if (transport === "http") return null;
  const websocket = transport === "websocket";
  return (
    <Stack spacing={1.75}>
      <Field
        label={websocket ? "Request message (optional)" : "Request body"}
        required={!websocket}
        placeholder='{"text": "{{new_message_content}}", "conversation_id": "{{thread_id}}"}'
        value={mapping.requestTemplate}
        onChange={set("requestTemplate")}
        multiline
        mono
        helper={
          websocket
            ? "The agent's own message, as JSON. Leave it blank if the agent uses the Future AGI message format. Use {{new_message_content}}, {{thread_id}} and {{session_id}}."
            : "The JSON the agent takes for one turn. Use {{new_message_content}} and {{thread_id}}."
        }
        inputProps={{
          "aria-label": websocket
            ? "Request message (optional)"
            : "Request body",
        }}
      />
      {(!websocket || mapping.requestTemplate.trim()) && (
        <>
          <Field
            label="Reply text path"
            required
            placeholder="data.delta"
            value={mapping.textPath}
            onChange={set("textPath")}
            mono
            helper={
              websocket
                ? "Where each message holds reply text, starting from data."
                : "Where each event holds reply text, starting from data."
            }
            inputProps={{ "aria-label": "Reply text path" }}
          />
          <Stack direction="row" spacing={1}>
            <Field
              fullWidth
              label={websocket ? "End path (optional)" : "End path"}
              required={!websocket}
              placeholder="data.type"
              value={mapping.completionPath}
              onChange={set("completionPath")}
              mono
              inputProps={{
                "aria-label": websocket ? "End path (optional)" : "End path",
              }}
            />
            <Field
              fullWidth
              label="End value"
              required={!websocket || !!mapping.completionPath.trim()}
              placeholder="done"
              value={mapping.completionValue}
              onChange={set("completionValue")}
              mono
              inputProps={{ "aria-label": "End value" }}
            />
          </Stack>
          {websocket && (
            <Field
              label="Session id path (optional)"
              placeholder="data.session_id"
              value={mapping.sessionPath}
              onChange={set("sessionPath")}
              mono
              helper="A message field holding the agent's session id. It's sent back as {{session_id}}."
              inputProps={{ "aria-label": "Session id path (optional)" }}
            />
          )}
          <Typography sx={{ typography: "s3", color: "text.subtitle" }}>
            {websocket && !mapping.completionPath.trim()
              ? "Without an end path, the first message with reply text is the whole reply. One socket stays open for the whole conversation."
              : "Reply text is joined until the end value arrives."}
          </Typography>
        </>
      )}
    </Stack>
  );
}

ChatTransportMapping.propTypes = {
  transport: PropTypes.string.isRequired,
  mapping: PropTypes.object.isRequired,
  onChange: PropTypes.func.isRequired,
};

/** The two-turn connection check: its button and its result. */
export function ConnectionCheck({ disabled, pending, result, error, onCheck }) {
  return (
    <Stack spacing={1}>
      <Box>
        <Button
          variant="outlined"
          size="small"
          disabled={disabled || pending}
          onClick={onCheck}
        >
          {pending ? "Checking…" : "Check connection"}
        </Button>
      </Box>
      {error && <Alert severity="error">{error}</Alert>}
      {result && (
        <Stack
          spacing={1}
          sx={{
            p: 1.5,
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
          }}
          aria-label="Connection check result"
        >
          <Stack direction="row" spacing={1} alignItems="center">
            <StatusBadge
              status={result.passed ? "passed" : "failed"}
              label={result.passed ? "Same conversation" : "Not kept"}
            />
            <Typography sx={{ typography: "s1" }}>
              {continuityText(result)}
            </Typography>
          </Stack>
          <Stack direction="row" flexWrap="wrap" gap={1.5}>
            {CAPABILITIES.map(({ key, label }) => {
              const shown = capabilityStatusOf(result.capabilities?.[key]);
              return (
                <Stack
                  key={key}
                  direction="row"
                  spacing={0.5}
                  alignItems="center"
                >
                  <Typography
                    sx={{ typography: "s3", color: "text.secondary" }}
                  >
                    {label}
                  </Typography>
                  <StatusBadge
                    status={shown.status}
                    label={shown.label}
                    size="sm"
                  />
                </Stack>
              );
            })}
          </Stack>
        </Stack>
      )}
    </Stack>
  );
}

ConnectionCheck.propTypes = {
  disabled: PropTypes.bool,
  pending: PropTypes.bool,
  result: PropTypes.object,
  error: PropTypes.string,
  onCheck: PropTypes.func.isRequired,
};
