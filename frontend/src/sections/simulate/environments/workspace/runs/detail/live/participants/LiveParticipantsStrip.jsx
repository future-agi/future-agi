import PropTypes from "prop-types";
import { useCallback, useEffect, useId, useMemo, useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Chip,
  Collapse,
  Stack,
  Tooltip,
  Typography,
  keyframes,
} from "@mui/material";
import { useTheme } from "@mui/material/styles";

import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge/StatusBadge";
import usePrefersReducedMotion from "src/sections/simulate/environments/components/usePrefersReducedMotion";
import SequenceDiagram from "../../participants/SequenceDiagram";
import {
  LIVE_PARTICIPANT_ROLE,
  LIVE_PARTICIPANT_STATE,
  LIVE_PARTICIPANT_STATE_META,
  LIVE_PARTICIPANT_STRIP_VARIANT,
  LIVE_PARTICIPANTS_COPY,
  LIVE_PARTICIPANTS_LAYOUT,
} from "./participants.constants";
import {
  buildLiveSequenceModel,
  deriveLiveParticipantsModel,
  formatChannelLabel,
  getChannelIcon,
} from "./participants.utils";

const NODE_COLUMN_WIDTH = 140;

const activeRingPulse = keyframes`
  0%, 100% { opacity: 1; }
  50% { opacity: 0.45; }
`;

function stateColorFor(state, isActive) {
  if (state === LIVE_PARTICIPANT_STATE.ERROR) return "status.danger.fg";
  if (state === LIVE_PARTICIPANT_STATE.WAITING) return "status.warning.fg";
  if (isActive) return "primary.main";
  if (state === LIVE_PARTICIPANT_STATE.DONE) return "text.primary";
  return "text.tertiary";
}

function buildMetricsLabel(node) {
  const parts = [];
  if (node.turnCount > 0) {
    parts.push(LIVE_PARTICIPANTS_COPY.turnCount(node.turnCount));
  }
  if (node.handoffCount > 0) {
    parts.push(LIVE_PARTICIPANTS_COPY.handoffCount(node.handoffCount));
  }
  return parts.join(" · ");
}

