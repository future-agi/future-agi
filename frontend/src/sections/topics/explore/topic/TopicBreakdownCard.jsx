import React, { Suspense, lazy, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  ButtonBase,
  Chip,
  Skeleton,
  Stack,
  ToggleButton,
  ToggleButtonGroup,
  Tooltip,
  Typography,
} from "@mui/material";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { useTopicConcentration } from "../api/topicApi";
import { metric } from "../exploreModel";
import { panel, titleStyle } from "../TopicAttention";

// The attribute picker reads the span catalog: loaded only when a card
// draws.
const LiveSplit = lazy(() => import("../live/LiveSplit"));

// The topic page's Breakdown: one card with a tab for each way the server
// breaks the topic down. "Which groups" draws up to three attributes as bar
// charts, each with its own attribute picker (the same picker as Split by);
// "What users did" sets the four behaviour signals against the project's
// average; the other lens ("Falls short" on a request topic, "Requests" on
// a falls-short one) shows the linked topics, each opening its own page.

const row = {
  direction: "row",
  alignItems: "center",
  gap: 1,
  flexWrap: "wrap",
};
const section = { ...panel, p: 2 };
const inner = { minWidth: 0, fontVariantNumeric: "tabular-nums" };
const subtitle = { typography: "s1", color: "text.secondary" };
const swatch = { width: 10, height: 6, borderRadius: "2px" };

// The behaviour signals the server reads in every session, and how far
// over the project's rate counts as a lift (5 points, the server's rule).
export const SIGNALS = {
  reasked: "Re-asked",
  corrected: "Corrected the agent",
  left_mid: "Left mid-conversation",
  asked_human: "Asked for a human",
};
// What each signal says a user did, for a sentence ("38% of users asked
// again").
export const SIGNAL_VERBS = {
  reasked: "asked again",
  corrected: "corrected the agent",
  left_mid: "left mid-conversation",
  asked_human: "asked for a human",
};
export const SIGNAL_LIFT = 0.05;
// The design's label column on the small bar charts.
const LABEL_WIDTH = 96;
const MAX_BARS = 12;

/**
 * The signal that lifts most over the project's average, as `{key, rate,
 * gap}`, or null when none is 5 points or more over it.
 */
export function topSignal(signals) {
  let best = null;
  Object.keys(SIGNALS).forEach((key) => {
    const item = signals?.[key];
    if (!Number.isFinite(item?.rate) || !Number.isFinite(item?.project_rate))
      return;
    const gap = item.rate - item.project_rate;
    if (gap < SIGNAL_LIFT - 1e-9) return;
    if (!best || gap > best.gap) best = { key, rate: item.rate, gap };
  });
  return best;
}

// A thin 0-100% bar for a share.
function ShareBar({ value, color = "primary.main" }) {
  return (
    <Box
      aria-hidden="true"
      sx={{
        flex: 1,
        minWidth: 40,
        height: 6,
        borderRadius: "3px",
        bgcolor: "action.hover",
        overflow: "hidden",
      }}
    >
      <Box
        sx={{
          width: `${Math.max(0, Math.min(1, value || 0)) * 100}%`,
          height: "100%",
          bgcolor: color,
        }}
      />
    </Box>
  );
}
ShareBar.propTypes = { value: PropTypes.number, color: PropTypes.string };

/**
 * One bar of a small bar chart: the value's name, its bar and its figure.
 * A row that opens something is a button; Other and Not set never are.
 */
