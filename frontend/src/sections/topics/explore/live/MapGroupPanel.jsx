import React, { useMemo } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  ButtonBase,
  Chip,
  IconButton,
  Skeleton,
  Stack,
  Tooltip,
  Typography,
  useTheme,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import OutcomeBar from "../OutcomeBars";
import { Delta, QuietChange } from "../TopicAttention";
import { errorMessage } from "../api/configApi";
import { shownChange } from "./liveModel";
import { formatDay, quietShare } from "./mapLayers";
import { OUTCOME_KEYS, mapColors } from "./mapScale";
import { explainTarget, useMapExplain } from "./mapExplainApi";
import {
  attrValueName,
  badShare,
  factText,
  failText,
  groupChip,
  memberText,
  overallShare,
  partFact,
  pct,
  shareOfAll,
  sizeChange,
  standingRows,
  summarizeDots,
  worseGrowth,
} from "./mapPanelModel";

// The map's panel for one group, one failing part or a selection: what it
// is, how big and how it ended (from the map itself), then what the map's
// explain read finds in it: the words that set it apart, what stands out,
// typical members and edge cases, the nearest groups and the paired
// grouping. Its actions sit in its footer.

const WRAP = { overflowWrap: "anywhere", minWidth: 0 };
const CLAMP = (lines) => ({
  display: "-webkit-box",
  WebkitLineClamp: lines,
  WebkitBoxOrient: "vertical",
  overflow: "hidden",
  overflowWrap: "anywhere",
});
const ROW = {
  display: "flex",
  alignItems: "center",
  gap: 1,
  minHeight: 28,
  px: 0.5,
  mx: -0.5,
  borderRadius: 0.5,
  width: "calc(100% + 8px)",
  justifyContent: "flex-start",
  textAlign: "left",
  fontFamily: "inherit",
  "&:hover, &:focus-visible": { bgcolor: "action.hover" },
};
const DOT = { width: 8, height: 8, borderRadius: "50%", flexShrink: 0 };
const CHIP_TONE = {
  Suggested: "discovery",
  Sorting: "discovery",
  New: "discovery",
  "No tool": "warning",
};

function Section({ title, tip, children }) {
  return (
    <Stack spacing={0.75}>
      <Tooltip title={tip ?? ""} placement="top-start" describeChild>
        <Typography variant="m3" component="h4" sx={{ fontWeight: 600 }}>
          {title}
        </Typography>
      </Tooltip>
      {children}
    </Stack>
  );
}

Section.propTypes = {
  title: PropTypes.string.isRequired,
  tip: PropTypes.string,
  children: PropTypes.node,
};

function GroupChip({ label }) {
  const tone = CHIP_TONE[label] ?? "neutral";
  return (
    <Chip
      size="small"
      variant="outlined"
      label={label}
      sx={{
        flexShrink: 0,
        color: `status.${tone}.fg`,
        borderColor: `status.${tone}.border`,
      }}
    />
  );
}

GroupChip.propTypes = { label: PropTypes.string.isRequired };

/** A value that stands out: its share here and across the whole map, and
 * how much more often it fails when it does. */
function AttrRow({ row, overall, color }) {
  const name = attrValueName(row);
  const key = row.label ?? row.key;
  const flat = Math.abs(row.share - overall) < 0.05;
  const fails = row.kind === "fails";
  const tip = factText(row, overall) + (fails ? `. ${failText(row)}` : "");
  const bar = (share, fill) => (
    <Box sx={{ height: 3, borderRadius: 1, bgcolor: "action.hover" }}>
      <Box
        sx={{
          height: "100%",
          width: `${Math.min(100, share * 100)}%`,
          borderRadius: 1,
          bgcolor: fill,
        }}
      />
    </Box>
  );
  return (
    <Tooltip title={tip} placement="left" describeChild>
      <Box sx={{ py: 0.25 }}>
        <Box
          sx={{
            display: "grid",
            gridTemplateColumns: "minmax(0,1fr) 52px 70px",
            alignItems: "center",
            gap: 1,
            minHeight: 30,
          }}
        >
          <Box sx={{ minWidth: 0 }}>
            <Typography variant="s1" noWrap component="div">
              {name}
            </Typography>
            {!name.toLowerCase().startsWith(String(key).toLowerCase()) && (
              <Typography
                variant="s3"
                color="text.secondary"
                noWrap
                component="div"
              >
                {key}
              </Typography>
            )}
          </Box>
          {!flat && (
            <Stack spacing="3px">
              {bar(row.share, color)}
              {bar(overall, "text.disabled")}
            </Stack>
          )}
          {!flat && (
            <Stack alignItems="flex-end">
              <Typography variant="s3">{pct(row.share)} here</Typography>
              <Typography variant="s3" color="text.secondary">
                {pct(overall)} overall
              </Typography>
            </Stack>
          )}
        </Box>
        {fails && (
          <Stack direction="row" alignItems="center" gap={0.75}>
            <Box
              sx={{
                ...DOT,
                width: 6,
                height: 6,
                bgcolor: "status.danger.solid",
              }}
            />
            <Typography variant="s3" color="text.secondary">
              {failText(row)}
            </Typography>
          </Stack>
        )}
      </Box>
    </Tooltip>
  );
}