function HandoffArcsSvg({ nodes, handoffs, callerActive }) {
  const theme = useTheme();
  const markerPrefix = useId().replace(/:/g, "");
  const indexById = useMemo(
    () => new Map(nodes.map((node, index) => [node.id, index])),
    [nodes],
  );

  const uniqueArcs = useMemo(() => {
    const seen = new Set();
    const list = [];

    if (callerActive && nodes.length >= 2) {
      const fromId = nodes[0].id;
      const toId = nodes[1].id;
      const key = `conv:${fromId}->${toId}`;
      seen.add(key);
      list.push({
        id: key,
        fromIndex: 0,
        toIndex: 1,
        isReturn: false,
        isError: false,
        isConversationLink: true,
        label: LIVE_PARTICIPANTS_COPY.handoffArrowLabel(
          nodes[0].name,
          nodes[1].name,
        ),
      });
    }

    handoffs.forEach((handoff) => {
      const fromIndex = indexById.get(handoff.fromId);
      const toIndex = indexById.get(handoff.toId);
      if (fromIndex == null || toIndex == null || fromIndex === toIndex) return;
      const dedupeKey = `${handoff.fromId}->${handoff.toId}:${handoff.isReturn ? "ret" : "go"}`;
      if (seen.has(dedupeKey)) return;
      seen.add(dedupeKey);
      list.push({
        id: handoff.id,
        fromIndex,
        toIndex,
        isReturn: handoff.isReturn,
        isError: handoff.isError,
        isConversationLink: false,
        label: LIVE_PARTICIPANTS_COPY.handoffSummaryLabel(
          handoff.fromName,
          handoff.toName,
          handoff.reason,
        ),
      });
    });

    return list;
  }, [callerActive, handoffs, indexById, nodes]);

  if (uniqueArcs.length === 0) return null;

  const svgWidth = nodes.length * NODE_COLUMN_WIDTH;
  const svgHeight = LIVE_PARTICIPANTS_LAYOUT.ARC_SVG_HEIGHT;
  const baseY = LIVE_PARTICIPANTS_LAYOUT.ARC_BASE_Y;
  const centerXOf = (index) =>
    index * NODE_COLUMN_WIDTH + NODE_COLUMN_WIDTH / 2;

  const primaryMarkerId = `${markerPrefix}-primary`;
  const returnMarkerId = `${markerPrefix}-return`;
  const errorMarkerId = `${markerPrefix}-error`;

  return (
    <Box
      sx={{
        width: svgWidth,
        mx: "auto",
        lineHeight: 0,
      }}
    >
      <svg
        data-testid="participants-handoff-arcs"
        width={svgWidth}
        height={svgHeight}
        viewBox={`0 0 ${svgWidth} ${svgHeight}`}
        role="img"
        aria-label={LIVE_PARTICIPANTS_COPY.handoffArcsAriaLabel}
        style={{ display: "block", width: "100%", height: "auto" }}
      >
        <defs>
          <marker
            id={primaryMarkerId}
            viewBox="0 0 8 8"
            refX="7"
            refY="4"
            markerWidth="6"
            markerHeight="6"
            orient="auto"
          >
            <path d="M0,0 L8,4 L0,8 z" fill={theme.palette.primary.main} />
          </marker>
          <marker
            id={returnMarkerId}
            viewBox="0 0 8 8"
            refX="7"
            refY="4"
            markerWidth="6"
            markerHeight="6"
            orient="auto"
          >
            <path d="M0,0 L8,4 L0,8 z" fill={theme.palette.text.secondary} />
          </marker>
          <marker
            id={errorMarkerId}
            viewBox="0 0 8 8"
            refX="7"
            refY="4"
            markerWidth="6"
            markerHeight="6"
            orient="auto"
          >
            <path d="M0,0 L8,4 L0,8 z" fill={theme.palette.error.main} />
          </marker>
        </defs>
        {uniqueArcs.map((arc, arcIndex) => {
          const direction = arc.toIndex > arc.fromIndex ? 1 : -1;
          const span = Math.abs(arc.toIndex - arc.fromIndex);
          const startX = centerXOf(arc.fromIndex) + direction * 12;
          const endX = centerXOf(arc.toIndex) - direction * 12;
          const midX = (startX + endX) / 2;
          const lift =
            16 +
            (span - 1) * 7 +
            (arc.isReturn ? LIVE_PARTICIPANTS_LAYOUT.ARC_STEP_OFFSET_Y : 0) +
            (arcIndex > 2 ? 3 : 0);
          const controlY = Math.max(
            LIVE_PARTICIPANTS_LAYOUT.ARC_MIN_PEAK_Y,
            baseY - lift,
          );
          const strokeColor = arc.isError
            ? theme.palette.error.main
            : arc.isReturn
              ? theme.palette.text.secondary
              : theme.palette.primary.main;
          const markerId = arc.isError
            ? errorMarkerId
            : arc.isReturn
              ? returnMarkerId
              : primaryMarkerId;

          return (
            <path
              key={arc.id}
              data-handoff-arc={arc.isConversationLink ? undefined : "true"}
              data-handoff-kind={arc.isReturn ? "return" : "handoff"}
              d={`M ${startX} ${baseY} Q ${midX} ${controlY} ${endX} ${baseY}`}
              fill="none"
              stroke={strokeColor}
              strokeWidth="1.5"
              strokeDasharray={arc.isReturn ? "4 3" : undefined}
              markerEnd={`url(#${markerId})`}
            >
              <title>{arc.label}</title>
            </path>
          );
        })}
      </svg>
    </Box>
  );
}

HandoffArcsSvg.propTypes = {
  nodes: PropTypes.array.isRequired,
  handoffs: PropTypes.array.isRequired,
  callerActive: PropTypes.bool,
};