function BarRow({ label, value, max, text, tip, worse, muted, onOpen }) {
  const width = max > 0 ? Math.max(0.02, Math.min(1, (value || 0) / max)) : 0;
  const body = (
    <>
      <Typography
        component="span"
        variant="s1"
        noWrap
        sx={{ width: LABEL_WIDTH, flexShrink: 0, textAlign: "left" }}
      >
        {label}
      </Typography>
      <Box
        component="span"
        aria-hidden="true"
        sx={{
          flex: 1,
          minWidth: 40,
          height: 10,
          borderRadius: "3px",
          bgcolor: "action.hover",
          overflow: "hidden",
          display: "flex",
        }}
      >
        <Box
          component="span"
          sx={{
            width: `${width * 100}%`,
            height: "100%",
            bgcolor: worse
              ? "error.main"
              : muted
                ? "text.disabled"
                : "status.neutral.border",
          }}
        />
      </Box>
      <Typography
        component="span"
        variant="s1"
        color={worse ? "error.main" : "text.primary"}
        sx={{
          minWidth: 44,
          textAlign: "right",
          fontWeight: worse ? 600 : 400,
        }}
      >
        {text}
      </Typography>
    </>
  );
  const layout = {
    display: "flex",
    alignItems: "center",
    gap: 1,
    width: "100%",
    minWidth: 0,
    py: 0.25,
    px: 0.5,
    borderRadius: "4px",
  };
  return (
    <Tooltip title={tip} arrow describeChild placement="top-start">
      {onOpen ? (
        <ButtonBase
          onClick={onOpen}
          sx={{
            ...layout,
            "&:hover,&.Mui-focusVisible": { bgcolor: "action.hover" },
          }}
        >
          {body}
        </ButtonBase>
      ) : (
        <Box sx={layout}>{body}</Box>
      )}
    </Tooltip>
  );
}
BarRow.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.number,
  max: PropTypes.number,
  text: PropTypes.string.isRequired,
  tip: PropTypes.string,
  worse: PropTypes.bool,
  muted: PropTypes.bool,
  onOpen: PropTypes.func,
};

// The card's answer, top right: "v2.4 61% vs 88%", the worse part in red,
// else "No clear gap".
function Answer({ group, unit, units }) {
  const incidence = group.kind === "incidence";
  const worst = group.worst;
  if (worst && Number.isFinite(worst.value)) {
    const value = metric(worst.value, incidence ? "pct" : unit);
    const rest = Number.isFinite(worst.rest)
      ? metric(worst.rest, incidence ? "pct" : unit)
      : null;
    const ratio =
      incidence && worst.rest > 0
        ? ` (${(worst.value / worst.rest).toFixed(1)}x)`
        : "";
    const tip = incidence
      ? `${worst.label}: ${value} hit this, against ${rest} for the rest${ratio}`
      : `${worst.label}: ${value}${rest ? ` against ${rest} for the rest` : ""} · ${formatCount(worst.sessions)} ${units}`;
    return (
      <Tooltip title={tip} arrow describeChild>
        <Typography
          variant="s1"
          data-testid="group-answer"
          sx={{ whiteSpace: "nowrap" }}
        >
          <Box component="span" sx={{ color: "error.main", fontWeight: 600 }}>
            {worst.label} {value}
          </Box>
          {rest ? ` vs ${rest}` : ""}
        </Typography>
      </Tooltip>
    );
  }
  if (group.folded || !group.values?.length) return null;
  return (
    <Tooltip title="No value is clearly worse." arrow describeChild>
      <Typography
        variant="s1"
        color="text.secondary"
        data-testid="group-answer"
        sx={{ whiteSpace: "nowrap" }}
      >
        No clear gap
      </Typography>
    </Tooltip>
  );
}
Answer.propTypes = {
  group: PropTypes.object.isRequired,
  unit: PropTypes.string,
  units: PropTypes.string,
};

// The bars of one card. A measure card draws each value's measure (a rate
// on a 0-100% axis); an incidence card the share of each value's sessions
// that hit this, against all the other values together.
function GroupBars({ group, unit, units, onOpenValue }) {
  const incidence = group.kind === "incidence";
  const shown = (group.values ?? []).slice(0, MAX_BARS);
  const format = incidence ? "pct" : unit;
  const max =
    !incidence && unit === "pct"
      ? 1
      : Math.max(0, ...shown.map((item) => item.value || 0));
  const name = group.property?.label || group.property?.key || "";
  return (
    <Stack gap={0.25} sx={inner}>
      {shown.map((item, i) => {
        const special = Boolean(item.is_other || item.is_unset);
        const value = Number.isFinite(item.value) ? item.value : 0;
        const tip = incidence
          ? `${name} ${item.label}: ${formatCount(item.sessions)}${Number.isFinite(item.all) ? ` of ${formatCount(item.all)}` : ""} ${units} hit this${Number.isFinite(item.rest) ? ` · ${metric(item.value, "pct")} vs ${metric(item.rest, "pct")} for the rest` : ""}${special ? " · many small values folded together" : ""}`
          : `${name} ${item.label} · ${metric(item.value, unit)} · ${formatCount(item.sessions)} ${units}${special ? ". Many small values folded together, never called out." : onOpenValue ? ". Click to open them." : ""}`;
        return (
          <BarRow
            key={item.v ?? `${item.label}-${i}`}
            label={item.label}
            value={value}
            max={max}
            text={metric(item.value, format)}
            tip={tip}
            worse={Boolean(item.worse) && !special}
            muted={special}
            onOpen={
              onOpenValue && !special
                ? () => onOpenValue(group.property, item)
                : undefined
            }
          />
        );
      })}
    </Stack>
  );
}
GroupBars.propTypes = {
  group: PropTypes.object.isRequired,
  unit: PropTypes.string,
  units: PropTypes.string,
  onOpenValue: PropTypes.func,
};

