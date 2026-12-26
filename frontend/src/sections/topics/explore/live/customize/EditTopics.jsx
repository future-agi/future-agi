import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Checkbox,
  Divider,
  IconButton,
  List,
  ListItemButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Popover,
  Stack,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { useQueryClient } from "@tanstack/react-query";
import Iconify from "src/components/iconify";
import { formatCount } from "src/sections/projects/Insights/insightsFormat";
import OutcomeBar from "../../OutcomeBars";
import { metric } from "../../exploreModel";
import { panel, titleStyle } from "../../TopicAttention";
import { compactCount } from "../liveModel";
import { runTopicEdit } from "../../topic/topicEdits";
import AddTopicDrawer from "./AddTopicDrawer";
import MergeDrawer from "./MergeDrawer";
import SplitDrawer from "./SplitDrawer";
import { useEditHistory } from "./customizeApi";
import { InfoTip } from "./customizeParts";
import {
  MAX_ORDER,
  addedText,
  hiddenText,
  isOther,
  mergedText,
  moveBy,
  moveTo,
  movedText,
  renamedText,
  reordered,
  splitText,
  stillSorting,
} from "./editModel";

// Edit topics: the list of a grouping's topics, editable in place. A grey
// banner names the grouping and what is selected, with Merge, Clear, Add
// topic and Done. Each row has a drag handle and a checkbox on the left and
// a pen and a ⋯ on the right; clicking a row selects it instead of opening
// it. Every change is saved at once with Undo, applies to past and new
// units, and keeps through the nightly run. Done tells the page whether the
// list changed and which version it is now.

const GRID =
  "20px 28px minmax(150px,1.35fr) 68px minmax(135px,2.5fr) minmax(90px,.8fr) 32px 32px";
const right = { textAlign: "right", whiteSpace: "nowrap" };
const SORTING_REASON = "Available after this topic finishes sorting";
const LIST_REASON = "Topics in this grouping come from its list";
const EDIT_HELP =
  "Click rows to select them, drag the handle to reorder, use ⋯ to split, hide or move a topic. Select two or more to merge.";

// One item of a row's ⋯ menu; a disabled one says why underneath.
function RowItem({ icon, label, detail, danger, disabled, onClick }) {
  return (
    <MenuItem disabled={disabled} onClick={onClick}>
      <ListItemIcon sx={danger ? { color: "error.main" } : undefined}>
        <Iconify icon={icon} width={14} />
      </ListItemIcon>
      <ListItemText secondary={detail}>{label}</ListItemText>
    </MenuItem>
  );
}
RowItem.propTypes = {
  icon: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  detail: PropTypes.string,
  danger: PropTypes.bool,
  disabled: PropTypes.bool,
  onClick: PropTypes.func.isRequired,
};

// "Move into another topic…": every other topic, searchable, with its count.
function MoveMenu({ anchor, topic, topics, units, onMove, onClose }) {
  const [query, setQuery] = useState("");
  const others = topics.filter(
    (t) =>
      t.id !== topic.id &&
      !stillSorting(t) &&
      t.name.toLowerCase().includes(query.trim().toLowerCase()),
  );
  return (
    <Popover
      open
      anchorEl={anchor}
      onClose={onClose}
      anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
      transformOrigin={{ vertical: "top", horizontal: "right" }}
      slotProps={{ paper: { sx: { width: 300, p: 1.5 } } }}
    >
      <Typography variant="s3" color="text.secondary">
        {`Move all ${formatCount(topic.sessions ?? 0)} ${units.many} of “${topic.name}” into:`}
      </Typography>
      <TextField
        size="small"
        fullWidth
        autoFocus
        placeholder="Find a topic…"
        value={query}
        onChange={(event) => setQuery(event.target.value)}
        inputProps={{ "aria-label": "Find a topic" }}
        sx={{ my: 1 }}
      />
      <List dense disablePadding sx={{ maxHeight: 280, overflowY: "auto" }}>
        {others.map((other) => (
          <ListItemButton key={other.id} onClick={() => onMove(other)}>
            <ListItemText primary={other.name} />
            <Typography variant="s1" color="text.secondary">
              {compactCount(other.sessions ?? 0)}
            </Typography>
          </ListItemButton>
        ))}
        {!others.length && (
          <Typography variant="s1" color="text.secondary" sx={{ p: 1 }}>
            No matching topic
          </Typography>
        )}
      </List>
    </Popover>
  );
}
MoveMenu.propTypes = {
  anchor: PropTypes.object,
  topic: PropTypes.object.isRequired,
  topics: PropTypes.array.isRequired,
  units: PropTypes.object.isRequired,
  onMove: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};

