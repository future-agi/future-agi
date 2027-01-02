import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  IconButton,
  ListItemIcon,
  ListSubheader,
  Menu,
  MenuItem,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomPopover from "src/components/custom-popover";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import { keepTyping } from "./mapPanelModel";

// The pieces of the map's group panel and selection bar: the footer with
// its ⋯ actions, the name popover (Rename, Name as a new topic) and the
// searchable menu of groups (Merge into, Add to topic, Split). What each
// action does lives in useMapHandoffs.

/** A small popover with one name field: Rename, Name as a new topic. */
export function NamePopover({
  anchor,
  title,
  initial,
  action,
  onSave,
  onClose,
  label = "Topic name",
}) {
  const [value, setValue] = useState(initial ?? "");
  const save = () => {
    const name = value.trim();
    if (!name) return;
    onSave(name);
  };
  return (
    <CustomPopover
      open={anchor}
      onClose={onClose}
      onKeyDown={(event) => event.stopPropagation()}
      arrow="top-right"
      slotProps={{ paper: { role: "dialog", "aria-label": title } }}
      sx={{ width: 300, p: 1.5 }}
    >
      <Stack spacing={1}>
        <Typography variant="m3" component="h2" sx={{ fontWeight: 600 }}>
          {title}
        </Typography>
        <TextField
          size="small"
          autoFocus
          label={label}
          value={value}
          onChange={(event) => setValue(event.target.value)}
          onFocus={(event) => event.target.select()}
          onKeyDown={(event) => {
            if (event.key === "Enter") save();
          }}
        />
        <Stack direction="row" justifyContent="flex-end" gap={1}>
          <Button size="small" color="inherit" onClick={onClose}>
            Cancel
          </Button>
          <Button
            size="small"
            variant="outlined"
            disabled={!value.trim()}
            onClick={save}
          >
            {action}
          </Button>
        </Stack>
      </Stack>
    </CustomPopover>
  );
}

NamePopover.propTypes = {
  anchor: PropTypes.object,
  title: PropTypes.string.isRequired,
  initial: PropTypes.string,
  action: PropTypes.string.isRequired,
  onSave: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
  // The field's name: a group with no topic of its own is a "Group name".
  label: PropTypes.string,
};

// A long group name ends in an ellipsis before its count.
const NAME_CELL = {
  flex: 1,
  minWidth: 0,
  overflow: "hidden",
  textOverflow: "ellipsis",
  whiteSpace: "nowrap",
};

/**
 * A menu of groups, each with its size, under headings ("Suggested",
 * "Nearest"); searchable when `search` names the field.
 */
export function PickMenu({
  anchor,
  label,
  search,
  sections,
  unit,
  onPick,
  onClose,
}) {
  const [query, setQuery] = useState("");
  const wanted = query.trim().toLowerCase();
  const shown = sections
    .map((section) => ({
      ...section,
      items: section.items.filter((item) =>
        item.name.toLowerCase().includes(wanted),
      ),
    }))
    .filter((section) => section.items.length);
  // The menu's rows: each section's heading, then its groups.
  const rows = shown.flatMap((section) => {
    const items = section.items.map((item) => (
      <MenuItem
        key={`${section.title ?? ""}:${item.id}`}
        title={item.name}
        onClick={() => onPick(item)}
      >
        <Box sx={NAME_CELL}>{item.name}</Box>
        {Number.isFinite(item.size) && (
          <Typography
            variant="s3"
            color="text.secondary"
            sx={{ pl: 2, flexShrink: 0 }}
          >
            {formatCount(item.size)} {unit}
          </Typography>
        )}
      </MenuItem>
    ));
    if (!section.title) return items;
    const head = (
      <ListSubheader
        key={`h:${section.title}`}
        sx={{ typography: "s3", lineHeight: "25px", color: "text.secondary" }}
      >
        {section.title}
      </ListSubheader>
    );
    return [head, ...items];
  });
  return (
    <Menu
      anchorEl={anchor}
      open={Boolean(anchor)}
      onClose={onClose}
      onKeyDown={(event) => event.stopPropagation()}
      MenuListProps={{ "aria-label": label }}
      slotProps={{ paper: { sx: { width: 300 } } }}
    >
      {search && (
        <Box sx={{ px: 1, pb: 0.5 }} onKeyDown={keepTyping}>
          <FormSearchField
            fullWidth
            searchQuery={query}
            onChange={(event) => setQuery(event.target.value)}
            placeholder={search}
            inputProps={{ "aria-label": search.replace("…", "") }}
          />
        </Box>
      )}
      {rows}
    </Menu>
  );
}