// "Differs per topic · use Split by": an attribute with a different top
// values in every topic can't be compared across the project here.
function FoldedNote({ label }) {
  return (
    <Tooltip
      arrow
      describeChild
      title={`${label} has a different top 10 in every topic, so its values cannot be compared across the project here. Pick it in Split by on the overview to see it topic by topic.`}
    >
      <Typography variant="s1" color="text.secondary">
        Differs per topic · use Split by
      </Typography>
    </Tooltip>
  );
}
FoldedNote.propTypes = { label: PropTypes.string };

/**
 * One "Which groups" card: an attribute picker, the answer and the bars.
 * Picking another attribute reads that card from the server (E10b) and
 * draws it in place, of the same kind.
 */
export function GroupCard({
  group,
  unit,
  units,
  scope,
  projectId,
  topicId,
  onOpenValue,
}) {
  const [picked, setPicked] = useState(null);
  const incidence = group.kind === "incidence";
  const read = useTopicConcentration(projectId, topicId, {
    property: picked,
    kind: group.kind || "measure",
    start: scope?.start,
    end: scope?.end,
    filters: scope?.filters,
    measure: scope?.measure,
  });
  const shown = picked && read?.data ? read.data : picked ? null : group;
  const property = picked || group.property;
  const label = property?.label || property?.key || "";
  const name = (
    <Typography component="h4" sx={titleStyle}>
      {label}
    </Typography>
  );
  return (
    <Stack sx={inner} gap={1} role="group" aria-label={label}>
      <Stack {...row} flexWrap="nowrap">
        {scope ? (
          <Suspense fallback={name}>
            <LiveSplit
              scope={scope}
              value={property}
              prefix=""
              clearable={false}
              allowNone={false}
              onSelect={(next) => next && setPicked(next)}
            />
          </Suspense>
        ) : (
          name
        )}
        <Box sx={{ flex: 1 }} />
        {shown && <Answer group={shown} unit={unit} units={units} />}
      </Stack>
      {incidence && (
        <Box sx={subtitle}>
          Share of each value’s {units} that hit this, by group
        </Box>
      )}
      {picked && read?.isError ? (
        <Typography variant="s1" color="text.secondary">
          Could not read {label}.
        </Typography>
      ) : !shown ? (
        <Skeleton variant="rounded" height={96} />
      ) : shown.folded ? (
        <FoldedNote label={label} />
      ) : shown.values?.length ? (
        <GroupBars
          group={{ ...shown, property }}
          unit={unit}
          units={units}
          onOpenValue={onOpenValue}
        />
      ) : (
        <Typography variant="s1" color="text.secondary">
          {shown.note || `No values of ${label} on these ${units}`}
        </Typography>
      )}
      {shown?.note && shown.values?.length > 0 && (
        <Box sx={subtitle}>{shown.note}</Box>
      )}
    </Stack>
  );
}
GroupCard.propTypes = {
  group: PropTypes.object.isRequired,
  unit: PropTypes.string,
  units: PropTypes.string,
  // {project_id, lens, start, end, filters, measure}: the picker's reads
  // and the picked card's.
  scope: PropTypes.object,
  projectId: PropTypes.string,
  topicId: PropTypes.string,
  // Opens the sessions of one value: (property, value).
  onOpenValue: PropTypes.func,
};

// The design's tooltip on What users did: nobody was asked, and what red
// means.
export function didTip(units, silent) {
  const one = units.endsWith("s") ? units.slice(0, -1) : units;
  return `Read from behaviour in every ${one}. Nobody was asked. Red = 5 points or more above the project average.${silent ? " Silent failure: no errors were logged, so only behaviour shows this problem." : ""}`;
}

