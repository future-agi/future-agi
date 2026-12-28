import React, { useMemo, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Chip,
  IconButton,
  ListItemIcon,
  Menu,
  MenuItem,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { NamePopover, PickMenu } from "./MapPanelActions";
import { explainTarget, useMapExplain } from "./mapExplainApi";
import { valueLabel } from "./mapScale";
import {
  attrValueName,
  badShare,
  factText,
  namedValue,
  overallShare,
  pct,
  selectionWhere,
  summarizeDots,
} from "./mapPanelModel";

// How much more common than on the whole map a value must be to show.
const STANDS_OUT = 0.05;

// A value that is a name and a version ("Agent 1.8", "Concierge 3.1",
// "Prompt v2.4") already says what it is.
const NAMED_VERSION = /^[A-Za-z][\w-]*\s+v?\d[\w.-]*$/;

// The chip's value, short: "Prompt v2.4" where the value's own label names
// its attribute, or "Agent 1.8" where the value itself does, else "Repo
// language Go".
function chipValue(row) {
  const label = valueLabel(row.key, row.v);
  if (row.v != null && label !== String(row.v)) return label;
  const name = attrValueName(row);
  return NAMED_VERSION.test(name) ? name : namedValue(row);
}

/**
 * The bar over the map while dots are selected: how many units they stand
 * for and how many failed, the value that stands out most, Name as topic,
 * Ask about these, and ⋯ with Add to topic, Explain in Insights and Open in
 * Sessions. × (or Esc) clears the selection.
 */
export default function MapSelectionBar({
  points,
  mapPoints,
  groups,
  handoffs,
  words,
  projectId,
  lens,
  layoutVersion = null,
  week = "this",
  counted = null,
  onClear,
}) {
  const [more, setMore] = useState(null);
  const [naming, setNaming] = useState(null);
  const [adding, setAdding] = useState(null);
  const drawn = useMemo(() => summarizeDots(points), [points]);
  // A failing part picked whole by its Select it reads the number its box
  // shows, not its dots' weights.
  const sum = counted
    ? {
        sessions: counted.size,
        bad: counted.mix ? badShare(counted.mix) : drawn.bad,
      }
    : drawn;
  // The same read as the selection's panel (one request for both): its
  // suggested name and the value that stands out most.
  const target = useMemo(
    () => explainTarget({ ids: points.map((p) => p.id) }),
    [points],
  );
  const read = useMapExplain({ projectId, lens, layoutVersion, target, week });
  const explain = read.data ?? null;
  // The chip names a value that is more common in the selection than on
  // the whole map (5 points or more), never one that is rarer here.
  const rows = explain?.stands_out ?? [];
  const commoner = (row) =>
    row.share - overallShare(mapPoints, row.key, row.v) >= STANDS_OUT;
  const top = rows.find(commoner) ?? null;
  const overall = top ? overallShare(mapPoints, top.key, top.v) : 0;
  // SPEC-v9-map §8: "312 sessions · mostly Refund status · 71% failed",
  // from the selection's own read: the group holding most of it (Other
  // too), else how many groups it spans (mapdata.js summarizeRaw).
  const spread = (explain?.kind === "selection" && explain.clusters) || [];
  const where = selectionWhere(spread, lens);
  const unit = handoffs.unit;
  const failedTip = `Failed = ${String(words.unresolved).toLowerCase()} or ${String(words.escalated).toLowerCase()}`;
  // Add to topic: every topic on the map, largest first.
  const topics = groups
    .map((g) => g.topic)
    .filter((t) => !["other", "emerging"].includes(t.kind))
    .sort((a, b) => (b.size ?? 0) - (a.size ?? 0))
    .map((t) => ({
      id: t.id,
      topic_id: t.topic_id,
      name: t.name,
      size: t.size,
    }));
  const guess = explain?.suggested_name ?? "";
  const write = handoffs.canWrite;
  const go = handoffs.canNavigate;
  const menu = [
    write && ["solar:add-circle-linear", "Add to topic", setAdding],
    go && [
      "solar:stars-minimalistic-linear",
      "Explain in Insights",
      () => handoffs.report(points),
    ],
    go && [
      "solar:arrow-right-linear",
      handoffs.sessionsLabel,
      () => handoffs.sessions(points, null, true),
    ],
  ].filter(Boolean);
  return (
    <Stack
      role="toolbar"
      aria-label="Selection"
      direction="row"
      alignItems="center"
      gap={1}
      sx={{
        position: "absolute",
        left: "50%",
        bottom: 12,
        transform: "translateX(-50%)",
        zIndex: 5,
        maxWidth: "calc(100% - 24px)",
        // One 40px line: the chip gives way first.
        height: 40,
        pl: 1.5,
        pr: 0.5,
        flexWrap: "nowrap",
        whiteSpace: "nowrap",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
        boxShadow: (theme) => theme.customShadows?.dropdown,
      }}
      onPointerDown={(event) => event.stopPropagation()}
    >
      <Tooltip title={failedTip} describeChild>
        <Typography variant="s1" noWrap role="status" sx={{ flexShrink: 0 }}>
          <Box component="span" sx={{ fontWeight: 600 }}>
            {formatCount(sum.sessions)}
          </Box>{" "}
          {sum.sessions === 1 ? unit.one : unit.many}
          {where && " · "}
          {where && (
            // A long group name gives way here, so the standout chip keeps
            // its words ("mostly Called a library function that…").
            <Box
              component="span"
              data-testid="selection-where"
              sx={{
                display: "inline-block",
                maxWidth: 220,
                overflow: "hidden",
                textOverflow: "ellipsis",
                verticalAlign: "bottom",
              }}
            >
              {where}
            </Box>
          )}{" "}
          · {pct(sum.bad)} failed
        </Typography>
      </Tooltip>
      {top && (
        <Tooltip title={factText(top, overall)} describeChild>
          <Chip
            size="small"
            variant="outlined"
            label={`${chipValue(top)} · ${pct(top.share)} vs ${pct(overall)} overall`}
            sx={{ maxWidth: 320, minWidth: 0, flexShrink: 1 }}
          />
        </Tooltip>
      )}
      <Stack
        direction="row"
        alignItems="center"
        gap={0.5}
        sx={{ flexShrink: 0 }}
      >
        {write && (
          <Tooltip title="Name as a new topic" arrow>
            <Button
              size="small"
              variant="outlined"
              onClick={(event) => setNaming(event.currentTarget)}
            >
              Name as topic
            </Button>
          </Tooltip>
        )}
        {go && (
          <Button
            size="small"
            color="inherit"
            onClick={() => handoffs.ask(points, null)}
          >
            Ask about these
          </Button>
        )}
        {menu.length > 0 && (
          <Tooltip title="More actions" arrow>
            <IconButton
              size="small"
              aria-label="More selection actions"
              aria-haspopup="menu"
              onClick={(event) => setMore(event.currentTarget)}
            >
              <Iconify icon="solar:menu-dots-bold" width={14} />
            </IconButton>
          </Tooltip>
        )}
        <Tooltip title="Clear (Esc)" arrow>
          <IconButton
            size="small"
            aria-label="Clear selection"
            onClick={onClear}
          >
            <Iconify icon="solar:close-linear" width={14} />
          </IconButton>
        </Tooltip>
      </Stack>
      <Menu
        anchorEl={more}
        open={Boolean(more)}
        onClose={() => setMore(null)}
        onKeyDown={(event) => event.stopPropagation()}
        MenuListProps={{ "aria-label": "More selection actions" }}
      >
        {menu.map(([icon, label, run]) => (
          <MenuItem
            key={label}
            onClick={() => {
              const at = more;
              setMore(null);
              run(at);
            }}
          >
            <ListItemIcon>
              <Iconify icon={icon} width={14} />
            </ListItemIcon>
            {label}
          </MenuItem>
        ))}
      </Menu>
      {naming && (
        <NamePopover
          anchor={naming}
          title="Name as a new topic"
          // "Across 3 groups" says where the dots are, not what they are.
          initial={/^(Selection|Across \d+ groups)$/.test(guess) ? "" : guess}
          action="Create"
          onClose={() => setNaming(null)}
          onSave={async (name) => {
            setNaming(null);
            await handoffs.nameAs(name, points);
          }}
        />
      )}
      <PickMenu
        anchor={adding}
        label="Add to topic"
        search="Find a group…"
        sections={[{ title: null, items: topics }]}
        unit={unit.many}
        onClose={() => setAdding(null)}
        onPick={(target) => {
          setAdding(null);
          handoffs.addTo(points, target);
          onClear();
        }}
      />
    </Stack>
  );
}

MapSelectionBar.propTypes = {
  points: PropTypes.array.isRequired,
  mapPoints: PropTypes.array.isRequired,
  groups: PropTypes.array.isRequired,
  handoffs: PropTypes.object.isRequired,
  // The outcomes in the project's words.
  words: PropTypes.object.isRequired,
  projectId: PropTypes.string,
  lens: PropTypes.string.isRequired,
  layoutVersion: PropTypes.string,
  // The weeks the read covers, as the selection's panel reads them.
  week: PropTypes.string,
  // A failing part selected whole: {size, mix} as its box counts it.
  counted: PropTypes.object,
  onClear: PropTypes.func.isRequired,
};
