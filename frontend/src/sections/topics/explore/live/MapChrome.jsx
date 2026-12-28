import React, { useEffect, useMemo, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  ButtonBase,
  Divider,
  IconButton,
  ListSubheader,
  Menu,
  MenuItem,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomPopover from "src/components/custom-popover";
import FormSearchField from "src/components/FormSearchField/FormSearchField";
import {
  formatCount,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { dotWords, groupName } from "./mapLayers";
import { sizeChange } from "./mapPanelModel";
import { attrName, colorOptions } from "./mapScale";
import { compactCount } from "./liveModel";

// The conversation map's controls and the overlays around it: Colour by,
// the dot scale, "How this map is made", the ⋯ menu (Show Other, Slow spin,
// List groups), "Show me" links, the legend with its "Near = similar" note
// and the list of groups.

// A button has the browser's own font, not the page's.
const TEXT = { typography: "s1", fontFamily: "inherit" };

const choice = {
  border: "1px solid",
  borderColor: "divider",
  borderRadius: "6px",
  minHeight: 28,
  gap: 0.75,
  px: 1,
  maxWidth: "100%",
  ...TEXT,
  "&:hover": { bgcolor: "action.hover" },
  "&.Mui-focusVisible": { outline: "2px solid", outlineColor: "border.focus" },
};

const WHEN = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  hour: "numeric",
  minute: "2-digit",
});

function ChoiceButton({ label, value, open, onClick }) {
  return (
    <ButtonBase
      sx={choice}
      aria-label={`${label}: ${value}`}
      aria-haspopup="menu"
      aria-expanded={open}
      onClick={onClick}
    >
      <Box
        component="span"
        color="text.secondary"
        sx={{ whiteSpace: "nowrap" }}
      >
        {label}
      </Box>
      <Typography component="span" variant="s1" noWrap sx={{ fontWeight: 500 }}>
        {value}
      </Typography>
      <Iconify
        icon="solar:alt-arrow-down-linear"
        width={11}
        sx={{ color: "text.secondary", flexShrink: 0 }}
      />
    </ButtonBase>
  );
}

ChoiceButton.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string.isRequired,
  open: PropTypes.bool,
  onClick: PropTypes.func.isRequired,
};

// One menu row: the label, an optional line under it and a note on the
// right ("New", "Map only", a count).
export function MenuRow({ label, detail, note }) {
  return (
    <>
      <Box sx={{ minWidth: 0, maxWidth: 300, whiteSpace: "normal" }}>
        <Typography variant="s1" component="div">
          {label}
        </Typography>
        {detail && (
          <Typography variant="s3" color="text.secondary" component="div">
            {detail}
          </Typography>
        )}
      </Box>
      {note && (
        <Typography
          variant="s3"
          color="text.secondary"
          sx={{ ml: "auto", pl: 3, flexShrink: 0 }}
        >
          {note}
        </Typography>
      )}
    </>
  );
}

MenuRow.propTypes = {
  label: PropTypes.string.isRequired,
  detail: PropTypes.string,
  note: PropTypes.string,
};