AttrRow.propTypes = {
  row: PropTypes.object.isRequired,
  overall: PropTypes.number.isRequired,
  color: PropTypes.string.isRequired,
};

/** A typical member or an edge case: hovering marks its dot on the map,
 * clicking reads it. */
function Member({ item, why, color, words, readable, onPin, onRead }) {
  const outcome = words[item.outcome] ?? "";
  const parts = [item.summary, outcome, item.day_label].filter(Boolean);
  const tip = parts.join(" · ") + (readable ? " · click to read it" : "");
  const body = (
    <>
      <Box sx={{ ...DOT, width: 6, height: 6, mt: 0.75, bgcolor: color }} />
      <Stack sx={{ minWidth: 0 }}>
        <Typography variant="s1" sx={CLAMP(3)}>
          {memberText(item.summary)}
        </Typography>
        {why && (
          <Typography variant="s3" color="text.secondary">
            {why}
          </Typography>
        )}
      </Stack>
    </>
  );
  const sx = { ...ROW, alignItems: "flex-start", py: 0.5 };
  return (
    <Tooltip title={tip} placement="left" describeChild>
      {readable ? (
        <ButtonBase
          sx={sx}
          onClick={() => onRead(item.unit_id)}
          onMouseEnter={() => onPin(item.unit_id)}
          onMouseLeave={() => onPin(null)}
          onFocus={() => onPin(item.unit_id)}
          onBlur={() => onPin(null)}
        >
          {body}
        </ButtonBase>
      ) : (
        <Box sx={{ ...sx, "&:hover": undefined }}>{body}</Box>
      )}
    </Tooltip>
  );
}

Member.propTypes = {
  item: PropTypes.object.isRequired,
  why: PropTypes.string,
  color: PropTypes.string,
  words: PropTypes.object.isRequired,
  readable: PropTypes.bool,
  onPin: PropTypes.func.isRequired,
  onRead: PropTypes.func.isRequired,
};

/** The paired grouping: what the AI did in these units, or what these
 * users wanted. Clicking one switches grouping and opens it. */
function Links({ links, pair, unit, onLens }) {
  const did = pair === "did";
  return (
    <Section
      title={did ? "What the AI did" : "What these users wanted"}
      tip={
        did
          ? `The agent’s own steps in these ${unit}`
          : "What these users came to do, as a share of this group"
      }
    >
      <Box>
        {links.slice(0, 3).map((link) => (
          <ButtonBase
            key={link.cluster_id}
            sx={ROW}
            disabled={!onLens}
            onClick={() => onLens(link.lens || pair, link.cluster_id)}
          >
            <Typography variant="s1" noWrap sx={{ flex: 1, minWidth: 0 }}>
              {link.name}
            </Typography>
            <Box
              sx={{
                width: 48,
                flexShrink: 0,
                height: 3,
                borderRadius: 1,
                bgcolor: "action.hover",
              }}
            >
              <Box
                sx={{
                  width: pct(link.share),
                  height: "100%",
                  borderRadius: 1,
                  bgcolor: "text.disabled",
                }}
              />
            </Box>
            <Typography
              variant="s3"
              color="text.secondary"
              sx={{ minWidth: 30, textAlign: "right" }}
            >
              {pct(link.share)}
            </Typography>
          </ButtonBase>
        ))}
      </Box>
    </Section>
  );
}

