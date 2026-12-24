import React, { useCallback, useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack } from "@mui/material";
import Iconify from "src/components/iconify";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { enqueueSnackbar } from "notistack";
import { fDateTime } from "src/utils/format-time";
import TagChip from "src/components/traceDetail/TagChip";
import TagInput from "src/components/traceDetail/TagInput";
import { normalizeTags } from "src/components/traceDetail/tagUtils";
import { useGetTraceDetail } from "src/api/project/trace-detail";
import useObserveProjectPermissions from "src/sections/project/useObserveProjectPermissions";
import VoiceActionsDropdown, {
  VOICE_ACTIONS,
  VOICE_WRITE_ACTION_IDS,
} from "./VoiceActionsDropdown";

// Action ids that operate strictly on the trace record (and therefore
// no-op when the call isn't linked to a tracer trace).
const TRACE_GATED_ACTION_IDS = new Set(["tags", "dataset"]);

/**
 * Compact key:value chip — mirrors src/components/traceDetail/SpanDetailPane
 * MetricChip exactly (plain text, no Typography wrappers) so the voice
 * drawer looks identical to the trace drawer's metric row.
 */
const MetricChip = ({ label, value }) => (
  <Box
    sx={{
      display: "inline-flex",
      alignItems: "center",
      gap: 0.5,
      px: 1,
      py: 0.25,
      bgcolor: "background.neutral",
      border: "1px solid",
      borderColor: "divider",
      borderRadius: "4px",
      minWidth: 64,
      fontSize: 11,
      color: "text.primary",
      lineHeight: "14px",
      whiteSpace: "nowrap",
    }}
  >
    {label} : {value}
  </Box>
);

MetricChip.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.node.isRequired,
};

const formatDuration = (seconds) => {
  if (seconds == null) return null;
  const n = Number(seconds);
  if (!Number.isFinite(n)) return null;
  const m = Math.floor(n / 60);
  const s = Math.round(n % 60);
  if (m === 0) return `${s}s`;
  return `${m}m ${s}s`;
};

const formatMs = (ms) => {
  if (ms == null) return null;
  const n = Number(ms);
  if (!Number.isFinite(n) || n === 0) return null;
  return n < 1000 ? `${Math.round(n)}ms` : `${(n / 1000).toFixed(1)}s`;
};

const formatCost = (cost) => {
  if (cost == null) return null;
  const n = Number(cost);
  if (!Number.isFinite(n)) return null;
  if (n < 0.01) return `$${n.toFixed(4)}`;
  return `$${n.toFixed(2)}`;
};

/**
 * Inline tags row with add/edit/remove — mirrors the trace drawer's
 * InlineTagsRow (src/components/traceDetail/SpanDetailPane.jsx). Voice
 * calls persist tags on the underlying trace record via the same endpoint
 * trace tags use.
 */
const InlineTagsRow = ({ tags = [], traceId, readOnly = false }) => {
  const [isAdding, setIsAdding] = useState(false);
  const queryClient = useQueryClient();

  const normalized = useMemo(() => normalizeTags(tags), [tags]);

  const { mutate: saveTags, isPending } = useMutation({
    mutationFn: (newTags) =>
      axios.patch(apiPath("/tracer/trace/{id}/tags/", { id: traceId }), {
        tags: newTags,
      }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["voiceCallDetail"] });
      queryClient.invalidateQueries({ queryKey: ["trace-detail"] });
    },
    onError: () => {
      enqueueSnackbar("Failed to update tags", { variant: "error" });
    },
  });

  const persist = useCallback((next) => saveTags(next), [saveTags]);

  return (
    <Stack
      direction="row"
      sx={{ flexWrap: "wrap", gap: 0.5, alignItems: "center" }}
    >
      <Iconify
        icon="solar:tag-linear"
        width={13}
        sx={{ color: "text.disabled" }}
      />
      {normalized.map((tag, idx) => (
        <TagChip
          key={`${tag.name}-${idx}`}
          name={tag.name}
          color={tag.color}
          size="small"
          readOnly={readOnly}
          onRemove={() => persist(normalized.filter((_, i) => i !== idx))}
          onColorChange={(c) =>
            persist(
              normalized.map((t, i) => (i === idx ? { ...t, color: c } : t)),
            )
          }
          onRename={(n) => {
            if (normalized.some((t, i) => i !== idx && t.name === n)) return;
            persist(
              normalized.map((t, i) => (i === idx ? { ...t, name: n } : t)),
            );
          }}
        />
      ))}
      {!readOnly &&
        (isAdding ? (
          <Box
            sx={{ minWidth: 130 }}
            onBlur={(e) => {
              if (!e.currentTarget.contains(e.relatedTarget))
                setIsAdding(false);
            }}
          >
            <TagInput
              onAdd={(newTag) => {
                persist([...normalized, newTag]);
                setIsAdding(false);
              }}
              existingNames={normalized.map((t) => t.name)}
              disabled={isPending}
              placeholder="tag name"
            />
          </Box>
        ) : (
          <Button
            size="small"
            color="inherit"
            onClick={() => setIsAdding(true)}
            startIcon={<Iconify icon="solar:add-linear" width={11} />}
            sx={{ color: "text.secondary" }}
          >
            tag
          </Button>
        ))}
    </Stack>
  );
};