PickMenu.propTypes = {
  anchor: PropTypes.object,
  label: PropTypes.string.isRequired,
  search: PropTypes.string,
  // [{title, items: [{id, name, size, ...}]}]
  sections: PropTypes.array.isRequired,
  unit: PropTypes.string.isRequired,
  onPick: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};

/** One row of a ⋯ menu, with its 16px icon. */
function MoreItem({ icon, label, onClick, disabled }) {
  return (
    <MenuItem onClick={onClick} disabled={disabled}>
      <ListItemIcon>
        <Iconify icon={icon} width={14} />
      </ListItemIcon>
      {label}
    </MenuItem>
  );
}

MoreItem.propTypes = {
  icon: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  onClick: PropTypes.func.isRequired,
  disabled: PropTypes.bool,
};

/**
 * The group panel's footer: Why different? on the left, then ⋯ (Rename,
 * Split, Merge into, Ask about these, Explain in Insights, Open in
 * Sessions), then the main action: Open topic, or Ask about these for a
 * group with no topic page. A failing part offers Split and Select it.
 */
export function PanelFooter({
  kind,
  topic,
  explain,
  points,
  groups,
  handoffs,
  onWhy,
  onOpenTopic,
  onSelect,
}) {
  const [more, setMore] = useState(null);
  const [naming, setNaming] = useState(null);
  const [splitting, setSplitting] = useState(null);
  const [merging, setMerging] = useState(null);
  const actions = explain?.actions ?? null;
  const routed = handoffs.routed(topic);
  const write = handoffs.canWrite;
  const go = handoffs.canNavigate;
  const close = () => setMore(null);
  const lobe = kind === "lobe";
  const parts = (actions?.split ?? []).filter((p) => p.unit_ids?.length);
  const canSplit = write && Boolean(actions?.can_split) && parts.length >= 2;
  const canRename = write && kind === "cluster" && topic.kind !== "other";
  const canMerge =
    write &&
    kind === "cluster" &&
    !["other", "added", "emerging"].includes(topic.kind);
  const why = onWhy && actions?.why_query && kind === "cluster" && routed;
  const unit = handoffs.unit.many;
  const ask = () => handoffs.ask(points, kind === "cluster" ? topic : null);

  // Merge into: the map's suggested and nearest groups first, then every
  // other group that can take it.
  const targets = actions?.merge_targets ?? [];
  const named = new Set(targets.map((t) => t.cluster_id));
  const byId = new Map(groups.map((g) => [g.topic.id, g.topic]));
  const item = (t) => ({
    id: t.cluster_id,
    topic_id: t.topic_id,
    name: byId.get(t.cluster_id)?.name ?? t.name,
    size: t.sessions,
  });
  const others = groups
    .map((g) => g.topic)
    .filter(
      (t) =>
        t.id !== topic.id &&
        !named.has(t.id) &&
        !["other", "emerging", "added"].includes(t.kind),
    )
    .map((t) => ({
      id: t.id,
      topic_id: t.topic_id,
      name: t.name,
      size: t.size,
    }));
  const suggested = targets.filter((t) => t.suggested).map(item);
  const nearest = targets.filter((t) => !t.suggested).map(item);
  const mergeSections = [
    { title: suggested.length ? "Suggested" : null, items: suggested },
    { title: nearest.length ? "Nearest" : null, items: nearest },
    { title: "All groups", items: others },
  ];
  const own = kind === "cluster" ? topic : null;
  const splitHere = canSplit && !lobe;
  const menu = [
    canRename && ["solar:pen-linear", "Rename", setNaming],
    splitHere && ["solar:branching-paths-up-linear", "Split", setSplitting],
    canMerge && ["solar:layers-minimalistic-linear", "Merge into", setMerging],
    lobe && ["solar:target-linear", "Select it", () => onSelect(points)],
    routed && go && ["solar:chat-round-line-linear", "Ask about these", ask],
    go && [
      "solar:stars-minimalistic-linear",
      "Explain in Insights",
      () => handoffs.report(points),
    ],
    go && [
      "solar:arrow-right-linear",
      handoffs.sessionsLabel,
      () => handoffs.sessions(points, own),
    ],
  ].filter(Boolean);

  return (
    <Stack direction="row" alignItems="center" gap={0.5} sx={{ width: "100%" }}>
      {why && (
        <Tooltip title="Why is it different?" describeChild arrow>
          <Button
            size="small"
            color="inherit"
            startIcon={
              <Iconify icon="solar:question-circle-linear" width={13} />
            }
            onClick={() => onWhy(topic)}
          >
            Why different?
          </Button>
        </Tooltip>
      )}
      {lobe && canSplit && (
        <Button
          size="small"
          color="inherit"
          onClick={(event) => setSplitting(event.currentTarget)}
        >
          Split
        </Button>
      )}
      <Box sx={{ flex: 1 }} />
      {menu.length > 0 && (
        <Tooltip title="More actions" arrow>
          <IconButton
            size="small"
            aria-label="More actions"
            aria-haspopup="menu"
            onClick={(event) => setMore(event.currentTarget)}
          >
            <Iconify icon="solar:menu-dots-bold" width={14} />
          </IconButton>
        </Tooltip>
      )}
      {routed && (
        <Button
          size="small"
          variant="outlined"
          onClick={() => onOpenTopic(topic)}
        >
          Open topic
        </Button>
      )}
      {!routed && go && (
        <Button size="small" variant="outlined" onClick={ask}>
          Ask about these
        </Button>
      )}
      <Menu
        anchorEl={more}
        open={Boolean(more)}
        onClose={close}
        onKeyDown={(event) => event.stopPropagation()}
        MenuListProps={{ "aria-label": "More actions" }}
      >
        {menu.map(([icon, label, run]) => (
          <MoreItem
            key={label}
            icon={icon}
            label={label}
            onClick={() => {
              const at = more;
              close();
              run(at);
            }}
          />
        ))}
      </Menu>
      {naming && (
        <NamePopover
          anchor={naming}
          title="Rename group"
          label={routed ? "Topic name" : "Group name"}
          initial={topic.name}
          action="Save"
          onClose={() => setNaming(null)}
          onSave={(name) => {
            setNaming(null);
            if (name !== topic.name) handoffs.rename(topic, name);
          }}
        />
      )}
      <PickMenu
        anchor={splitting}
        label="Make its own topic"
        sections={[
          {
            title: "Make its own topic",
            items: parts.map((p) => ({
              id: p.name,
              name: p.name,
              size: p.sessions,
              part: p,
            })),
          },
        ]}
        unit={unit}
        onClose={() => setSplitting(null)}
        onPick={(picked) => {
          setSplitting(null);
          handoffs.split(topic, picked.part, points);
        }}
      />
      <PickMenu
        anchor={merging}
        label="Merge into"
        search="Find a group…"
        sections={mergeSections}
        unit={unit}
        onClose={() => setMerging(null)}
        onPick={(target) => {
          setMerging(null);
          handoffs.merge(topic, target, points);
        }}
      />
    </Stack>
  );
}

PanelFooter.propTypes = {
  kind: PropTypes.oneOf(["cluster", "lobe"]).isRequired,
  topic: PropTypes.object.isRequired,
  explain: PropTypes.object,
  points: PropTypes.array.isRequired,
  groups: PropTypes.array.isRequired,
  handoffs: PropTypes.object.isRequired,
  onWhy: PropTypes.func,
  onOpenTopic: PropTypes.func.isRequired,
  onSelect: PropTypes.func.isRequired,
};
