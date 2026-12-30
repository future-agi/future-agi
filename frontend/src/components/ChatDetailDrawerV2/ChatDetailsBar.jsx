import { formatExactMoney } from "src/sections/common/format/money";
import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack } from "@mui/material";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { enqueueSnackbar } from "notistack";
import axios from "src/utils/axios";
import { apiPath } from "src/api/contracts/api-surface";
import { fDateTime } from "src/utils/format-time";
import CustomTooltip from "src/components/tooltip/CustomTooltip";
import Iconify from "src/components/iconify";
import TagChip from "src/components/traceDetail/TagChip";
import TagInput from "src/components/traceDetail/TagInput";
import { normalizeTags } from "src/components/traceDetail/tagUtils";
import { useGetTraceDetail } from "src/api/project/trace-detail";
import ViewerLock from "src/sections/simulate/environments/components/ViewerLock";
import { useCanStartRuns } from "src/sections/projects/runPermission";
import { viewerCant } from "src/utils/rolePermissionMapping";
import VoiceActionsDropdown, {
  VOICE_ACTIONS,
} from "src/components/VoiceDetailDrawerV2/VoiceActionsDropdown";
import { chatValues } from "./chatRow";
import { DRAWER_MODULE, TAG_INVALIDATION_QUERY_KEYS } from "./constants";

// Chat top bar — chip strip + actions dropdown + inline tags row.
// Mirrors the voice CallDetailsBar, minus voice-only fields.

// Action ids that operate on the trace record (and therefore require
// `data.trace_id` to be a real tracer trace — CallExecution ids would
// 404). Mirrors the gating in `VoiceDetailDrawerV2/CallDetailsBar.jsx`.
const TRACE_GATED_ACTION_IDS = new Set(["tags"]);

/**
 * Responsive metric chip. The value cell gets a `min-width: 0` + ellipsis
 * so long strings (notably ended_reason, which is a free-form sentence)
 * truncate instead of blowing past the drawer's right edge. Full text is
 * always available via tooltip on hover.
 */
const MetricChip = ({ label, value }) => {
  const fullText =
    typeof value === "string" || typeof value === "number" ? String(value) : "";
  return (
    <CustomTooltip
      show={!!fullText}
      title={fullText}
      arrow
      size="small"
      type="black"
      placement="top"
    >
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
          maxWidth: "100%",
          fontSize: 11,
          color: "text.primary",
          lineHeight: "14px",
        }}
      >
        <Box component="span" sx={{ flexShrink: 0, whiteSpace: "nowrap" }}>
          {label} :
        </Box>
        <Box
          component="span"
          sx={{
            minWidth: 0,
            overflow: "hidden",
            textOverflow: "ellipsis",
            whiteSpace: "nowrap",
          }}
        >
          {value}
        </Box>
      </Box>
    </CustomTooltip>
  );
};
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

const formatCost = (cost) => formatExactMoney(cost, { missing: null });

/**
 * Inline tags row with add/edit/remove — ported from
 * `VoiceDetailDrawerV2/CallDetailsBar.jsx`. Tags persist on the chat
 * row's underlying trace record via the same `/tracer/trace/{id}/tags/`
 * PATCH that voice uses.
 */
const InlineTagsRow = ({ tags = [], traceId }) => {
  const [isAdding, setIsAdding] = useState(false);
  const queryClient = useQueryClient();
  // The server refuses a Viewer every change of the tags.
  const isViewer = !useCanStartRuns();

  const normalized = useMemo(() => normalizeTags(tags), [tags]);

  const { mutate: saveTags, isPending } = useMutation({
    mutationFn: (newTags) =>
      axios.patch(apiPath("/tracer/trace/{id}/tags/", { id: traceId }), {
        tags: newTags,
      }),
    onSuccess: () => {
      TAG_INVALIDATION_QUERY_KEYS.forEach((queryKey) =>
        queryClient.invalidateQueries({ queryKey }),
      );
    },
    onError: () => {
      enqueueSnackbar("Failed to update tags", { variant: "error" });
    },
  });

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
          readOnly={isViewer}
          onRemove={() => saveTags(normalized.filter((_, i) => i !== idx))}
          onColorChange={(c) =>
            saveTags(
              normalized.map((t, i) => (i === idx ? { ...t, color: c } : t)),
            )
          }
          onRename={(n) => {
            if (normalized.some((t, i) => i !== idx && t.name === n)) return;
            saveTags(
              normalized.map((t, i) => (i === idx ? { ...t, name: n } : t)),
            );
          }}
        />
      ))}
      {isAdding ? (
        <Box
          sx={{ minWidth: 130 }}
          onBlur={(e) => {
            if (!e.currentTarget.contains(e.relatedTarget)) setIsAdding(false);
          }}
        >
          <TagInput
            onAdd={(newTag) => {
              saveTags([...normalized, newTag]);
              setIsAdding(false);
            }}
            existingNames={normalized.map((t) => t.name)}
            disabled={isPending}
            placeholder="tag name"
          />
        </Box>
      ) : (
        <ViewerLock locked={isViewer} title={viewerCant("add tags")}>
          <Button
            size="small"
            color="inherit"
            disabled={isViewer}
            onClick={() => setIsAdding(true)}
            startIcon={<Iconify icon="solar:add-linear" width={11} />}
            sx={{ color: "text.secondary" }}
          >
            tag
          </Button>
        </ViewerLock>
      )}
    </Stack>
  );
};
InlineTagsRow.propTypes = {
  tags: PropTypes.array,
  traceId: PropTypes.string,
};