InlineTagsRow.propTypes = {
  tags: PropTypes.array,
  traceId: PropTypes.string,
  readOnly: PropTypes.bool,
};

const PROVIDER_LABELS = {
  others: "Phone",
  phone: "Phone",
  vapi: "Vapi",
  retell: "Retell AI",
  retell_chat: "Retell AI (Chat)",
  livekit: "LiveKit",
  livekit_bridge: "LiveKit",
  bland: "Bland.ai",
  elevenlabs: "ElevenLabs",
};

const formatProviderLabel = (provider) => {
  const raw = String(provider || "").trim();
  if (!raw) return "";
  return PROVIDER_LABELS[raw.toLowerCase()] || raw;
};

const formatEndedReason = (reason) => {
  const raw = String(reason || "").trim();
  if (!raw) return "";
  if (/^provider[-_]media[-_]lost$/i.test(raw)) {
    return "Media link lost";
  }
  if (
    /failed to create the livekit room/i.test(raw) ||
    /room_end:ServerError|room_delete:ServerError/i.test(raw)
  ) {
    return "Voice call could not start (platform voice bridge error).";
  }
  if (/background_audio_close:TimeoutError/i.test(raw)) {
    return "Voice call ended unexpectedly during audio teardown.";
  }
  if (/livekit test case failed; call teardown failed/i.test(raw)) {
    return "Voice call failed before connecting to the agent.";
  }
  return raw;
};