Links.propTypes = {
  links: PropTypes.array.isRequired,
  pair: PropTypes.string.isRequired,
  unit: PropTypes.string.isRequired,
  // Switches grouping; without it the rows only read.
  onLens: PropTypes.func,
};

/** A failing part of the group: its name and size, what sets it apart, how
 * often it fails and since when, with Explain and Select it. */
function FailingPart({ lobe, sessions, days, unit, onExplain, onSelect }) {
  const mix = lobe.outcome_mix ?? {};
  const size = lobe.size ?? 0;
  const failed =
    ((mix.unresolved ?? 0) + (mix.escalated ?? 0)) / Math.max(1, size);
  const top = partFact(lobe);
  let line = `${pct(failed)} failed`;
  // The first unit's own date on the part's first day (the map's day runs
  // from the read's hour, so it can hold the evening before).
  if (lobe.since_day > 0 && days[lobe.since_day])
    line += ` · since ${formatDay(lobe.since_date ?? days[lobe.since_day])}`;
  if (lobe.whole)
    line += ` · ${formatCount(size)} of ${formatCount(sessions)} ${unit}`;
  const name = lobe.whole
    ? `${pct(lobe.whole_share ?? 0)} ${lobe.name}`
    : lobe.name;
  return (
    <Section title={lobe.whole ? "Almost all of this group" : "Failing part"}>
      <Stack
        spacing={0.5}
        sx={{
          py: 1,
          pl: 1.25,
          pr: 1,
          borderLeft: "2px solid",
          borderColor: "status.danger.solid",
          bgcolor: "status.danger.bg",
          borderRadius: "0 4px 4px 0",
        }}
      >
        <Stack direction="row" gap={1} alignItems="flex-start">
          <Typography variant="s1" sx={{ ...WRAP, flex: 1, fontWeight: 500 }}>
            {name}
          </Typography>
          {!lobe.whole && (
            <Typography variant="s3" color="text.secondary">
              {formatCount(size)}
            </Typography>
          )}
        </Stack>
        {top && (
          <Typography variant="s3" color="text.secondary" sx={WRAP}>
            {factText(top, top.overall ?? 0)}
          </Typography>
        )}
        <Typography variant="s3" color="text.secondary">
          {line}
        </Typography>
        <Stack direction="row" justifyContent="flex-end" gap={0.5}>
          <Button size="small" color="inherit" onClick={onExplain}>
            Explain
          </Button>
          <Button size="small" color="inherit" onClick={onSelect}>
            Select it
          </Button>
        </Stack>
      </Stack>
    </Section>
  );
}

FailingPart.propTypes = {
  lobe: PropTypes.object.isRequired,
  sessions: PropTypes.number.isRequired,
  days: PropTypes.array.isRequired,
  unit: PropTypes.string.isRequired,
  onExplain: PropTypes.func.isRequired,
  onSelect: PropTypes.func.isRequired,
};

/** Rows that open another group: the nearest groups, or the groups a
 * selection spans. */
function GroupRow({
  swatch,
  name,
  tip,
  chip,
  chipTip,
  value,
  valueTip,
  onOpen,
}) {
  return (
    <ButtonBase sx={ROW} onClick={onOpen}>
      <Box sx={{ ...DOT, bgcolor: swatch }} />
      <Tooltip title={tip ?? ""} describeChild>
        <Typography variant="s1" noWrap sx={{ flex: 1, minWidth: 0 }}>
          {name}
        </Typography>
      </Tooltip>
      {chip && (
        <Tooltip title={chipTip ?? ""} describeChild>
          <Chip
            size="small"
            variant="outlined"
            label={chip}
            sx={{ maxWidth: 110 }}
          />
        </Tooltip>
      )}
      {value && (
        <Tooltip title={valueTip ?? ""} describeChild>
          <Typography variant="s3" color="text.secondary" noWrap>
            {value}
          </Typography>
        </Tooltip>
      )}
    </ButtonBase>
  );
}

GroupRow.propTypes = {
  swatch: PropTypes.string,
  name: PropTypes.string.isRequired,
  tip: PropTypes.string,
  chip: PropTypes.string,
  chipTip: PropTypes.string,
  value: PropTypes.string,
  valueTip: PropTypes.string,
  onOpen: PropTypes.func.isRequired,
};