function ParticipantGraphNode({
  node,
  selected,
  interactive,
  onSelect,
  prefersReducedMotion,
}) {
  const stateMeta =
    LIVE_PARTICIPANT_STATE_META[node.state] ||
    LIVE_PARTICIPANT_STATE_META[LIVE_PARTICIPANT_STATE.IDLE];
  const roleLabel = LIVE_PARTICIPANTS_COPY.roleLabel[node.role] || node.role;
  const channelLabel = formatChannelLabel(node.channel);
  const metricsLabel = buildMetricsLabel(node);
  const isCaller = node.role === LIVE_PARTICIPANT_ROLE.CALLER;
  const isCoordinator = node.role === LIVE_PARTICIPANT_ROLE.COORDINATOR;
  const isError = node.state === LIVE_PARTICIPANT_STATE.ERROR;

  const avatarBg = isCaller
    ? "background.neutral"
    : isError
      ? "status.danger.bg"
      : isCoordinator
        ? "status.discovery.bg"
        : "status.info.bg";

  const avatarColor = isCaller
    ? "text.secondary"
    : isError
      ? "status.danger.fg"
      : isCoordinator
        ? "primary.main"
        : "status.info.fg";

  const avatarRingColor = isError
    ? "status.danger.solid"
    : node.isActive
      ? "primary.main"
      : selected
        ? "border.selected"
        : null;

  const content = (
    <Stack
      alignItems="center"
      spacing={0.5}
      sx={{ width: NODE_COLUMN_WIDTH, px: 0.75, py: 0.5 }}
    >
      <Box
        data-participant-active={node.isActive ? "true" : "false"}
        sx={{
          position: "relative",
          width: (theme) => theme.spacing(5),
          height: (theme) => theme.spacing(5),
          borderRadius: "50%",
          display: "grid",
          placeItems: "center",
          bgcolor: avatarBg,
          color: avatarColor,
          border: "1px solid",
          borderColor: selected
            ? "border.selected"
            : isCaller
              ? "divider"
              : "transparent",
          ...(avatarRingColor && {
            outline: "2px solid",
            outlineColor: avatarRingColor,
            outlineOffset: (theme) => theme.spacing(0.375),
          }),
          ...(node.isActive &&
            !prefersReducedMotion && {
              animation: `${activeRingPulse} 1.8s ease-in-out infinite`,
            }),
        }}
      >
        {isCaller ? (
          <Iconify icon="solar:user-linear" width={18} />
        ) : (
          <Typography
            component="span"
            sx={{ typography: "s2", fontWeight: 600, color: "inherit" }}
          >
            {node.initials}
          </Typography>
        )}
      </Box>

      <Typography
        noWrap
        sx={{
          typography: "s2",
          fontWeight: 600,
          color: "text.primary",
          maxWidth: "100%",
        }}
      >
        {node.name}
      </Typography>

      <Stack
        direction="row"
        alignItems="center"
        justifyContent="center"
        spacing={0.5}
        flexWrap="wrap"
      >
        <Typography
          sx={{
            typography: "s3",
            fontWeight:
              node.isActive || node.state === LIVE_PARTICIPANT_STATE.DONE
                ? 600
                : 400,
            color: stateColorFor(node.state, node.isActive),
          }}
        >
          {stateMeta.label}
        </Typography>
        {!isCaller && (
          <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
            {`· ${roleLabel}`}
          </Typography>
        )}
      </Stack>

      {channelLabel && (
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.375}
          sx={{ color: "text.tertiary" }}
        >
          <Iconify icon={getChannelIcon(node.channel)} width={12} />
          <Typography sx={{ typography: "s3", color: "inherit" }}>
            {channelLabel}
          </Typography>
        </Stack>
      )}

      {metricsLabel && (
        <Typography
          sx={{
            typography: "code_sm",
            color: "text.tertiary",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {metricsLabel}
        </Typography>
      )}
    </Stack>
  );

  if (!interactive) {
    return (
      <Box
        data-testid={`participant-node-${node.id}`}
        data-participant-role={node.role}
        data-participant-state={node.state}
      >
        {content}
      </Box>
    );
  }

  return (
    <ButtonBase
      data-testid={`participant-node-${node.id}`}
      data-participant-role={node.role}
      data-participant-state={node.state}
      aria-pressed={selected}
      aria-label={LIVE_PARTICIPANTS_COPY.nodeAriaLabel(
        node.name,
        roleLabel,
        stateMeta.label,
        selected,
      )}
      onClick={() => onSelect(selected ? null : node.id)}
      sx={{
        borderRadius: 1,
        bgcolor: selected ? "action.selected" : "transparent",
        "&:hover": { bgcolor: "action.hover" },
        "&:focus-visible": {
          outline: (theme) => `2px solid ${theme.palette.border.focus}`,
          outlineOffset: -2,
        },
      }}
    >
      {content}
    </ButtonBase>
  );
}

ParticipantGraphNode.propTypes = {
  node: PropTypes.object.isRequired,
  selected: PropTypes.bool,
  interactive: PropTypes.bool,
  onSelect: PropTypes.func,
  prefersReducedMotion: PropTypes.bool,
};

function CompactParticipantPill({ node, selected, interactive, onSelect }) {
  const stateMeta =
    LIVE_PARTICIPANT_STATE_META[node.state] ||
    LIVE_PARTICIPANT_STATE_META[LIVE_PARTICIPANT_STATE.IDLE];
  const roleLabel = LIVE_PARTICIPANTS_COPY.roleLabel[node.role] || node.role;
  const channelLabel = formatChannelLabel(node.channel);
  const metricsLabel = buildMetricsLabel(node);

  const labelContent = (
    <Stack direction="row" alignItems="center" spacing={0.625}>
      <StatusBadge
        status={node.isActive ? "running" : node.state}
        role={stateMeta.role}
        label={node.name}
        variant="dot"
      />
      <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
        {channelLabel ? `${roleLabel} · ${channelLabel}` : roleLabel}
      </Typography>
      {metricsLabel && (
        <Typography
          sx={{
            typography: "code_sm",
            color: "text.tertiary",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {metricsLabel}
        </Typography>
      )}
    </Stack>
  );

  if (!interactive) {
    return (
      <Box
        data-testid={`participant-node-${node.id}`}
        data-participant-role={node.role}
        data-participant-state={node.state}
        data-participant-active={node.isActive ? "true" : "false"}
        sx={{
          px: 1,
          py: 0.375,
          borderRadius: 1,
          border: "1px solid",
          borderColor: node.isActive ? "border.selected" : "divider",
          bgcolor: "background.neutral",
        }}
      >
        {labelContent}
      </Box>
    );
  }

  return (
    <ButtonBase
      data-testid={`participant-node-${node.id}`}
      data-participant-role={node.role}
      data-participant-state={node.state}
      data-participant-active={node.isActive ? "true" : "false"}
      aria-pressed={selected}
      aria-label={LIVE_PARTICIPANTS_COPY.nodeAriaLabel(
        node.name,
        roleLabel,
        stateMeta.label,
        selected,
      )}
      onClick={() => onSelect(selected ? null : node.id)}
      sx={{
        px: 1,
        py: 0.375,
        borderRadius: 1,
        border: "1px solid",
        borderColor: selected || node.isActive ? "border.selected" : "divider",
        bgcolor: selected ? "action.selected" : "background.neutral",
        "&:hover": { bgcolor: "action.hover" },
      }}
    >
      {labelContent}
    </ButtonBase>
  );
}

CompactParticipantPill.propTypes = {
  node: PropTypes.object.isRequired,
  selected: PropTypes.bool,
  interactive: PropTypes.bool,
  onSelect: PropTypes.func,
};

export default function LiveParticipantsStrip({
  run = null,
  trial = null,
  evidence = null,
  isLive = undefined,
  participants = null,
  variant = LIVE_PARTICIPANT_STRIP_VARIANT.FULL,
  selectedParticipantId = null,
  onSelectParticipant = null,
  onJumpToTurn = null,
  defaultSequenceOpen = false,
}) {
  const prefersReducedMotion = usePrefersReducedMotion();
  const [sequenceOpen, setSequenceOpen] = useState(
    Boolean(defaultSequenceOpen),
  );
  const [selectedStep, setSelectedStep] = useState(null);
  const sequencePanelId = useId();

  const trialKey = trial?.call_execution_id || trial?.scenario_key || "";
  useEffect(() => {
    setSelectedStep(null);
  }, [trialKey]);

  const model = useMemo(
    () =>
      deriveLiveParticipantsModel({
        run,
        trial,
        evidence,
        isLive,
        participants,
      }),
    [run, trial, evidence, isLive, participants],
  );

  const liveSequence = useMemo(
    () =>
      sequenceOpen && model.shouldShow
        ? buildLiveSequenceModel({
            run,
            trial,
            evidence,
            isLive,
            participants,
          })
        : null,
    [
      sequenceOpen,
      model.shouldShow,
      run,
      trial,
      evidence,
      isLive,
      participants,
    ],
  );

  const handleShowInTranscript = useCallback(
    (location) => {
      if (!onJumpToTurn) return;
      const selectedStepObj = liveSequence?.steps?.find(
        (step) => step.n === selectedStep,
      );
      const sourceTurnIndex =
        typeof selectedStepObj?.sourceTurnIndex === "number"
          ? selectedStepObj.sourceTurnIndex
          : undefined;
      onJumpToTurn(
        sourceTurnIndex != null ? { ...location, sourceTurnIndex } : location,
      );
    },
    [onJumpToTurn, liveSequence, selectedStep],
  );

  if (!model.shouldShow) {
    return null;
  }

  const interactive = typeof onSelectParticipant === "function";
  const isCompact = variant === LIVE_PARTICIPANT_STRIP_VARIANT.COMPACT;
  const agentNodes = model.nodes.filter(
    (node) => node.role !== LIVE_PARTICIPANT_ROLE.CALLER,
  );
  const summaryParts = [
    LIVE_PARTICIPANTS_COPY.workerCount(model.workers.length),
    ...(model.handoffs.length > 0
      ? [LIVE_PARTICIPANTS_COPY.handoffCount(model.handoffs.length)]
      : []),
  ].join(" · ");

  const callerSpoke =
    model.caller.turnCount > 0 && model.coordinator.turnCount > 0;

  return (
    <Box
      data-testid="live-participants-strip"
      data-variant={variant}
      aria-label={LIVE_PARTICIPANTS_COPY.stripAriaLabel}
      sx={{
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        flexShrink: 0,
      }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        flexWrap="wrap"
        useFlexGap
        sx={{ px: 2, py: 0.875 }}
      >
        <Stack direction="row" alignItems="center" spacing={0.75}>
          <Iconify
            icon="solar:users-group-rounded-linear"
            width={15}
            sx={{ color: "text.secondary" }}
          />
          <Typography
            sx={{ typography: "s3", fontWeight: 600, color: "text.secondary" }}
          >
            {LIVE_PARTICIPANTS_COPY.stripHeading}
          </Typography>
        </Stack>

        <Typography
          data-testid="participants-summary-counts"
          sx={{
            typography: "code_sm",
            color: "text.tertiary",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {summaryParts}
        </Typography>

        {model.hasMultipleChannels &&
          model.channels.map((channel) => (
            <Chip
              key={channel}
              size="small"
              variant="outlined"
              data-testid={`participant-channel-chip-${channel}`}
              icon={<Iconify icon={getChannelIcon(channel)} width={13} />}
              label={formatChannelLabel(channel)}
            />
          ))}

        <Box sx={{ flex: 1 }} />

        <StatusBadge
          status={model.isLive ? "live" : "completed"}
          role={model.isLive ? "success" : "neutral"}
          label={
            model.isLive
              ? LIVE_PARTICIPANTS_COPY.liveStatusLabel
              : LIVE_PARTICIPANTS_COPY.endedStatusLabel
          }
          variant="dot"
          data-testid="participants-live-status"
        />

        <Tooltip
          arrow
          title={
            sequenceOpen
              ? LIVE_PARTICIPANTS_COPY.hideSequenceLabel
              : LIVE_PARTICIPANTS_COPY.showSequenceLabel
          }
        >
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            data-testid="participants-toggle-sequence"
            aria-expanded={sequenceOpen}
            aria-controls={sequencePanelId}
            onClick={() => setSequenceOpen((previous) => !previous)}
            startIcon={
              <Iconify
                icon={
                  sequenceOpen
                    ? "solar:alt-arrow-up-linear"
                    : "solar:diagram-down-linear"
                }
                width={14}
              />
            }
          >
            {sequenceOpen
              ? LIVE_PARTICIPANTS_COPY.hideSequenceLabel
              : LIVE_PARTICIPANTS_COPY.showSequenceLabel}
          </Button>
        </Tooltip>
      </Stack>

      {isCompact ? (
        <Stack
          direction="row"
          alignItems="center"
          spacing={0.75}
          flexWrap="wrap"
          useFlexGap
          sx={{ px: 2, pb: 1 }}
        >
          {agentNodes.map((node) => (
            <CompactParticipantPill
              key={node.id}
              node={node}
              selected={selectedParticipantId === node.id}
              interactive={interactive}
              onSelect={onSelectParticipant}
            />
          ))}
        </Stack>
      ) : (
        <Box sx={{ px: 2, pb: 1.25, overflowX: "auto" }}>
          <HandoffArcsSvg
            nodes={model.nodes}
            handoffs={model.handoffs}
            callerActive={callerSpoke}
          />
          <Box
            sx={{
              display: "grid",
              gridTemplateColumns: `repeat(${model.nodes.length}, ${NODE_COLUMN_WIDTH}px)`,
              width: model.nodes.length * NODE_COLUMN_WIDTH,
              mx: "auto",
              alignItems: "start",
            }}
          >
            {model.nodes.map((node) => (
              <ParticipantGraphNode
                key={node.id}
                node={node}
                selected={selectedParticipantId === node.id}
                interactive={interactive}
                onSelect={onSelectParticipant}
                prefersReducedMotion={prefersReducedMotion}
              />
            ))}
          </Box>
        </Box>
      )}

      <Collapse in={sequenceOpen} timeout={prefersReducedMotion ? 0 : "auto"}>
        <Box
          id={sequencePanelId}
          data-testid="live-participants-sequence-panel"
          sx={{
            px: 2,
            py: 1.5,
            borderTop: "1px solid",
            borderColor: "divider",
            bgcolor: "background.paper",
          }}
        >
          {liveSequence ? (
            <SequenceDiagram
              seq={liveSequence}
              selected={selectedStep}
              onSelect={setSelectedStep}
              onShowInTranscript={
                onJumpToTurn ? handleShowInTranscript : undefined
              }
            />
          ) : (
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {LIVE_PARTICIPANTS_COPY.sequenceEmptyNotice}
            </Typography>
          )}
        </Box>
      </Collapse>
    </Box>
  );
}

LiveParticipantsStrip.propTypes = {
  run: PropTypes.object,
  trial: PropTypes.object,
  evidence: PropTypes.object,
  isLive: PropTypes.bool,
  participants: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string,
      name: PropTypes.string,
      role: PropTypes.string,
      channel: PropTypes.string,
    }),
  ),
  variant: PropTypes.oneOf(Object.values(LIVE_PARTICIPANT_STRIP_VARIANT)),
  selectedParticipantId: PropTypes.string,
  onSelectParticipant: PropTypes.func,
  onJumpToTurn: PropTypes.func,
  defaultSequenceOpen: PropTypes.bool,
};