// hideStatusChip: for hosts whose header already shows the call's outcome.
const CallDetailsBar = ({
  data,
  onAction,
  hiddenActionIds = [],
  hideStatusChip = false,
  readOnly = false,
}) => {
  const { canEdit } = useObserveProjectPermissions();
  const canWrite = !readOnly && canEdit;
  const chips = useMemo(() => {
    const out = [];
    const callType = data?.call_type;
    if (callType) out.push({ label: "Type", value: String(callType) });

    const status = data?.status;
    if (status && !hideStatusChip) {
      out.push({
        label: "Status",
        value: String(status).replace(/_/g, " "),
      });
    }

    const duration = formatDuration(data?.duration_seconds ?? data?.duration);
    if (duration) out.push({ label: "Duration", value: duration });

    const avgLatency = formatMs(
      data?.avg_agent_latency_ms ?? data?.avg_agent_latency,
    );
    if (avgLatency) out.push({ label: "Avg Latency", value: avgLatency });

    if (data?.phone_number) {
      out.push({ label: "Phone", value: data.phone_number });
    }

    const provider = data?.provider || data?.call_metadata?.provider;
    if (provider)
      out.push({ label: "Provider", value: formatProviderLabel(provider) });

    const cost = formatCost(data?.cost ?? data?.total_cost);
    if (cost) out.push({ label: "Cost", value: cost });

    const timestamp = data?.timestamp || data?.created_at;
    if (timestamp) out.push({ label: "When", value: fDateTime(timestamp) });

    if (data?.ended_reason) {
      out.push({
        label: "Ended",
        value: formatEndedReason(data.ended_reason),
      });
    }
    return out;
  }, [data, hideStatusChip]);

  const providerEndReason = useMemo(() => {
    const raw =
      data?.provider_end_reason ?? data?.call_metadata?.provider_end_reason;
    const trimmed = typeof raw === "string" ? raw.trim() : "";
    return trimmed || null;
  }, [data?.provider_end_reason, data?.call_metadata?.provider_end_reason]);

  // Tags persist on the trace record, so we need the canonical trace_id
  // (not the call_execution_id that `data.id` carries in simulate mode).
  const traceId = data?.trace_id;
  // The voice call detail endpoint does not ship a `tags` field for
  // observe calls, so we fall back to fetching the canonical trace
  // record. Only do this for the observe (project) module — simulate
  // call IDs aren't real tracer traces and the endpoint 404s, which
  // surfaces a nasty "Unable to retrieve trace" toast.
  const isObserve = data?.module === "project";
  const { data: traceDetail } = useGetTraceDetail(isObserve ? traceId : null, {
    projectId: data?.project_id,
  });
  const tags =
    traceDetail?.trace?.tags ||
    traceDetail?.tags ||
    data?.tags ||
    data?.trace?.tags ||
    [];

  const actions = useMemo(() => {
    const hiddenIds = new Set(hiddenActionIds);
    const availableActions = data?.trace_id
      ? VOICE_ACTIONS
      : VOICE_ACTIONS.filter((a) => !TRACE_GATED_ACTION_IDS.has(a.id));

    return availableActions.filter(
      (a) =>
        !hiddenIds.has(a.id) && (canWrite || !VOICE_WRITE_ACTION_IDS.has(a.id)),
    );
  }, [data?.trace_id, hiddenActionIds, canWrite]);

  if (
    chips.length === 0 &&
    !providerEndReason &&
    tags.length === 0 &&
    !onAction &&
    !(traceId && canWrite)
  )
    return null;

  return (
    <Box
      sx={{
        px: 1.25,
        py: 1,
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: "background.default",
        flexShrink: 0,
      }}
    >
      {/* Top row — Actions button top-right, like trace drawer. Actions
          that mutate the trace record ("Add tags", "Move to dataset") need a real tracer trace to exist
          for this call. Gate on the presence of a genuine `trace_id` on the
          data payload (distinct from the CallExecution id fallback)
          so the menu items aren't rendered as inert clicks. */}
      {onAction && (
        <Stack direction="row" justifyContent="flex-end" sx={{ mb: 0.75 }}>
          <VoiceActionsDropdown onAction={onAction} actions={actions} />
        </Stack>
      )}

      {/* Metric chips */}
      {chips.length > 0 && (
        <Stack
          direction="row"
          alignItems="center"
          gap={0.5}
          sx={{ flexWrap: "wrap" }}
        >
          {chips.map((c) => (
            <MetricChip key={c.label} label={c.label} value={c.value} />
          ))}
        </Stack>
      )}

      {/* Provider-reported end reason (e.g. Retell disconnection_reason or Vapi endedReason) */}
      {providerEndReason && (
        <Box
          sx={{
            mt: 0.5,
            fontSize: 11,
            color: "text.secondary",
            lineHeight: "14px",
          }}
        >
          {`${formatProviderLabel(data?.provider || data?.call_metadata?.provider) || "Provider"}: ${providerEndReason}`}
        </Box>
      )}

      {/* Inline tags row with "+ tag" — only when we have a traceId to
          persist against. Mirrors trace drawer InlineTagsRow exactly. */}
      {traceId && (canWrite || tags.length > 0) && (
        <Box sx={{ mt: 0.75 }}>
          <InlineTagsRow tags={tags} traceId={traceId} readOnly={!canWrite} />
        </Box>
      )}
    </Box>
  );
};

CallDetailsBar.propTypes = {
  data: PropTypes.object,
  onAction: PropTypes.func,
  hiddenActionIds: PropTypes.arrayOf(PropTypes.string),
  hideStatusChip: PropTypes.bool,
  readOnly: PropTypes.bool,
};

export default CallDetailsBar;