// "Re-asked 16% +7": each behaviour signal in this topic against every
// session in scope, the gap red at 5 points or more above the average.
function SignalsGrid({ signals, units }) {
  return (
    <Box
      sx={{
        display: "grid",
        gridTemplateColumns: "repeat(auto-fit,minmax(min(100%,200px),1fr))",
        gap: 1.5,
      }}
    >
      {Object.entries(SIGNALS)
        .filter(([key]) => Number.isFinite(signals[key]?.rate))
        .map(([key, label]) => {
          const { rate, project_rate: usual } = signals[key];
          const gap = Number.isFinite(usual) ? rate - usual : null;
          const points = gap == null ? null : Math.round(Math.abs(gap) * 100);
          const lifted = gap != null && gap >= SIGNAL_LIFT - 1e-9;
          const tip =
            points == null
              ? null
              : points === 0
                ? `Same as the project average (${metric(usual, "pct")})`
                : `${points} ${points === 1 ? "point" : "points"} ${gap > 0 ? "above" : "below"} the project average (${metric(usual, "pct")})`;
          return (
            <Stack key={key} sx={inner} gap={0.75}>
              <Box sx={subtitle}>{label}</Box>
              <Stack direction="row" alignItems="center" gap={0.75}>
                <Typography variant="m1" sx={{ fontWeight: 600 }}>
                  {metric(rate, "pct")}
                </Typography>
                {points != null && (
                  <Tooltip title={tip} arrow describeChild>
                    <Chip
                      size="small"
                      label={
                        points === 0 ? "±0" : `${gap > 0 ? "+" : "−"}${points}`
                      }
                      color={lifted ? "error" : "default"}
                      sx={{ fontVariantNumeric: "tabular-nums" }}
                    />
                  </Tooltip>
                )}
              </Stack>
              <Stack {...row} flexWrap="nowrap">
                <Box sx={{ ...subtitle, width: 76 }}>This topic</Box>
                <ShareBar
                  value={rate}
                  color={lifted ? "error.main" : "primary.main"}
                />
                <Box sx={subtitle}>{metric(rate, "pct")}</Box>
              </Stack>
              {Number.isFinite(usual) && (
                <Stack {...row} flexWrap="nowrap">
                  <Box sx={{ ...subtitle, width: 76 }}>Average</Box>
                  <ShareBar value={usual} color="text.disabled" />
                  <Box sx={subtitle}>{metric(usual, "pct")}</Box>
                </Stack>
              )}
            </Stack>
          );
        })}
    </Box>
  );
}
SignalsGrid.propTypes = {
  signals: PropTypes.object.isRequired,
  units: PropTypes.string,
};

// The other lens inside this topic: the share of its sessions in each,
// marked where it is far over that topic's usual share. Each row opens
// that topic's page.
function CrossLens({ items, lens, units, onOpenTopic }) {
  const high = items.find((item) => item.high);
  return (
    <Stack gap={0.5} sx={inner}>
      <Box sx={subtitle}>
        {high
          ? `${high.name} shows up far more here than across the project.`
          : "Nothing here is far above its usual share."}
      </Box>
      {items.map((item) => {
        const ratio =
          item.usual_share > 0
            ? ` · ${(item.share / item.usual_share).toFixed(1)}x its share across all ${units}`
            : "";
        const tip = `${item.name} · ${formatCount(item.sessions)} ${units} (${metric(item.share, "pct")})${ratio}. Click to open it.`;
        // On a request topic a far-over failure is bad news (red); on a
        // falls-short topic a far-over request is only where it happens.
        const color = item.high
          ? lens === "want"
            ? "error.main"
            : "primary.main"
          : "status.neutral.border";
        return (
          <Tooltip key={item.topic_id} title={tip} arrow describeChild>
            <ButtonBase
              onClick={() => onOpenTopic?.(item)}
              disabled={!onOpenTopic}
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 1,
                py: 0.5,
                px: 0.5,
                borderRadius: "4px",
                textAlign: "left",
                "&:hover,&.Mui-focusVisible": { bgcolor: "action.hover" },
              }}
            >
              <Typography
                component="span"
                variant="s1"
                noWrap
                sx={{ flex: "0 1 40%", minWidth: 0 }}
              >
                {item.name}
              </Typography>
              <ShareBar value={item.share} color={color} />
              <Typography
                component="span"
                variant="s1"
                color={item.high && lens === "want" ? "error.main" : undefined}
                sx={{ minWidth: 40, textAlign: "right" }}
              >
                {metric(item.share, "pct")}
              </Typography>
            </ButtonBase>
          </Tooltip>
        );
      })}
    </Stack>
  );
}
CrossLens.propTypes = {
  items: PropTypes.array.isRequired,
  lens: PropTypes.string,
  units: PropTypes.string,
  onOpenTopic: PropTypes.func,
};