// The inline rename field: Enter or Save saves, Esc cancels, leaving the
// field saves.
function RenameField({ topic, onSave, onCancel }) {
  const [value, setValue] = useState(topic.name);
  const done = useRef(false);
  const commit = () => {
    if (done.current) return;
    done.current = true;
    const name = value.trim();
    if (!name || name === topic.name) onCancel();
    else onSave(name);
  };
  return (
    <Stack
      direction="row"
      gap={0.75}
      alignItems="center"
      onClick={(event) => event.stopPropagation()}
      sx={{ minWidth: 0 }}
    >
      <TextField
        size="small"
        value={value}
        autoFocus
        onFocus={(event) => event.target.select()}
        onChange={(event) => setValue(event.target.value)}
        onBlur={commit}
        onKeyDown={(event) => {
          if (event.key === "Enter") {
            event.preventDefault();
            commit();
          } else if (event.key === "Escape") {
            event.stopPropagation();
            done.current = true;
            onCancel();
          }
        }}
        inputProps={{ maxLength: 255, "aria-label": "New name" }}
        sx={{ flex: 1, minWidth: 0 }}
      />
      <Button
        size="small"
        variant="outlined"
        color="inherit"
        onMouseDown={(event) => {
          event.preventDefault();
          commit();
        }}
      >
        Save
      </Button>
    </Stack>
  );
}
RenameField.propTypes = {
  topic: PropTypes.object.isRequired,
  onSave: PropTypes.func.isRequired,
  onCancel: PropTypes.func.isRequired,
};