const ChatDetailsBar = ({ data, onAction }) => {
  const chips = useMemo(() => {
    const out = [];

    const status = data?.status;
    if (status) {
      out.push({
        label: "Status",
        value: String(status).replace(/_/g, " "),
      });
    }

    const duration = formatDuration(data?.duration_seconds ?? data?.duration);
    if (duration) out.push({ label: "Duration", value: duration });

    const avgLatency = formatMs(
      data?.avg_agent_latency_ms ?? data?.avg_latency_ms ?? data?.avg_latency,
    );
    if (avgLatency) out.push({ label: "Avg Latency", value: avgLatency });

    const turns = data?.turn_count ?? data?.turnCount;
    if (turns != null) out.push({ label: "Turns", value: String(turns) });

    const totalTokens = data?.total_tokens ?? data?.totalTokens;
    if (totalTokens != null) {
      out.push({ label: "Tokens", value: String(totalTokens) });
    }

    const cost = formatCost(data?.cost ?? data?.total_cost);
    if (cost) out.push({ label: "Cost", value: cost });

    const timestamp = data?.timestamp || data?.created_at;
    if (timestamp) out.push({ label: "When", value: fDateTime(timestamp) });

    if (data?.ended_reason) {
      out.push({
        label: "Ended",
        value: data.ended_reason,
      });
    }
    return out;
  }, [data]);

  // Tags persist on the trace record so we need a real `trace_id`
  // (CallExecution ids 404 against the tag endpoint). For the
  // simulate module we read tags from the data payload directly; for
  // observe (project) we fall back to fetching the canonical trace
  // detail so the chip row stays in sync.
  const traceId = data?.trace_id;
  const isObserve = data?.module === DRAWER_MODULE.OBSERVE;
  const { data: traceDetail } = useGetTraceDetail(isObserve ? traceId : null, {
    projectId: data?.project_id,
    acceptPartial: true,
  });
  const tags =
    traceDetail?.trace?.tags ||
    traceDetail?.tags ||
    data?.tags ||
    data?.trace?.tags ||
    [];

  if (chips.length === 0 && !onAction && !traceId) return null;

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
      {onAction && (
        <Stack direction="row" justifyContent="flex-end" sx={{ mb: 0.75 }}>
          <VoiceActionsDropdown
            onAction={onAction}
            // Tags are hidden when there's no real trace_id so the menu
            // doesn't render dead clicks. A dataset row comes from the trace
            // or from the chat's own messages. The menu itself switches off
            // what a Viewer can't do.
            actions={VOICE_ACTIONS.filter((a) => {
              if (a.id === "dataset")
                return Boolean(data?.trace_id || chatValues(data?.transcript));
              return data?.trace_id || !TRACE_GATED_ACTION_IDS.has(a.id);
            })}
          />
        </Stack>
      )}

      {chips.length > 0 && (
        <Stack
          direction="row"
          alignItems="center"
          gap={0.5}
          sx={{
            flexWrap: "wrap",
            minWidth: 0,
            width: "100%",
          }}
        >
          {chips.map((c) => (
            <MetricChip key={c.label} label={c.label} value={c.value} />
          ))}
        </Stack>
      )}

      {traceId && (
        <Box sx={{ mt: 0.75 }}>
          <InlineTagsRow tags={tags} traceId={traceId} />
        </Box>
      )}
    </Box>
  );
};

ChatDetailsBar.propTypes = {
  data: PropTypes.object,
  onAction: PropTypes.func,
};

export default ChatDetailsBar;