/** A searchable list of the map's attributes: the story ones first. */
export function AttributePicker({
  anchor,
  keys,
  stories = [],
  selected,
  onPick,
  onClose,
}) {
  const [query, setQuery] = useState("");
  const match = (key) =>
    attrName(key).toLowerCase().includes(query.trim().toLowerCase());
  // The story attributes, in the story's order, then every other one.
  const suggested = stories.filter((key) => keys.includes(key) && match(key));
  const rest = keys.filter((key) => !stories.includes(key) && match(key));
  const row = (key) => (
    <MenuItem
      key={key}
      selected={key === selected}
      onClick={() => {
        onPick(key);
        setQuery("");
      }}
    >
      {attrName(key)}
    </MenuItem>
  );
  return (
    <CustomPopover
      open={anchor}
      onClose={onClose}
      arrow="top-left"
      hiddenArrow
      slotProps={{ paper: { "aria-label": "Colour by an attribute" } }}
      sx={{ width: 260, p: 1 }}
    >
      <FormSearchField
        fullWidth
        autoFocus
        searchQuery={query}
        onChange={(event) => setQuery(event.target.value)}
        placeholder="Find an attribute…"
        inputProps={{ "aria-label": "Find an attribute" }}
      />
      <Box sx={{ maxHeight: 280, overflowY: "auto", mt: 0.5 }}>
        {suggested.length > 0 && (
          <ListSubheader
            sx={{
              typography: "s3",
              lineHeight: "25px",
              color: "text.secondary",
            }}
          >
            Suggested
          </ListSubheader>
        )}
        {suggested.map(row)}
        {suggested.length > 0 && rest.length > 0 && (
          <ListSubheader
            sx={{
              typography: "s3",
              lineHeight: "25px",
              color: "text.secondary",
            }}
          >
            All
          </ListSubheader>
        )}
        {rest.map(row)}
        {!suggested.length && !rest.length && (
          <Typography variant="s1" color="text.secondary" sx={{ p: 1 }}>
            No attribute matches.
          </Typography>
        )}
      </Box>
    </CustomPopover>
  );
}

AttributePicker.propTypes = {
  anchor: PropTypes.object,
  keys: PropTypes.array.isRequired,
  // The story attributes, first first: listed under Suggested.
  stories: PropTypes.array,
  selected: PropTypes.string,
  onPick: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};

/** Colour by: the group, how it ended, how they felt (feelings map only),
 * any attribute (a searchable picker) or the day. */
export function ColourBy({
  lens,
  value,
  attrKeys,
  storyKeys = [],
  topicPage = false,
  onChange,
}) {
  const [anchor, setAnchor] = useState(null);
  const [picker, setPicker] = useState(null);
  const button = useRef(null);
  const options = colorOptions(lens, attrKeys, topicPage);
  const attr = value.startsWith("attr:") ? value.slice(5) : null;
  const found = options.find((o) => o.id === value) ?? options[0];
  const current = attr ? attrName(attr) : found.label;
  const chosen = (id) => (id === "attr" ? Boolean(attr) : id === value);
  return (
    <>
      <Box ref={button} sx={{ display: "inline-flex" }}>
        <ChoiceButton
          label="Colour by"
          value={current}
          open={Boolean(anchor)}
          onClick={(event) => setAnchor(event.currentTarget)}
        />
      </Box>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        MenuListProps={{ "aria-label": "Colour by" }}
      >
        {options.map((option) => (
          <MenuItem
            key={option.id}
            selected={chosen(option.id)}
            onClick={() => {
              setAnchor(null);
              if (option.id === "attr") setPicker(button.current);
              else onChange(option.id);
            }}
          >
            <MenuRow
              label={
                option.id === "attr" && attr
                  ? `Attribute: ${attrName(attr)}`
                  : option.label
              }
              detail={option.detail}
            />
          </MenuItem>
        ))}
      </Menu>
      <AttributePicker
        anchor={picker}
        keys={attrKeys}
        stories={storyKeys}
        selected={attr}
        onClose={() => setPicker(null)}
        onPick={(key) => {
          setPicker(null);
          onChange(`attr:${key}`);
        }}
      />
    </>
  );
}

ColourBy.propTypes = {
  lens: PropTypes.string,
  value: PropTypes.string.isRequired,
  attrKeys: PropTypes.array.isRequired,
  storyKeys: PropTypes.array,
  topicPage: PropTypes.bool,
  onChange: PropTypes.func.isRequired,
};

/**
 * The groupings a map can draw, as Map of names them (the design's four,
 * What the AI did marked New), each saying what it groups in `one` units.
 */