export default function EditTopics({
  projectId,
  lens,
  topics,
  measure,
  units,
  labels,
  basic = false,
  canReorder = true,
  onOrder,
  onDone,
  onOpenTopic,
}) {
  const client = useQueryClient();
  const history = useEditHistory(projectId, lens.id);
  const start = useRef(null);
  if (start.current === null && Number.isFinite(history.data?.version))
    start.current = history.data.version;
  const [changes, setChanges] = useState(0);
  // Whether you made any change this session, even one you undid.
  const touched = useRef(false);
  // Whether a new order was saved, so the list stays in it after Done.
  const ordered = useRef(false);
  const [selected, setSelected] = useState([]);
  const [renaming, setRenaming] = useState(null);
  const [menu, setMenu] = useState(null);
  const [moving, setMoving] = useState(null);
  const [drawer, setDrawer] = useState(null);
  const [dragging, setDragging] = useState(null);
  const [finishing, setFinishing] = useState(false);
  const other = topics.filter(isOther);
  const editable = topics.filter((t) => !isOther(t));
  const idsKey = editable.map((t) => t.id).join(",");
  const [order, setOrder] = useState(() => editable.map((t) => t.id));
  const orderRef = useRef(order);
  orderRef.current = order;
  const drag = useRef(null);
  const rows = useRef(new Map());
  const handles = useRef(new Map());
  const [focusId, setFocusId] = useState(null);
  useEffect(() => {
    if (!drag.current) setOrder(idsKey ? idsKey.split(",") : []);
  }, [idsKey]);
  useEffect(() => {
    if (focusId) handles.current.get(focusId)?.focus();
  }, [focusId, order]);
  const byId = useMemo(
    () => new Map(topics.map((topic) => [topic.id, topic])),
    [topics],
  );
  const listed = [...order.map((id) => byId.get(id)).filter(Boolean), ...other];
  const max = Math.max(1, ...topics.map((t) => t.sessions ?? 0));
  const listLens = lens.mode === "list";
  const picked = selected.map((id) => byId.get(id)).filter(Boolean);
  const sortingCount = topics.filter(stillSorting).length;
  const handleTip = canReorder
    ? "Drag to reorder"
    : "Clear the search to reorder";

  const edit = (body, message, extra = {}) =>
    runTopicEdit({
      client,
      projectId,
      lens: lens.id,
      body,
      message,
      onDone: (result) => {
        touched.current = true;
        setChanges((n) => n + 1);
        extra.onDone?.(result);
      },
      onUndone: () => setChanges((n) => Math.max(0, n - 1)),
      openTopic: extra.openTopic,
    });
  const toggle = (id) =>
    setSelected((before) => {
      if (before.includes(id)) return before.filter((x) => x !== id);
      return [...before, id];
    });
  const unselect = (ids) =>
    setSelected((before) => before.filter((x) => !ids.includes(x)));
  const rename = async (topic, name) => {
    setRenaming(null);
    await edit(
      { op: "rename", topic_ids: [topic.id], name },
      renamedText(name, units.many),
    );
  };
  const hide = (topic) => {
    unselect([topic.id]);
    edit({ op: "hide", topic_ids: [topic.id] }, (result) =>
      hiddenText(topic, units.many, result),
    );
  };
  // A hidden topic is found again here (topic.js:875-881).
  const hiddenTopics = history.data?.hidden ?? [];
  const showHidden = (hidden) =>
    edit(
      { op: "unhide", topic_ids: [hidden.id] },
      `“${hidden.name}” is back in the Topics list.`,
    );
  const merge = (sources, target) =>
    edit(
      {
        op: "merge",
        topic_ids: sources.map((t) => t.id),
        into: target.id,
      },
      mergedText(sources, target, units.many),
      { onDone: () => unselect([...sources, target].map((t) => t.id)) },
    );
  const commitOrder = async (id, next) => {
    const topic = byId.get(id);
    const result = await edit(
      { op: "reorder", order: next.slice(0, MAX_ORDER), topic_ids: [id] },
      movedText(topic?.name ?? "", next.indexOf(id) + 1),
      {
        onDone: () => {
          ordered.current = true;
          onOrder?.();
        },
      },
    );
    if (!result) setOrder(editable.map((t) => t.id));
  };
  const moveKey = (id) => (event) => {
    if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
    event.preventDefault();
    if (!canReorder) return;
    const next = moveBy(order, id, event.key === "ArrowUp" ? -1 : 1);
    if (!next) return;
    setOrder(next);
    setFocusId(id);
    commitOrder(id, next);
  };
  // The drag follows the pointer on the whole page, so a row moving under
  // it (which can drop pointer capture) never ends the drag early.
  const dragStart = (id) => (event) => {
    if (event.button !== 0 || !canReorder) return;
    event.preventDefault();
    drag.current = { id, start: order };
    setDragging(id);
    const stop = () => {
      document.removeEventListener("pointermove", dragMove);
      document.removeEventListener("pointerup", stop);
      document.removeEventListener("pointercancel", stop);
      dragEnd();
    };
    document.addEventListener("pointermove", dragMove);
    document.addEventListener("pointerup", stop);
    document.addEventListener("pointercancel", stop);
  };
  const dragMove = (event) => {
    const current = drag.current;
    if (!current) return;
    const y = event.clientY;
    const over = orderRef.current.find((id) => {
      if (id === current.id) return false;
      const box = rows.current.get(id)?.getBoundingClientRect();
      return box && y > box.top && y < box.bottom;
    });
    if (!over) return;
    const box = rows.current.get(over).getBoundingClientRect();
    const rest = orderRef.current.filter((id) => id !== current.id);
    const at = rest.indexOf(over) + (y > box.top + box.height / 2 ? 1 : 0);
    setOrder(moveTo(orderRef.current, current.id, at));
  };
  const dragEnd = () => {
    const current = drag.current;
    drag.current = null;
    setDragging(null);
    if (current && reordered(current.start, orderRef.current))
      commitOrder(current.id, orderRef.current);
  };
  const finish = async () => {
    if (finishing) return;
    setFinishing(true);
    let version = history.data?.version;
    try {
      const read = await history.refetch();
      version = read.data?.version ?? version;
    } catch {
      // The version read last stands.
    }
    setFinishing(false);
    const moved = Number.isFinite(start.current) && version !== start.current;
    // Your changes all undone leave nothing changed, as the design pops
    // them, though an undo may have kept the newer version number. A
    // version moved with no change of yours was moved by someone else.
    onDone({
      changed: changes > 0 || (moved && !touched.current),
      version,
      ordered: ordered.current,
    });
  };
  const menuTopic = menu ? byId.get(menu.id) : null;
  const closeMenu = () => setMenu(null);

  return (
    <Stack gap={1.5}>
      <Box
        role="region"
        aria-label="Edit topics"
        sx={{
          display: "flex",
          alignItems: "center",
          flexWrap: "wrap",
          gap: 1,
          px: 2,
          py: 1.25,
          border: 1,
          borderColor: "divider",
          borderRadius: "8px",
          bgcolor: "background.neutral",
        }}
      >
        <Iconify icon="solar:pen-2-linear" width={16} />
        <Box sx={{ flex: 1, minWidth: 200 }}>
          <Stack direction="row" alignItems="center" gap={0.75}>
            <Typography variant="m3" sx={{ fontWeight: 600 }}>
              Editing {lens.name}
            </Typography>
            <InfoTip title={EDIT_HELP} label="How editing works" />
            {picked.length > 0 && (
              <Typography variant="s1" color="text.secondary">
                {picked.length} selected
              </Typography>
            )}
          </Stack>
          <Typography variant="s3" color="text.secondary">
            {`Changes apply to all past and new ${units.many}.`}
          </Typography>
        </Box>
        {picked.length >= 2 && (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            startIcon={<Iconify icon="solar:layers-linear" width={14} />}
            onClick={() => setDrawer({ kind: "merge" })}
          >
            Merge {picked.length}
          </Button>
        )}
        {picked.length > 0 && (
          <Button size="small" color="inherit" onClick={() => setSelected([])}>
            Clear
          </Button>
        )}
        <Tooltip title={listLens ? LIST_REASON : "Add your own topic"} arrow>
          <span>
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              disabled={listLens}
              startIcon={<Iconify icon="solar:add-circle-linear" width={14} />}
              onClick={() => setDrawer({ kind: "add" })}
            >
              Add topic
            </Button>
          </span>
        </Tooltip>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={finishing}
          onClick={finish}
        >
          Done
        </Button>
      </Box>
      <Box sx={panel}>
        <Box sx={{ px: 2, py: 1.5, borderBottom: 1, borderColor: "divider" }}>
          <Typography component="h2" sx={titleStyle}>
            {`${lens.name} · ${formatCount(topics.length)} topics${sortingCount ? ` · ${sortingCount} sorting` : ""}`}
          </Typography>
          <Typography variant="s3" color="text.secondary">
            {`Editing this list. Changes apply to all past and new ${units.many}.`}
          </Typography>
        </Box>
        <Box sx={{ overflowX: "auto" }}>
          <Box sx={{ minWidth: 720 }}>
            <Box
              sx={{
                display: "grid",
                gridTemplateColumns: GRID,
                alignItems: "center",
                columnGap: 1,
                px: 2,
                py: 0.875,
                typography: "s3",
                color: "text.secondary",
                bgcolor: "background.neutral",
                borderBottom: 1,
                borderColor: "divider",
              }}
            >
              <span />
              <span />
              <span>Topic</span>
              <Box sx={right}>{units.many}</Box>
              <span />
              <Box sx={right}>{measure.label}</Box>
              <span />
              <span />
            </Box>
            {listed.map((topic) => {
              const catchAll = isOther(topic);
              const on = selected.includes(topic.id);
              const sorting = stillSorting(topic);
              return (
                <Box
                  key={topic.id}
                  ref={(node) => {
                    if (node) rows.current.set(topic.id, node);
                    else rows.current.delete(topic.id);
                  }}
                  data-topic-id={topic.id}
                  onClick={(event) => {
                    if (catchAll || renaming === topic.id) return;
                    const control = "button,input,a,[role=button]";
                    if (event.target.closest(control)) return;
                    toggle(topic.id);
                  }}
                  sx={{
                    display: "grid",
                    gridTemplateColumns: GRID,
                    alignItems: "center",
                    columnGap: 1,
                    px: 2,
                    minHeight: 44,
                    borderBottom: 1,
                    borderColor: "divider",
                    "&:last-of-type": { borderBottom: 0 },
                    cursor: catchAll ? "default" : "pointer",
                    bgcolor: on ? "action.selected" : "transparent",
                    opacity: dragging === topic.id ? 0.6 : 1,
                    "&:hover": {
                      bgcolor: on ? "action.selected" : "action.hover",
                    },
                  }}
                >
                  {catchAll ? (
                    <span />
                  ) : (
                    <Tooltip title={handleTip} arrow>
                      <Box
                        component="span"
                        role="button"
                        tabIndex={0}
                        ref={(node) => {
                          if (node) handles.current.set(topic.id, node);
                          else handles.current.delete(topic.id);
                        }}
                        aria-label={`Drag to reorder ${topic.name}`}
                        aria-disabled={!canReorder}
                        onKeyDown={moveKey(topic.id)}
                        onPointerDown={dragStart(topic.id)}
                        sx={{
                          display: "inline-flex",
                          color: "text.tertiary",
                          cursor: canReorder ? "grab" : "not-allowed",
                          touchAction: "none",
                        }}
                      >
                        <Iconify
                          icon="solar:hamburger-menu-linear"
                          width={14}
                        />
                      </Box>
                    </Tooltip>
                  )}
                  {catchAll ? (
                    <span />
                  ) : (
                    <Checkbox
                      size="small"
                      checked={on}
                      onChange={() => toggle(topic.id)}
                      inputProps={{ "aria-label": `Select ${topic.name}` }}
                      sx={{ p: 0.5 }}
                    />
                  )}
                  {renaming === topic.id ? (
                    <RenameField
                      topic={topic}
                      onSave={(name) => rename(topic, name)}
                      onCancel={() => setRenaming(null)}
                    />
                  ) : (
                    <Stack direction="row" alignItems="center" gap={0.75}>
                      <Typography
                        variant="s1"
                        noWrap
                        title={topic.name}
                        sx={{
                          fontWeight: 500,
                          color: catchAll ? "text.secondary" : "text.primary",
                        }}
                      >
                        {topic.name}
                      </Typography>
                      {sorting && (
                        <Typography variant="s3" color="text.tertiary">
                          Sorting
                        </Typography>
                      )}
                    </Stack>
                  )}
                  <Box
                    sx={{ ...right, color: "text.secondary" }}
                    title={`${formatCount(topic.sessions ?? 0)} ${units.many}`}
                  >
                    {compactCount(topic.sessions ?? 0)}
                  </Box>
                  <Box>
                    <OutcomeBar
                      topic={topic}
                      max={max}
                      soft
                      labels={labels}
                      units={units}
                    />
                  </Box>
                  <Box sx={right}>
                    {metric(topic.measure?.value, measure.unit)}
                  </Box>
                  {catchAll ? (
                    <span />
                  ) : (
                    <Tooltip title="Rename" arrow>
                      <IconButton
                        size="small"
                        aria-label={`Rename ${topic.name}`}
                        onClick={() => setRenaming(topic.id)}
                      >
                        <Iconify icon="solar:pen-linear" width={13} />
                      </IconButton>
                    </Tooltip>
                  )}
                  {catchAll ? (
                    <span />
                  ) : (
                    <IconButton
                      size="small"
                      aria-label={`More actions for ${topic.name}`}
                      aria-haspopup="menu"
                      onClick={(event) =>
                        setMenu({ id: topic.id, anchor: event.currentTarget })
                      }
                    >
                      <Iconify icon="solar:menu-dots-bold" width={14} />
                    </IconButton>
                  )}
                </Box>
              );
            })}
          </Box>
        </Box>
        {hiddenTopics.length > 0 && (
          <Box component="section" aria-label="Hidden topics" sx={{ mt: 2 }}>
            <Typography variant="s1" fontWeight={500} sx={{ mb: 0.5 }}>
              Hidden
            </Typography>
            <Typography variant="s3" color="text.secondary">
              {`Their ${units.many} still count in the totals, under Other.`}
            </Typography>
            <Stack sx={{ mt: 1 }}>
              {hiddenTopics.map((hidden) => (
                <Stack
                  key={hidden.id}
                  direction="row"
                  alignItems="center"
                  gap={1}
                  sx={{ py: 0.5 }}
                >
                  <Typography variant="s1" sx={{ flex: 1, minWidth: 0 }} noWrap>
                    {hidden.name}
                  </Typography>
                  <Button
                    size="small"
                    color="inherit"
                    aria-label={`Show ${hidden.name}`}
                    onClick={() => showHidden(hidden)}
                  >
                    Show it
                  </Button>
                </Stack>
              ))}
            </Stack>
          </Box>
        )}
      </Box>
      <Menu
        anchorEl={menu?.anchor ?? null}
        open={Boolean(menuTopic)}
        onClose={closeMenu}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        {menuTopic && [
          <RowItem
            key="split"
            icon="solar:widget-linear"
            label="Split with AI"
            detail={
              listLens
                ? LIST_REASON
                : stillSorting(menuTopic)
                  ? SORTING_REASON
                  : `Suggests smaller topics from its ${units.many}`
            }
            disabled={listLens || stillSorting(menuTopic)}
            onClick={() => {
              closeMenu();
              setDrawer({ kind: "split", id: menuTopic.id });
            }}
          />,
          <RowItem
            key="rename"
            icon="solar:pen-linear"
            label="Rename"
            onClick={() => {
              closeMenu();
              setRenaming(menuTopic.id);
            }}
          />,
          <RowItem
            key="move"
            icon="solar:arrow-right-linear"
            label="Move into another topic…"
            detail={stillSorting(menuTopic) ? "Available after sorting" : null}
            disabled={stillSorting(menuTopic)}
            onClick={() => {
              setMoving({ id: menuTopic.id, anchor: menu.anchor });
              closeMenu();
            }}
          />,
          <Divider key="divider" />,
          <RowItem
            key="hide"
            icon="solar:eye-closed-linear"
            label="Hide topic"
            danger
            detail={`Its ${units.many} show under Other`}
            onClick={() => {
              closeMenu();
              hide(menuTopic);
            }}
          />,
        ]}
      </Menu>
      {moving && byId.get(moving.id) && (
        <MoveMenu
          anchor={moving.anchor}
          topic={byId.get(moving.id)}
          topics={editable}
          units={units}
          onClose={() => setMoving(null)}
          onMove={(target) => {
            const source = byId.get(moving.id);
            setMoving(null);
            merge([source], target);
          }}
        />
      )}
      {drawer?.kind === "merge" && (
        <MergeDrawer
          topics={picked}
          lensName={lens.name}
          units={units}
          labels={labels}
          onMerge={merge}
          onClose={() => setDrawer(null)}
        />
      )}
      {drawer?.kind === "split" && byId.get(drawer.id) && (
        <SplitDrawer
          projectId={projectId}
          topic={byId.get(drawer.id)}
          lensName={lens.name}
          units={units}
          labels={labels}
          onClose={() => setDrawer(null)}
          onSplit={(parts) => {
            const topic = byId.get(drawer.id);
            unselect([topic.id]);
            return edit(
              { op: "split", topic_ids: [topic.id], parts },
              splitText(topic.name, parts.length, lens.name, units.many),
            );
          }}
        />
      )}
      {drawer?.kind === "add" && (
        <AddTopicDrawer
          projectId={projectId}
          lens={lens}
          units={units}
          basic={basic}
          onClose={() => setDrawer(null)}
          onAdd={(fields) =>
            edit({ op: "add", ...fields }, addedText(fields.name, lens.name), {
              openTopic: onOpenTopic,
            })
          }
        />
      )}
    </Stack>
  );
}

EditTopics.propTypes = {
  projectId: PropTypes.string.isRequired,
  lens: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string.isRequired,
    mode: PropTypes.string,
  }).isRequired,
  topics: PropTypes.arrayOf(PropTypes.object).isRequired,
  measure: PropTypes.object.isRequired,
  units: PropTypes.shape({
    one: PropTypes.string,
    many: PropTypes.string,
  }).isRequired,
  labels: PropTypes.object,
  // Whether the project is read without a model.
  basic: PropTypes.bool,
  // False while a search narrows the list: an order needs every topic.
  canReorder: PropTypes.bool,
  // Called once a new order is saved, to sort the list by it.
  onOrder: PropTypes.func,
  // Done: `{changed, version}`.
  onDone: PropTypes.func.isRequired,
  // Opens a topic's page by its id (the Added toast's Open topic).
  onOpenTopic: PropTypes.func,
};