const keywordTip = (kind, k) => {
  const where = {
    selection: "elsewhere",
    lobe: "in the rest of the group",
  }[kind];
  return `“${k.term}” in ${pct(k.here)} of summaries here vs ${pct(k.rest)} ${where ?? "in the nearest groups"}`;
};

/** The measure's change, called out only where the Topics table calls it out;
 * any other is grey, as it is there. */
function MeasureChange({ reading, measure, comparison }) {
  const { delta } = reading;
  if (!Number.isFinite(delta) || Math.abs(delta) < 1e-8) return null;
  if (!shownChange(reading, measure.unit))
    return <QuietChange reading={reading} unit={measure.unit} variant="s3" />;
  return (
    <Delta
      compact
      reading={reading}
      measure={measure}
      comparison={comparison}
    />
  );
}
MeasureChange.propTypes = {
  reading: PropTypes.object.isRequired,
  measure: PropTypes.object.isRequired,
  comparison: PropTypes.string,
};

export default function MapGroupPanel({
  kind,
  group = null,
  lobeId = null,
  points,
  mapPoints,
  groups,
  colorOf,
  meta,
  lens,
  projectId,
  layoutVersion = null,
  week = "this",
  reading = null,
  counted = null,
  onClose,
  onOpen,
  onExplainLobe = null,
  onSelect,
  onPin,
  onRead,
  onLens = null,
  footer = null,
}) {
  const theme = useTheme();
  const colors = mapColors(theme).outcome;
  const topic = group?.topic ?? null;
  const lobe =
    kind === "lobe" ? topic?.lobes?.find((l) => l.id === lobeId) : null;
  const firstLobe = kind === "cluster" ? topic?.lobes?.[0] ?? null : null;
  const ids = useMemo(() => points.map((p) => p.id), [points]);
  const target = useMemo(
    () =>
      explainTarget({
        clusterId: kind === "cluster" ? topic?.id : null,
        lobeId: kind === "lobe" ? lobeId : null,
        ids: kind === "selection" ? ids : null,
      }),
    [kind, topic, lobeId, ids],
  );
  const read = useMapExplain({
    projectId,
    lens,
    layoutVersion,
    target: week ? target : null,
    week: week ?? "this",
  });
  const explain = read.data ?? null;
  const unit = meta.unit_label?.many ?? "sessions";
  const words = {
    resolved: "Resolved",
    partial: "Partly",
    escalated: "Escalated",
    unresolved: "Unresolved",
    unclear: "Unclear",
    ...meta.outcome_labels,
  };
  const byId = useMemo(
    () => new Map(groups.map((g) => [g.topic.id, g])),
    [groups],
  );
  const drawn = useMemo(
    () => summarizeDots(points, (id) => byId.get(id)?.topic.name ?? ""),
    [points, byId],
  );
  // The numbers: the map's exact ones for a group or a failing part this
  // week, else what the dots stand for.
  let sessions = drawn.sessions;
  let mix = drawn.mix;
  let name = explain?.name || "";
  let definition = explain?.definition ?? "";
  let chip = null;
  if (kind === "cluster" && topic) {
    if (Number.isFinite(topic.size) && week === "this") {
      sessions = topic.size;
      mix = topic.outcomeMix ?? mix;
    }
    name = topic.name;
    chip = groupChip(topic);
  } else if (kind === "lobe" && lobe) {
    if (Number.isFinite(lobe.size) && week === "this") {
      sessions = lobe.size;
      mix = lobe.outcome_mix ?? mix;
    }
    name = lobe.name;
    definition = definition || `Failing part of ${topic.name}`;
  } else if (kind === "selection") {
    // A failing part selected whole reads the number its box shows.
    if (counted) {
      sessions = counted.size;
      mix = counted.mix ?? mix;
    }
    name = explain?.suggested_name || explain?.name || "Selection";
    definition = explain?.definition || "";
    chip = "Selection";
  }
  const bad = badShare(mix);
  // The bar's grey part: those whose end the reading could not tell.
  const told = OUTCOME_KEYS.reduce((sum, key) => sum + (mix[key] ?? 0), 0);
  const unclear = sessions > 0 ? Math.max(0, 1 - told / sessions) : 0;
  // What paints a group of What the AI did red, counted for this week.
  const quiet =
    kind === "cluster" && week === "this" ? quietShare(topic) : null;
  const measured =
    !topic?.basic &&
    Object.entries(mix).some(([k, n]) => k !== "unclear" && n > 0);
  const swatch = (id) => {
    const g = byId.get(id);
    return g ? colorOf(g) : theme.palette.text.disabled;
  };
  const overallOf = (row) => overallShare(mapPoints, row.key, row.v);
  const change = kind === "cluster" && topic ? sizeChange(topic) : null;
  const since =
    explain?.when?.label &&
    (kind === "lobe" || topic?.kind === "emerging" || topic?.flags?.new);
  const pair = lens === "want" ? "did" : "want";
  // The paired grouping's links come with the map itself, so they show at
  // once; the panel's own read only replaces them.
  const mapLinks =
    kind === "cluster"
      ? (topic?.links ?? [])
          .filter((l) => l.lens === pair && l.cluster_id !== "other")
          .slice(0, 3)
      : [];
  const links = kind === "selection" ? [] : explain?.links ?? mapLinks;
  const linksFirst = links.length > 0 && lens !== "want";
  const keywords = (explain?.keywords ?? []).slice(0, 2);
  const standing = standingRows(
    explain?.stands_out,
    overallOf,
    firstLobe?.top_attrs?.[0] ?? null,
  );
  const visibleIds = new Set(ids);
  const readable = (item) =>
    Boolean(item.unit_id) && visibleIds.has(item.unit_id);
  const failedTip = `${pct(bad)} failed (${(words.unresolved ?? "").toLowerCase()} or ${(words.escalated ?? "").toLowerCase()})`;
  const own = kind !== "selection" && topic ? colorOf(group) : null;
  const share =
    kind === "cluster" ? shareOfAll(topic, { lens, meta, sessions }) : null;
  const sizeTip =
    share == null ? "" : `${formatPercent(share)} of all ${unit} this week`;
  const loading = read.isLoading && Boolean(target) && Boolean(week);

  return (
    <Stack
      component="aside"
      aria-label="Cluster details"
      // Enter on the map leads here.
      tabIndex={-1}
      sx={{
        width: { xs: "100%", md: 300 },
        flexShrink: 0,
        minWidth: 0,
        m: { md: 1 },
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
        maxHeight: { md: "clamp(410px, 48vh, 540px)" },
      }}
    >
      <Stack spacing={0.25} sx={{ px: 1.5, pt: 1.5, pb: 1, flexShrink: 0 }}>
        <Stack direction="row" alignItems="flex-start" gap={0.75}>
          <Tooltip title={definition} placement="top-start" describeChild>
            <Typography variant="m1" component="h3" sx={{ ...WRAP, flex: 1 }}>
              {name}
            </Typography>
          </Tooltip>
          {chip && <GroupChip label={chip} />}
          <IconButton size="small" aria-label="Close cluster" onClick={onClose}>
            <Iconify icon="solar:close-linear" width={14} />
          </IconButton>
        </Stack>
        <Stack direction="row" alignItems="center" flexWrap="wrap" gap={0.75}>
          <Tooltip title={sizeTip} describeChild>
            <Typography variant="s3" color="text.secondary">
              <Box
                component="span"
                sx={{
                  typography: "s1",
                  fontWeight: 600,
                  color: "text.primary",
                }}
              >
                {formatCount(sessions)}
              </Box>{" "}
              {unit}
            </Typography>
          </Tooltip>
          {kind === "selection" && (
            <Typography variant="s3" color="text.secondary">
              · {formatCount(points.length)}{" "}
              {points.length === 1 ? "dot" : "dots"}
            </Typography>
          )}
          {reading && kind === "cluster" && (
            <>
              <Typography variant="s3" color="text.secondary">
                · {reading.text}
              </Typography>
              <MeasureChange
                reading={reading.reading}
                measure={reading.measure}
                comparison={reading.comparison}
              />
            </>
          )}
          {!reading && change?.dir === "new" && !chip && (
            <GroupChip label="New" />
          )}
          {!reading && change && change.dir !== "new" && (
            <Typography
              variant="s3"
              color={worseGrowth(topic, bad) ? "error.main" : "text.secondary"}
            >
              · {change.label} vs last week
              {meta.all_change ? `, ${meta.all_change}` : ""}
            </Typography>
          )}
          {since && (
            <Typography variant="s3" color="text.secondary">
              · {explain.when.label}
            </Typography>
          )}
          {quiet != null && (
            <Tooltip title="Failed, and no error was logged" describeChild>
              <Typography variant="s3" color="text.secondary">
                · {pct(quiet)} failed quietly
              </Typography>
            </Tooltip>
          )}
        </Stack>
      </Stack>
      <Stack
        spacing={2}
        sx={{
          px: 1.5,
          pt: 0.5,
          pb: 2,
          flex: "1 1 auto",
          minHeight: 0,
          overflowY: "auto",
          "& > *": { flexShrink: 0 },
        }}
      >
        {measured && (
          <Tooltip title={failedTip} describeChild>
            <Box>
              <OutcomeBar
                topic={{ name, outcomes: mix, sessions: sessions || 1 }}
                max={sessions || 1}
                labels={meta.outcome_labels ?? null}
                units={meta.unit_label ?? null}
              />
              {unclear >= 0.005 && (
                <Stack direction="row" alignItems="center" gap={0.75}>
                  <Box sx={{ ...DOT, bgcolor: colors.unclear }} />
                  <Typography variant="s3" color="text.secondary">
                    {words.unclear} {pct(unclear)}
                  </Typography>
                </Stack>
              )}
            </Box>
          </Tooltip>
        )}
        {linksFirst && (
          <Links links={links} pair="want" unit={unit} onLens={onLens} />
        )}
        {loading && (
          <Stack spacing={0.75} aria-label="Reading this group">
            <Skeleton variant="text" width="60%" />
            <Skeleton variant="rounded" height={48} />
            <Skeleton variant="text" width="80%" />
          </Stack>
        )}
        {read.isError && (
          <Stack direction="row" alignItems="center" gap={1}>
            <Typography variant="s1" color="text.secondary" sx={{ flex: 1 }}>
              {errorMessage(
                read.error,
                "This group couldn't be explained right now.",
              )}
            </Typography>
            <Button size="small" color="inherit" onClick={() => read.refetch()}>
              Retry
            </Button>
          </Stack>
        )}
        {keywords.length > 0 && (
          <Section
            title={kind === "selection" ? "In common" : "Sets it apart"}
            tip={
              kind === "selection"
                ? "Phrases common in the selected summaries and rare in the rest of the map"
                : "Phrases common in this group’s summaries and rare in its nearest groups"
            }
          >
            <Stack direction="row" flexWrap="wrap" gap={0.5}>
              {keywords.map((k) => (
                <Tooltip key={k.term} title={keywordTip(kind, k)} describeChild>
                  <Chip size="small" label={k.term} />
                </Tooltip>
              ))}
            </Stack>
          </Section>
        )}
        {standing.length > 0 && (
          <Section
            title="What stands out"
            tip="Top bar: share here. Bottom bar: share across the whole map. A red line means it also fails more often"
          >
            <Box>
              {standing.map((row) => (
                <AttrRow
                  key={`${row.key}:${row.v}`}
                  row={row}
                  overall={overallOf(row)}
                  color={own ?? theme.palette.text.secondary}
                />
              ))}
            </Box>
          </Section>
        )}
        {firstLobe && onExplainLobe && (
          <FailingPart
            lobe={firstLobe}
            sessions={sessions}
            days={meta.days ?? []}
            unit={unit}
            onExplain={() => onExplainLobe(firstLobe.id)}
            onSelect={() =>
              onSelect(
                points.filter((p) => p.lobeId === firstLobe.id),
                firstLobe,
              )
            }
          />
        )}
        {(explain?.typical ?? []).length > 0 && (
          <Section
            title="Typical"
            tip={`Nearest the centre. Click one to read the ${meta.unit_label?.one ?? "session"}`}
          >
            <Box>
              {explain.typical.slice(0, 3).map((item) => (
                <Member
                  key={`t:${item.unit_id}:${item.summary}`}
                  item={item}
                  color={colors[item.outcome]}
                  words={words}
                  readable={readable(item)}
                  onPin={onPin}
                  onRead={onRead}
                />
              ))}
            </Box>
          </Section>
        )}
        {(explain?.edge_cases ?? []).length > 0 && (
          <Section
            title="Edge cases"
            tip="Members unlike the rest of the group, and why each is odd"
          >
            <Box>
              {explain.edge_cases.slice(0, 2).map((item) => (
                <Member
                  key={`e:${item.unit_id}:${item.summary}`}
                  item={item}
                  why={
                    item.reason ||
                    (item.closer_to
                      ? `Sits nearer ${item.closer_to.name}`
                      : "Far from the centre")
                  }
                  color={colors[item.outcome]}
                  words={words}
                  readable={readable(item)}
                  onPin={onPin}
                  onRead={onRead}
                />
              ))}
            </Box>
          </Section>
        )}
        {kind !== "selection" && (explain?.neighbors ?? []).length > 0 && (
          <Section
            title={kind === "lobe" ? "Compared with" : "Nearest groups"}
            tip="Word: common there, rare here. Numbers: here vs there"
          >
            <Box>
              {explain.neighbors.slice(0, 3).map((n) => {
                const first = n.diff?.[0];
                return (
                  <GroupRow
                    key={n.cluster_id}
                    swatch={swatch(n.cluster_id)}
                    name={byId.get(n.cluster_id)?.topic.name ?? n.name}
                    tip={(n.diff ?? [])
                      .map((d) => `${d.label}: ${d.here} here vs ${d.there}`)
                      .join(" · ")}
                    chip={n.keywords?.[0]}
                    chipTip={`Common in ${n.name}, rare here`}
                    value={first ? `${first.here} vs ${first.there}` : null}
                    valueTip={first ? `${first.label}: here vs there` : null}
                    onOpen={() => onOpen(n.cluster_id)}
                  />
                );
              })}
            </Box>
          </Section>
        )}
        {links.length > 0 && !linksFirst && (
          <Links links={links} pair={pair} unit={unit} onLens={onLens} />
        )}
        {kind === "selection" && drawn.groups.length > 1 && (
          <Section title="Groups it spans">
            <Box>
              {drawn.groups.slice(0, 4).map((g) => (
                <GroupRow
                  key={g.id}
                  swatch={swatch(g.id)}
                  name={g.name}
                  value={pct(g.share)}
                  onOpen={() => onOpen(g.id)}
                />
              ))}
            </Box>
          </Section>
        )}
      </Stack>
      {footer && kind !== "selection" && (
        <Stack
          direction="row"
          alignItems="center"
          gap={0.5}
          sx={{
            px: 1.5,
            py: 1,
            borderTop: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          {footer(explain)}
        </Stack>
      )}
    </Stack>
  );
}

MapGroupPanel.propTypes = {
  // "cluster", "lobe" (a failing part of `group`) or "selection".
  kind: PropTypes.oneOf(["cluster", "lobe", "selection"]).isRequired,
  group: PropTypes.object,
  lobeId: PropTypes.string,
  // The dots it holds: the group's, the part's or the selected ones.
  points: PropTypes.array.isRequired,
  // Every dot drawn this week: "overall" in What stands out.
  mapPoints: PropTypes.array.isRequired,
  groups: PropTypes.array.isRequired,
  colorOf: PropTypes.func.isRequired,
  meta: PropTypes.object.isRequired,
  lens: PropTypes.string.isRequired,
  projectId: PropTypes.string,
  layoutVersion: PropTypes.string,
  // The week the explain read covers ("this", "last"), or null for none.
  week: PropTypes.string,
  // The topic's main measure this week: {text, reading, measure, comparison}.
  reading: PropTypes.object,
  // A selection that is still one failing part, whole: {size, mix}.
  counted: PropTypes.object,
  onClose: PropTypes.func.isRequired,
  onOpen: PropTypes.func.isRequired,
  // A failing part's Explain (a group's panel only).
  onExplainLobe: PropTypes.func,
  onSelect: PropTypes.func.isRequired,
  onPin: PropTypes.func.isRequired,
  onRead: PropTypes.func.isRequired,
  // Switches to the paired grouping and opens a group there.
  onLens: PropTypes.func,
  // The footer's actions, given the explain read: (explain) => node.
  footer: PropTypes.func,
};