/**
 * One Breakdown card with a tab for each way the server breaks the topic
 * down: Which groups, What users did, and the other lens (Falls short on a
 * request topic, Requests on a falls-short one). A silent failure opens on
 * what users did.
 */
export default function Breakdown({
  data,
  lens,
  unit,
  measureLabel,
  silent,
  scope,
  projectId,
  topicId,
  onOpenValue,
  onOpenTopic,
}) {
  const units = data.unit_label?.many || "sessions";
  const groups = Array.isArray(data.concentration) ? data.concentration : [];
  const signals =
    data.signals && typeof data.signals === "object" ? data.signals : {};
  const cross = Array.isArray(data.cross_lens) ? data.cross_lens : [];
  const hasSignals = Object.keys(SIGNALS).some((key) =>
    Number.isFinite(signals[key]?.rate),
  );
  const tabs = [
    groups.length > 0 && { id: "groups", label: "Which groups" },
    hasSignals && { id: "did", label: "What users did" },
    cross.length > 0 && {
      id: "cross",
      label: lens === "want" ? "Falls short" : "Requests",
    },
  ].filter(Boolean);
  const [picked, setPicked] = useState(null);
  if (!tabs.length) return null;
  const first =
    silent && tabs.some((tab) => tab.id === "did") ? "did" : tabs[0].id;
  const current = tabs.some((tab) => tab.id === picked) ? picked : first;
  const tip =
    current === "did"
      ? didTip(units, silent)
      : current === "cross"
        ? "Share of this topic. Click a row to open it."
        : `The attributes that explain the most. Red = clearly worse than the rest, on 30 or more ${units}. Any attribute can be picked from the dropdowns.`;
  return (
    <Stack gap={1.5} sx={section} component="section" aria-label="Breakdown">
      <Stack {...row}>
        <Tooltip title={tip} arrow describeChild>
          <Typography component="h3" sx={titleStyle}>
            Breakdown
          </Typography>
        </Tooltip>
        {tabs.length > 1 && (
          <ToggleButtonGroup
            exclusive
            size="small"
            value={current}
            aria-label="Break the topic down by"
            onChange={(_, next) => next && setPicked(next)}
          >
            {tabs.map((tab) => (
              <ToggleButton key={tab.id} value={tab.id}>
                {tab.label}
              </ToggleButton>
            ))}
          </ToggleButtonGroup>
        )}
        <Box sx={{ flex: 1 }} />
        {current === "groups" && measureLabel && (
          <Box sx={subtitle}>{measureLabel}</Box>
        )}
        {current === "did" && (
          <Stack direction="row" gap={1.5} sx={subtitle} aria-hidden="true">
            <Stack direction="row" alignItems="center" gap={0.5}>
              <Box sx={{ ...swatch, bgcolor: "primary.main" }} />
              Topic
            </Stack>
            <Stack direction="row" alignItems="center" gap={0.5}>
              <Box sx={{ ...swatch, bgcolor: "text.disabled" }} />
              Average
            </Stack>
          </Stack>
        )}
      </Stack>
      {current === "groups" && (
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: "repeat(auto-fit,minmax(min(100%,260px),1fr))",
            gap: 2,
          }}
        >
          {groups.map((group) => (
            <GroupCard
              key={group.property.key}
              group={group}
              unit={unit}
              units={units}
              scope={scope}
              projectId={projectId}
              topicId={topicId}
              onOpenValue={onOpenValue}
            />
          ))}
        </Box>
      )}
      {current === "did" && <SignalsGrid signals={signals} units={units} />}
      {current === "cross" && (
        <CrossLens
          items={cross}
          lens={lens}
          units={units}
          onOpenTopic={onOpenTopic}
        />
      )}
    </Stack>
  );
}
Breakdown.propTypes = {
  data: PropTypes.object.isRequired,
  lens: PropTypes.string,
  unit: PropTypes.string,
  measureLabel: PropTypes.string,
  silent: PropTypes.bool,
  scope: PropTypes.object,
  projectId: PropTypes.string,
  topicId: PropTypes.string,
  onOpenValue: PropTypes.func,
  onOpenTopic: PropTypes.func,
};
