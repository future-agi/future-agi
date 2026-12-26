import React, {
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import PropTypes from "prop-types";
import { useNavigate } from "react-router-dom";
import { Box, Button, IconButton, Stack } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import RouterLink from "src/routes/components/router-link";
import { useRegisterCommands } from "src/sections/common/CommandPalette/commandRegistry";
import KeyHintTooltip from "../KeyHintTooltip";
import { ItemsMenu } from "./MenuItems";
import { ACTION_GAP, fitActions, primaryCount } from "./fitActions";

// Latest actions per surface, so a ContextMenu can reuse the same list.
const registry = new Map();

/** The ActionBar actions currently mounted for a surface (flattened). */
export const actionsFor = (surface) => registry.get(surface) ?? [];

// How soon after an unfold a narrower room counts as the unfold not
// fitting where it went (a neighbour answering in the next frame), rather
// than a person's change.
const UNFOLD_SETTLE_MS = 1000;

const flatten = (actions) =>
  (actions ?? []).flatMap((a) =>
    a.menu?.length
      ? a.menu.map((m) => ({
          ...m,
          label: `${a.label}: ${m.label}`,
          parent: a.id,
        }))
      : [a],
  );

function ActionButton({ action, compact, onOpenMenu, measure = false }) {
  const a = action;
  const iconOnly = compact || a.variant === "icon";
  const variant =
    a.variant === "primary"
      ? "contained"
      : a.variant === "outlined"
        ? "outlined"
        : "text";
  const pressed = a.toggle ? Boolean(a.toggle.on) : undefined;
  const common = {
    disabled: Boolean(a.disabled),
    "aria-pressed": pressed,
    "aria-haspopup": a.menu?.length ? "menu" : undefined,
    "data-action": a.id,
    tabIndex: measure ? -1 : undefined,
    ...(a.href && !a.disabled && !a.menu?.length
      ? { component: RouterLink, href: a.href }
      : {}),
    onClick: (e) => {
      if (measure) return;
      if (a.menu?.length) onOpenMenu?.(a, e.currentTarget);
      else a.run?.(e);
    },
  };
  const toggleSx = pressed
    ? { bgcolor: "action.selected", color: "text.primary" }
    : {};
  let node;
  if (iconOnly && a.icon) {
    node = (
      <IconButton
        size="small"
        aria-label={a.label}
        {...common}
        sx={{ color: "text.secondary", ...toggleSx }}
      >
        <Iconify icon={a.icon} width={16} />
      </IconButton>
    );
  } else {
    node = (
      <Button
        size="small"
        variant={variant}
        color={a.variant === "primary" ? "primary" : "inherit"}
        startIcon={a.icon ? <Iconify icon={a.icon} width={14} /> : undefined}
        endIcon={
          a.menu?.length ? (
            <Iconify icon="solar:alt-arrow-down-linear" width={14} />
          ) : undefined
        }
        {...common}
        sx={{
          typography: "s2",
          whiteSpace: "nowrap",
          minWidth: 0,
          flexShrink: 0,
          ...(a.variant === "primary"
            ? {}
            : { color: "text.secondary", borderColor: "divider" }),
          ...toggleSx,
        }}
      >
        {a.label}
      </Button>
    );
  }
  if (measure) return node;
  if (a.disabled && a.reason)
    return (
      <CustomTooltip show size="small" title={a.reason}>
        <span style={{ display: "inline-flex" }}>{node}</span>
      </CustomTooltip>
    );
  if (a.shortcut || iconOnly)
    return (
      <KeyHintTooltip title={a.label} action={a.shortcut ?? undefined}>
        {node}
      </KeyHintTooltip>
    );
  return node;
}

ActionButton.propTypes = {
  action: PropTypes.object.isRequired,
  compact: PropTypes.bool,
  onOpenMenu: PropTypes.func,
  measure: PropTypes.bool,
};

/**
 * ActionBar — the priority-plus toolbar (ONE-VIEW-SPEC §3.6): calm at 1280,
 * complete everywhere. Measures itself; shows actions in their declared
 * order while they fit; the lowest priority first drops its label (when
 * `hideLabelBelow` allows) and then folds into `More ▾`; priority 1 never
 * overflows. Every action (shown or folded, menu items included) is in ⌘K
 * by its label (group `Actions`).
 *
 * Props: `{surface, actions: Action[], moreLabel = "More", moreExtras?:
 * Action[], sx?}`. `moreExtras`: entries `More ▾` carries after the actions
 * it folds (a page setting whose own control has no room in its row). They
 * are not the bar's actions: never in the row, not measured or fitted, not
 * in ⌘K; `More ▾` shows while there is one.
 * Action: `{id, label, icon?, priority: 1|2|3|4, variant?: "primary" |
 * "outlined" | "text" | "icon", shortcut? (keymap action), run?, href?,
 * disabled?, reason?, menu?: Action[], toggle?: {on}, render?: () => node,
 * hideLabelBelow?: px}`
 */
export default function ActionBar({
  surface,
  actions,
  moreLabel = "More",
  moreExtras,
  sx,
}) {
  const navigate = useNavigate();
  const list = useMemo(() => (actions ?? []).filter(Boolean), [actions]);
  // Kept out of `list`: their coming and going changes no measured width
  // and no fit key, so it never resets the hold below.
  const extras = (moreExtras ?? []).filter(Boolean);
  const moreAnyway = extras.length > 0;
  const boxRef = useRef(null);
  const measureRef = useRef(null);
  const [available, setAvailable] = useState(null);
  const [widths, setWidths] = useState({});
  const [moreWidth, setMoreWidth] = useState(72);
  const [menu, setMenu] = useState(null); // {anchor, actionId?}; no id = More

  if (import.meta.env?.DEV && primaryCount(list) > 1)
    // eslint-disable-next-line no-console
    console.warn(
      `ActionBar "${surface}": more than one primary action (P3: one primary per region).`,
    );

  // Available width.
  useLayoutEffect(() => {
    const el = boxRef.current;
    if (!el) return undefined;
    const read = () =>
      setAvailable(Math.floor(el.getBoundingClientRect().width));
    read();
    if (typeof ResizeObserver === "undefined") return undefined;
    const ro = new ResizeObserver(read);
    ro.observe(el);
    return () => ro.disconnect();
  }, []);

  // Natural widths (label and icon-only) of every action, and of `More`.
  const measureKey = list
    .map(
      (a) =>
        `${a.id}:${a.label}:${a.icon ?? ""}:${a.variant ?? ""}:${Boolean(a.menu?.length)}:${Boolean(a.render)}`,
    )
    .join("|");
  useLayoutEffect(() => {
    const root = measureRef.current;
    if (!root) return;
    const next = {};
    root.querySelectorAll("[data-measure-id]").forEach((el) => {
      const id = el.getAttribute("data-measure-id");
      const kind = el.getAttribute("data-measure-kind");
      next[id] = {
        ...(next[id] ?? {}),
        [kind]: Math.ceil(el.getBoundingClientRect().width),
      };
    });
    setWidths((cur) => {
      const merged = { ...next };
      // Custom `render` actions are measured where they show (never mounted
      // twice: a ViewMenu must not register its commands twice).
      boxRef.current?.querySelectorAll("[data-render-id]").forEach((el) => {
        const id = el.getAttribute("data-render-id");
        merged[id] = { full: Math.ceil(el.getBoundingClientRect().width) };
      });
      list.forEach((a) => {
        if (a.render && !merged[a.id] && cur[a.id]) merged[a.id] = cur[a.id];
      });
      return JSON.stringify(merged) === JSON.stringify(cur) ? cur : merged;
    });
    const more = root.querySelector("[data-measure-more]");
    if (more) setMoreWidth(Math.ceil(more.getBoundingClientRect().width));
  });

  const raw = useMemo(
    () =>
      available == null
        ? { shown: list.map((a) => a.id), compact: [], overflow: [] }
        : fitActions(list, widths, available, { moreWidth, more: moreAnyway }),
    [list, widths, available, moreWidth, moreAnyway],
  );

  // A neighbour that takes room when this bar shows more and gives it back
  // when it shows less (a switch that shows only beside what the bar shows
  // now) would trade the room with the bar every frame. An unfold that, at
  // once and with the window unchanged, no longer fits is held back: while
  // the bar has no more room than that unfold was picked at, it keeps the
  // layout it folded back to (the rest stays in More).
  const [hold, setHold] = useState(null); // {width, count, viewport, fit}
  const lastRef = useRef(null); // {available, count, grew, at, viewport}
  const viewport = typeof window === "undefined" ? 0 : window.innerWidth;
  const fit =
    hold &&
    available != null &&
    available <= hold.width &&
    viewport === hold.viewport &&
    raw.shown.length >= hold.count
      ? hold.fit
      : raw;
  useLayoutEffect(() => {
    if (available == null) return;
    const last = lastRef.current;
    const count = fit.shown.length;
    if (last && last.available === available && last.count === count) return;
    const at = Date.now();
    if (hold && (available > hold.width || viewport !== hold.viewport))
      setHold(null);
    else if (
      last?.grew &&
      available < last.available &&
      count < last.count &&
      at - last.at <= UNFOLD_SETTLE_MS &&
      viewport === last.viewport
    )
      setHold({ width: last.available, count: last.count, viewport, fit });
    lastRef.current = {
      available,
      count,
      grew: Boolean(last) && count > last.count,
      at,
      viewport,
    };
  }, [available, fit, hold, viewport]);
  // New actions are fitted afresh.
  useLayoutEffect(() => {
    lastRef.current = null;
    setHold(null);
  }, [measureKey]);

  const run = (a, e) => {
    if (a.disabled) return;
    if (a.run) a.run(e);
    else if (a.href) navigate(a.href);
  };

  useEffect(() => {
    registry.set(surface, flatten(list));
    return () => {
      if (registry.get(surface)) registry.delete(surface);
    };
  }, [surface, list]);

  useRegisterCommands(
    `${surface}.actions`,
    flatten(list)
      .filter((a) => a.run || a.href)
      .map((a) => ({
        id: `${surface}.action.${a.parent ? `${a.parent}.` : ""}${a.id}`,
        group: "Actions",
        label: a.label,
        keywords: a.keywords,
        icon: a.icon,
        shortcut: a.shortcut,
        run: () => run(a),
        when: () => !a.disabled,
      })),
    [measureKey, list.map((a) => `${a.disabled}`).join("")],
  );

  const byId = new Map(list.map((a) => [a.id, a]));
  const compact = new Set(fit.compact);
  const overflow = fit.overflow.map((id) => byId.get(id)).filter(Boolean);
  // A More row for an action (a toggle shows its check mark).
  const itemOf = (a) => ({
    id: a.id,
    label: a.label,
    icon: a.icon,
    shortcut: a.shortcut,
    checked: a.toggle ? Boolean(a.toggle.on) : undefined,
    toggle: Boolean(a.toggle),
    disabled: a.disabled,
    secondary: a.disabled ? a.reason : undefined,
    run: (e) => run(a, e),
  });
  // A `moreExtras` row may also be a divider, a danger row (kept last) or
  // carry its own second line.
  const extraOf = (a) =>
    a.divider
      ? { divider: true }
      : {
          ...itemOf(a),
          danger: a.danger,
          secondary: a.disabled ? a.reason : a.secondary,
        };
  const moreItems = overflow.flatMap((a) =>
    a.menu?.length
      ? [
          { divider: true },
          ...a.menu.map((m) => ({
            id: `${a.id}.${m.id}`,
            label: `${a.label}: ${m.label}`,
            icon: m.icon ?? a.icon,
            shortcut: m.shortcut,
            disabled: m.disabled,
            secondary: m.disabled ? m.reason : undefined,
            run: (e) => run(m, e),
          })),
          { divider: true },
        ]
      : [itemOf(a)],
  );
  // What More carries besides the folded actions, after them.
  if (moreAnyway) moreItems.push({ divider: true }, ...extras.map(extraOf));

  // Store only which menu is open. Rows, permissions and handlers can change
  // while it stays open; keeping a snapshot of items leaves old disabled
  // reasons (or old enabled actions) behind after the toolbar has updated.
  const menuItems =
    menu?.actionId != null
      ? (byId.get(menu.actionId)?.menu ?? []).map(({ reason, ...m }) => ({
          ...m,
          // As in More, the reason is the row's second line. Passing it on as
          // `reason` too would add a tooltip that renames the row to the
          // reason alone ("Add rows first"), hiding which action it is.
          secondary: m.disabled ? reason : m.secondary,
          run: (e) => run(m, e),
        }))
      : moreItems;

  return (
    <Box
      ref={boxRef}
      data-action-bar={surface}
      sx={{ flex: 1, minWidth: 0, position: "relative", ...sx }}
    >
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="flex-end"
        gap={`${ACTION_GAP}px`}
        sx={{ minWidth: 0, overflow: "hidden" }}
      >
        {list
          .filter((a) => fit.shown.includes(a.id))
          .map((a) =>
            a.render ? (
              <Box
                key={a.id}
                data-render-id={a.id}
                sx={{ display: "inline-flex", flexShrink: 0 }}
              >
                {a.render()}
              </Box>
            ) : (
              <ActionButton
                key={a.id}
                action={a}
                compact={compact.has(a.id)}
                onOpenMenu={(act, anchor) =>
                  setMenu({
                    anchor,
                    actionId: act.id,
                  })
                }
              />
            ),
          )}
        {(overflow.length > 0 || moreAnyway) && (
          <CustomTooltip
            show
            size="small"
            title="More actions"
            disableInteractive
          >
            <Button
              size="small"
              color="inherit"
              aria-haspopup="menu"
              aria-label="More actions"
              onClick={(e) => setMenu({ anchor: e.currentTarget })}
              endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
              sx={{
                typography: "s2",
                color: "text.secondary",
                minWidth: 0,
                flexShrink: 0,
              }}
            >
              {moreLabel}
            </Button>
          </CustomTooltip>
        )}
      </Stack>
      {/* Off-screen measuring row: every action as label and as icon. */}
      <Stack
        ref={measureRef}
        aria-hidden
        direction="row"
        gap={1}
        sx={{
          position: "absolute",
          visibility: "hidden",
          pointerEvents: "none",
          top: 0,
          left: 0,
          height: 0,
          overflow: "hidden",
          whiteSpace: "nowrap",
        }}
      >
        {list.map((a) => (
          <React.Fragment key={a.id}>
            {!a.render && (
              <Box
                data-measure-id={a.id}
                data-measure-kind="full"
                sx={{ display: "inline-flex" }}
              >
                <ActionButton action={a} measure />
              </Box>
            )}
            {a.icon && !a.render && (
              <Box
                data-measure-id={a.id}
                data-measure-kind="icon"
                sx={{ display: "inline-flex" }}
              >
                <ActionButton action={a} compact measure />
              </Box>
            )}
          </React.Fragment>
        ))}
        <Box data-measure-more sx={{ display: "inline-flex" }}>
          <Button
            size="small"
            tabIndex={-1}
            endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
            sx={{ typography: "s2", minWidth: 0 }}
          >
            {moreLabel}
          </Button>
        </Box>
      </Stack>
      <ItemsMenu
        open={Boolean(menu)}
        anchorEl={menu?.anchor}
        onClose={() => setMenu(null)}
        items={menuItems}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      />
    </Box>
  );
}

ActionBar.propTypes = {
  surface: PropTypes.string.isRequired,
  actions: PropTypes.arrayOf(PropTypes.object).isRequired,
  moreLabel: PropTypes.string,
  moreExtras: PropTypes.arrayOf(PropTypes.object),
  sx: PropTypes.object,
};

export { ActionBar };