function mapOfOptions(one = "session") {
  return [
    {
      id: "want",
      label: "What users want",
      detail: `Every ${one}, grouped by what the user came to do`,
    },
    {
      id: "short",
      label: "Where AI falls short",
      detail: `Only ${one}s where something went wrong`,
    },
    {
      id: "feel",
      label: "How users feel",
      detail: `Only ${one}s where the user showed a feeling`,
    },
    {
      id: "did",
      label: "What the AI did",
      detail: `Every ${one}, grouped by the agent's own steps: tools, retries, hand-overs`,
      note: "New",
    },
  ];
}

/** Map of: the grouping a map that is not the hub's own draws. */
export function MapOf({ value, one, onChange }) {
  const [anchor, setAnchor] = useState(null);
  const options = mapOfOptions(one);
  const found = options.find((o) => o.id === value) ?? options[0];
  return (
    <>
      <ChoiceButton
        label="Map of"
        value={found.label}
        open={Boolean(anchor)}
        onClick={(event) => setAnchor(event.currentTarget)}
      />
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        MenuListProps={{ "aria-label": "Map of" }}
      >
        {options.map((option) => (
          <MenuItem
            key={option.id}
            selected={option.id === found.id}
            onClick={() => {
              setAnchor(null);
              if (option.id !== found.id) onChange(option.id);
            }}
          >
            <MenuRow
              label={option.label}
              detail={option.detail}
              note={option.note}
            />
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}

MapOf.propTypes = {
  value: PropTypes.string.isRequired,
  one: PropTypes.string,
  onChange: PropTypes.func.isRequired,
};

/**
 * What the map's Compare draws as its rings: last week, or the week before
 * one of the releases in the map's days ("Before Prompt v2.4"), which sets
 * the hub's Compare too.
 */
export function CompareWith({ releases, value, onChange }) {
  const [anchor, setAnchor] = useState(null);
  const current = releases.find((r) => r.id === value);
  const options = [
    {
      id: null,
      label: "Last week",
      detail: "The 7 days before the week shown",
    },
    ...releases.map((r) => ({
      id: r.id,
      label: `Before ${r.name}`,
      detail: `The week before ${r.name} was released`,
    })),
  ];
  return (
    <>
      <ChoiceButton
        label="Compare with"
        value={current ? `Before ${current.name}` : "Last week"}
        open={Boolean(anchor)}
        onClick={(event) => setAnchor(event.currentTarget)}
      />
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        MenuListProps={{ "aria-label": "Compare with" }}
      >
        {options.map((option) => (
          <MenuItem
            key={option.id ?? "week"}
            selected={(option.id ?? null) === (current?.id ?? null)}
            onClick={() => {
              setAnchor(null);
              onChange(option.id);
            }}
          >
            <MenuRow label={option.label} detail={option.detail} />
          </MenuItem>
        ))}
      </Menu>
    </>
  );
}

CompareWith.propTypes = {
  // The releases in the map's days: [{id, name, day}].
  releases: PropTypes.array.isRequired,
  value: PropTypes.string,
  onChange: PropTypes.func.isRequired,
};

/** "1 dot ≈ 90", or "12,480 sessions · 1 dot ≈ 90" off the hub, with what a
 * dot stands for in its tooltip. Nothing of the dots where one is a session,
 * as anybody takes it to be. */
export function DotScale({ meta, shown, total, hosted }) {
  const unit = meta.unit_label?.many ?? "sessions";
  const spp = meta.sessions_per_point ?? 1;
  const scale = spp > 1 ? `1 dot ≈ ${formatCount(spp)}` : "";
  let text = scale;
  if (!hosted && shown < total)
    text = `${compactCount(shown)} of ${compactCount(total)} ${unit}`;
  else if (!hosted)
    text = [`${formatCount(total)} ${unit}`, scale].filter(Boolean).join(" · ");
  else if (shown < total || !scale) return null;
  const refreshed = meta.refreshed_at
    ? WHEN.format(new Date(meta.refreshed_at))
    : "nightly";
  const tip = [
    meta.lens === "short" ? `Only ${unit} where something went wrong.` : null,
    dotWords(spp, meta.unit_label),
    spp > 1
      ? `small groups drawn with at least ${meta.min_dots ?? 10} dots`
      : null,
    `refreshed ${refreshed}`,
  ]
    .filter(Boolean)
    .join(" · ");
  return (
    <Tooltip title={tip} describeChild arrow>
      <Typography
        variant="s1"
        color="text.secondary"
        tabIndex={0}
        sx={{ whiteSpace: "nowrap", fontVariantNumeric: "tabular-nums" }}
      >
        {hosted ? `· ${scale}` : text}
      </Typography>
    </Tooltip>
  );
}

DotScale.propTypes = {
  meta: PropTypes.object.isRequired,
  shown: PropTypes.number.isRequired,
  total: PropTypes.number.isRequired,
  hosted: PropTypes.bool,
};

/** The seven steps of how the map is made, with a way to the groups'
 * settings. */
export function HowMapIsMade({ meta, popover, onSettings }) {
  const one = meta.unit_label?.one ?? "session";
  const unit = meta.unit_label?.many ?? "sessions";
  const spp = meta.sessions_per_point ?? 1;
  const least = `Small groups get at least ${meta.min_dots ?? 10} dots.`;
  const steps = [
    `Each ${one} gets a one-line summary: what the user wanted, what the AI did.`,
    "Each summary becomes a list of numbers that captures its meaning (an embedding).",
    "Similar summaries sit close. Near means alike; the axes have no units.",
    "The groups are the same as on Topics. The map only draws them.",
    "Refreshed nightly from the last 30 days, starting from yesterday’s layout, so groups stay put.",
    `New ${unit} are placed next to their group within about 15 minutes and drawn hollow until the nightly refresh.`,
    `${dotWords(spp, meta.unit_label)}.${spp > 1 ? ` ${least}` : ""}`,
  ];
  return (
    <CustomPopover
      open={popover.open}
      onClose={popover.onClose}
      arrow="top-right"
      slotProps={{
        paper: { role: "dialog", "aria-label": "How this map is made" },
      }}
      sx={{ width: 360, p: 2 }}
    >
      <Typography variant="m3" component="h2" sx={{ fontWeight: 600, mb: 1 }}>
        How this map is made
      </Typography>
      <Box
        component="ol"
        sx={{
          m: 0,
          pl: 2.25,
          display: "flex",
          flexDirection: "column",
          gap: 0.75,
          typography: "s1",
          color: "text.secondary",
        }}
      >
        {steps.map((step) => (
          <li key={step}>{step}</li>
        ))}
      </Box>
      {onSettings && (
        <>
          <Divider sx={{ mt: 1.5, mb: 1 }} />
          <ButtonBase
            onClick={() => {
              popover.onClose();
              onSettings();
            }}
            sx={{
              typography: "s1",
              color: "primary.main",
              "&:hover": { textDecoration: "underline" },
            }}
          >
            Group settings
          </ButtonBase>
        </>
      )}
    </CustomPopover>
  );
}

HowMapIsMade.propTypes = {
  meta: PropTypes.object.isRequired,
  popover: PropTypes.object.isRequired,
  onSettings: PropTypes.func,
};

/** The ⓘ that opens "How this map is made". */
export function HowButton({ popover }) {
  return (
    <Tooltip title="How this map is made" arrow>
      <IconButton
        size="small"
        aria-label="How this map is made"
        aria-haspopup="dialog"
        onClick={popover.onOpen}
      >
        <Iconify icon="solar:info-circle-linear" width={14} />
      </IconButton>
    </Tooltip>
  );
}

HowButton.propTypes = { popover: PropTypes.object.isRequired };

/** The map's ⋯: Show Other, Show suggested (`suggested`, on a map that has
 * suggested groups), Slow spin (3D only, never with reduced motion) and List
 * groups. */
export function MapMore({
  showOther,
  onShowOther,
  suggested = null,
  spin,
  onSpin,
  list,
  onList,
}) {
  const [anchor, setAnchor] = useState(null);
  const tick = (on) => (
    <Iconify
      icon="solar:check-read-linear"
      width={14}
      sx={{ visibility: on ? "visible" : "hidden", mr: 1 }}
    />
  );
  return (
    <>
      <Tooltip title="More" arrow>
        <IconButton
          size="small"
          aria-label="More map options"
          aria-haspopup="menu"
          onClick={(event) => setAnchor(event.currentTarget)}
        >
          <Iconify icon="solar:menu-dots-bold" width={14} />
        </IconButton>
      </Tooltip>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={() => setAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
        MenuListProps={{ "aria-label": "More map options" }}
      >
        <MenuItem
          role="menuitemcheckbox"
          aria-checked={showOther}
          onClick={() => {
            setAnchor(null);
            onShowOther(!showOther);
          }}
        >
          {tick(showOther)}
          Show Other
        </MenuItem>
        {suggested && (
          <MenuItem
            role="menuitemcheckbox"
            aria-checked={suggested.on}
            onClick={() => {
              setAnchor(null);
              suggested.set(!suggested.on);
            }}
          >
            {tick(suggested.on)}
            Show suggested
          </MenuItem>
        )}
        {spin && (
          <MenuItem
            role="menuitemcheckbox"
            aria-checked={spin.on}
            disabled={!spin.allowed}
            onClick={() => {
              setAnchor(null);
              onSpin(!spin.on);
            }}
          >
            {tick(spin.on)}
            Slow spin
          </MenuItem>
        )}
        <MenuItem
          role="menuitemcheckbox"
          aria-checked={list}
          onClick={() => {
            setAnchor(null);
            onList(!list);
          }}
        >
          {tick(list)}
          List groups
        </MenuItem>
      </Menu>
    </>
  );
}

MapMore.propTypes = {
  showOther: PropTypes.bool.isRequired,
  onShowOther: PropTypes.func.isRequired,
  // Whether they show, and what changes it: {on, set}.
  suggested: PropTypes.object,
  spin: PropTypes.object,
  onSpin: PropTypes.func.isRequired,
  list: PropTypes.bool.isRequired,
  onList: PropTypes.func.isRequired,
};

/** Up to three "Show me" links from the server (two on a card). */
export function ShowMe({ highlights, max = 3, onPick }) {
  const links = highlights.slice(0, max);
  if (!links.length) return null;
  return (
    <Stack
      direction="row"
      alignItems="baseline"
      flexWrap="wrap"
      columnGap={1.75}
      rowGap={0.5}
      sx={{ px: 1.5, pt: 1, pb: 0.5 }}
    >
      <Typography variant="s1" color="text.disabled">
        Show me
      </Typography>
      {links.map((link) => (
        <Tooltip key={link.id} title={link.text || ""} describeChild arrow>
          <ButtonBase
            onClick={() => onPick(link)}
            sx={{
              ...TEXT,
              color: "text.secondary",
              "&:hover": {
                color: "text.primary",
                textDecoration: "underline",
              },
              "&.Mui-focusVisible": {
                outline: "2px solid",
                outlineColor: "border.focus",
              },
            }}
          >
            {link.label}
          </ButtonBase>
        </Tooltip>
      ))}
    </Stack>
  );
}

ShowMe.propTypes = {
  highlights: PropTypes.array.isRequired,
  max: PropTypes.number,
  onPick: PropTypes.func.isRequired,
};

const SWATCH = {
  width: 9,
  height: 9,
  borderRadius: "50%",
  flexShrink: 0,
  boxSizing: "border-box",
};

function Swatch({ color, mark }) {
  const line = mark === "ring" ? "1.5px dashed" : "1.5px solid";
  if (mark) return <Box sx={{ ...SWATCH, border: line, borderColor: color }} />;
  return <Box sx={{ ...SWATCH, width: 8, height: 8, bgcolor: color }} />;
}

Swatch.propTypes = { color: PropTypes.string, mark: PropTypes.string };

const LEGEND_CUT = 30;
const cut = (text) =>
  text.length > LEGEND_CUT ? `${text.slice(0, LEGEND_CUT - 1).trim()}…` : text;

/**
 * The legend: the colours in use (click to show only one, Shift-click to
 * add, click again for all), the marks the map draws (regions, Suggested,
 * Other, Recent, Failing), a gradient for Day, and the "Near = similar"
 * note at the right, whose ⓘ opens how the map is made.
 */
export function MapLegend({ scale, marks, isolated, onIsolate, unit, onHow }) {
  return (
    <Stack
      direction="row"
      alignItems="center"
      flexWrap="wrap"
      columnGap={1.5}
      rowGap={0.5}
      sx={{ px: 1.5, py: 1 }}
    >
      {scale.kind === "ramp" && (
        <Stack direction="row" alignItems="center" gap={0.75}>
          <Typography variant="s1" color="text.secondary">
            {scale.ramp.first}
          </Typography>
          <Box
            aria-hidden="true"
            sx={{
              width: 96,
              height: 6,
              borderRadius: 1,
              background: `linear-gradient(90deg, ${scale.ramp.from}, ${scale.ramp.to})`,
            }}
          />
          <Typography variant="s1" color="text.secondary">
            {scale.ramp.last}
          </Typography>
        </Stack>
      )}
      {scale.items.map((item) => {
        const off = Boolean(isolated) && !isolated.has(item.value);
        const tip = [
          item.label,
          item.tip,
          item.story ? "the value the map's story is about" : null,
          item.sessions ? `${formatCount(item.sessions)} ${unit}` : null,
          "click to show only this, shift-click to add",
        ]
          .filter(Boolean)
          .join(" · ");
        return (
          <Tooltip key={String(item.value)} title={tip} describeChild>
            <ButtonBase
              aria-pressed={Boolean(isolated) && !off}
              data-story={item.story ? "true" : undefined}
              onClick={(event) => onIsolate(item.value, event.shiftKey)}
              sx={{
                gap: 0.75,
                ...TEXT,
                // The story's value is marked: its label reads strongest.
                color: item.story ? "text.primary" : "text.secondary",
                fontWeight: item.story ? 600 : undefined,
                opacity: off ? 0.4 : 1,
                "&:hover": { color: "text.primary" },
                "&.Mui-focusVisible": {
                  outline: "2px solid",
                  outlineColor: "border.focus",
                },
              }}
            >
              <Swatch color={item.color} />
              {cut(item.label)}
            </ButtonBase>
          </Tooltip>
        );
      })}
      {marks.map((mark) => (
        <Tooltip key={mark.id} title={mark.tip ?? ""} describeChild>
          <Stack
            direction="row"
            alignItems="center"
            gap={0.75}
            tabIndex={mark.tip ? 0 : undefined}
          >
            <Swatch color={mark.color} mark={mark.mark} />
            <Typography variant="s1" color="text.secondary" noWrap>
              {mark.label}
            </Typography>
          </Stack>
        </Tooltip>
      ))}
      <Box sx={{ flex: 1 }} />
      <Stack direction="row" alignItems="center" gap={0.25}>
        <Typography variant="s1" color="text.secondary">
          Near = similar
        </Typography>
        <Tooltip
          title="Position = how similar conversations are. Axes have no units."
          arrow
        >
          <IconButton
            size="small"
            aria-label="Position = how similar conversations are. Axes have no units. How this map is made"
            onClick={onHow}
          >
            <Iconify icon="solar:info-circle-linear" width={13} />
          </IconButton>
        </Tooltip>
      </Stack>
    </Stack>
  );
}

MapLegend.propTypes = {
  scale: PropTypes.object.isRequired,
  marks: PropTypes.array.isRequired,
  isolated: PropTypes.instanceOf(Set),
  onIsolate: PropTypes.func.isRequired,
  unit: PropTypes.string.isRequired,
  onHow: PropTypes.func.isRequired,
};

const NAME_CELL = {
  overflow: "hidden",
  textOverflow: "ellipsis",
  whiteSpace: "nowrap",
};
const NUMBER_CELL = { color: "text.secondary", textAlign: "right" };

/**
 * The groups as a list (⋯ › List groups): by size, with each one's size,
 * share unresolved and change from last week. Arrows move, Enter or a
 * click opens the group, Esc closes the list.
 */
export function GroupList({ groups, onPick, onClose }) {
  const rows = useMemo(
    () =>
      groups
        .filter((g) => (g.topic.size ?? 0) > 0)
        .sort((a, b) => b.topic.size - a.topic.size),
    [groups],
  );
  // The list opens from the ⋯ menu, which hands focus back to its button
  // as it closes: focus moves into the list after that, so the arrows work
  // at once.
  const listRef = useRef(null);
  useEffect(() => {
    const id = setTimeout(() => {
      listRef.current?.querySelector("[role=option]")?.focus();
    }, 0);
    return () => clearTimeout(id);
  }, []);
  const move = (event) => {
    const items = [...event.currentTarget.querySelectorAll("[role=option]")];
    const at = items.indexOf(document.activeElement);
    const last = items.length - 1;
    if (event.key === "ArrowDown") items[Math.min(last, at + 1)]?.focus();
    else if (event.key === "ArrowUp") items[Math.max(0, at - 1)]?.focus();
    else if (event.key === "Escape") onClose();
    else return;
    event.preventDefault();
    event.stopPropagation();
  };
  return (
    <Box
      ref={listRef}
      role="listbox"
      aria-label="Groups"
      onKeyDown={move}
      sx={{
        position: "absolute",
        left: 12,
        top: 12,
        bottom: 12,
        zIndex: 3,
        width: 320,
        maxWidth: "calc(100% - 24px)",
        overflowY: "auto",
        p: 0.5,
        bgcolor: "background.paper",
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        boxShadow: (t) => t.customShadows?.dropdown,
      }}
    >
      {rows.map((group) => {
        const { size, outcomeMix } = group.topic;
        // A group with no outcomes read yet says so, never "0%".
        const mixed = Object.values(outcomeMix ?? {}).some((n) => n > 0);
        const bad = mixed && size ? outcomeMix.unresolved / size : null;
        const unresolved = bad == null ? "–" : formatPercent(bad);
        const change = sizeChange(group.topic)?.label ?? "–";
        return (
          <ButtonBase
            key={group.topic.id}
            role="option"
            aria-selected={false}
            title={`${groupName(group.topic)} · ${formatCount(size)} · ${unresolved} unresolved · ${change}`}
            onClick={() => onPick(group.topic.id)}
            sx={{
              display: "grid",
              gridTemplateColumns: "minmax(0,1fr) 56px 44px 48px",
              gap: 1,
              width: "100%",
              px: 1,
              py: 0.75,
              borderRadius: 0.5,
              textAlign: "left",
              ...TEXT,
              "&:hover, &.Mui-focusVisible": { bgcolor: "action.hover" },
            }}
          >
            <Box component="span" sx={NAME_CELL}>
              {groupName(group.topic)}
            </Box>
            <Box component="span" sx={NUMBER_CELL}>
              {compactCount(size)}
            </Box>
            <Box component="span" sx={NUMBER_CELL}>
              {unresolved}
            </Box>
            <Box component="span" sx={NUMBER_CELL}>
              {change}
            </Box>
          </ButtonBase>
        );
      })}
    </Box>
  );
}

GroupList.propTypes = {
  groups: PropTypes.array.isRequired,
  onPick: PropTypes.func.isRequired,
  onClose: PropTypes.func.isRequired,
};
