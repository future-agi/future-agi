import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  ButtonBase,
  ClickAwayListener,
  Divider,
  IconButton,
  Link,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { scoredWithText } from "./scoredWithText";
import { driftLabel, olderRunsOf } from "./evalVersionText";
import { claimedResultSurfaceShown } from "../../resultSurfaceGate";
import DirectionIcon from "src/sections/common/Metrics/DirectionIcon";
import { isMenuKey } from "src/sections/common/ux/oneview/HeaderMenu";

const ICON = {
  output: { icon: "solar:document-text-linear", color: "text.secondary" },
  eval: {
    icon: "solar:check-circle-linear",
    color: "info.success",
  },
  human: { icon: "solar:pen-2-linear", color: "text.secondary" },
  preference: { icon: "solar:scale-linear", color: "text.secondary" },
  system: { icon: "solar:stopwatch-linear", color: "text.secondary" },
};

const SYSTEM_ICON = {
  "ops:cost": "solar:dollar-linear",
  "ops:tokens": "solar:hashtag-linear",
  "agent:steps": "solar:branching-paths-up-linear",
};

// Open on hover or focus, and on activation so touch users need not hold.
function HeaderDetail({ label, explanation, children }) {
  const [open, setOpen] = useState(false);
  const close = () => setOpen(false);
  return (
    <ClickAwayListener onClickAway={close}>
      <Box component="span" sx={{ display: "inline-flex", flexShrink: 0 }}>
        <CustomTooltip
          show
          describeChild
          placement="top"
          arrow
          title={explanation}
          open={open}
          onOpen={() => setOpen(true)}
          onClose={close}
        >
          <ButtonBase
            aria-label={label}
            disableRipple
            onClick={() => setOpen(true)}
            onBlur={close}
            sx={{
              gap: 0.5,
              px: 0.25,
              minHeight: 20,
              borderRadius: 0.5,
              typography: "s3",
              color: "text.secondary",
              "&:hover": { bgcolor: "action.hover" },
              "&.Mui-focusVisible": {
                outline: "2px solid",
                outlineColor: "primary.main",
              },
            }}
          >
            {children}
          </ButtonBase>
        </CustomTooltip>
      </Box>
    </ClickAwayListener>
  );
}
HeaderDetail.propTypes = {
  label: PropTypes.string.isRequired,
  explanation: PropTypes.string.isRequired,
  children: PropTypes.node.isRequired,
};

/** "Eval versions differ: v2 (#1A) vs v3 (#9A, #9B)". */
export function versionsDifferText(versions, runLabels) {
  const byVersion = new Map();
  Object.entries(versions ?? {}).forEach(([runId, v]) => {
    const key = v ?? "unknown";
    if (!byVersion.has(key)) byVersion.set(key, []);
    byVersion.get(key).push(runLabels?.[runId] ?? "run");
  });
  return `Eval versions differ: ${[...byVersion.entries()]
    .map(([v, labels]) => `${v} (${labels.join(", ")})`)
    .join(" vs ")}`;
}

/**
 * Results grid group header (one metric, or Output / Preference):
 * icon · name · direction · eval version · amber dot when the runs used
 * different eval versions · ⋮ menu. Rendered by CustomExperimentGroupHeader.
 */
const ResultGroupHeader = ({ group, onMenu }) => {
  const [anchor, setAnchor] = useState(null);
  const [point, setPoint] = useState(null);
  // The grid keeps this header while its menu is open.
  const menuOpen = !!anchor || !!point;
  useEffect(() => {
    if (!menuOpen) return undefined;
    onMenu?.(true);
    return () => onMenu?.(false);
  }, [menuOpen, onMenu]);
  const btnRef = useRef(null);
  const rootRef = useRef(null);
  const hasItems = (group.menuItems ?? []).length > 0;
  // One view: right-click opens THIS menu. A native listener, so AG Grid's
  // own header context menu (it listens on the header cell, natively)
  // never opens a second one.
  useEffect(() => {
    const el = rootRef.current;
    if (!el || !hasItems) return undefined;
    const onCtx = (e) => {
      e.preventDefault();
      e.stopPropagation();
      setPoint({ top: e.clientY, left: e.clientX });
    };
    el.addEventListener("contextmenu", onCtx);
    return () => el.removeEventListener("contextmenu", onCtx);
  }, [hasItems]);
  const icon =
    group.kind === "system"
      ? {
          icon: SYSTEM_ICON[group.key] ?? ICON.system.icon,
          color: "text.secondary",
        }
      : ICON[group.kind] ?? ICON.output;
  const { def, boardRun } = group;
  // These are the normalized yellow bands used by heatColor for scores,
  // not the evaluator's independent pass threshold.
  const yellowBand =
    boardRun &&
    (group.kind === "eval" || group.kind === "human") &&
    def?.output_type === "score"
      ? def.higher_is_better === true
        ? "0.60 to below 0.80"
        : def.higher_is_better === false
          ? "0.40 to below 0.60"
          : null
      : null;
  const version =
    group.kind === "eval" && !group.versionsDiffer
      ? Object.values(group.versions ?? {})[0] ?? def?.version
      : null;
  const items = group.menuItems ?? [];
  // W1-3: a run in view scored with an older version than the template's.
  const older =
    claimedResultSurfaceShown("exp.results.evalVersionImpact") &&
    group.kind === "eval" &&
    group.latestVersion
      ? olderRunsOf(
          {
            versions: group.versions,
            latest_version: group.latestVersion,
            outdated_runs: group.def?.outdated_runs,
          },
          group.runLabels,
        )
      : [];

  return (
    <Stack
      direction="row"
      alignItems="center"
      gap={boardRun ? 0.5 : 0.75}
      sx={{
        width: "100%",
        minWidth: 0,
        ...(boardRun && { flexWrap: "wrap", rowGap: 0.25, py: 0.5 }),
      }}
      ref={rootRef}
      onClick={(e) => e.stopPropagation()}
      onKeyDown={(e) => {
        if (!items.length || !isMenuKey(e)) return;
        e.preventDefault();
        e.stopPropagation();
        setAnchor(btnRef.current);
      }}
    >
      {!boardRun && (
        <Iconify
          icon={icon.icon}
          width={16}
          sx={{ color: icon.color, flexShrink: 0 }}
        />
      )}
      <CustomTooltip
        show
        size="small"
        placement="top"
        arrow
        title={
          group.kind === "eval" && group.scoredWith
            ? scoredWithText(
                group.name,
                group.versions,
                group.scoredWith,
                group.runLabels,
              )
            : group.name
        }
      >
        <Typography
          fontWeight={600}
          fontSize="12px"
          color="text.secondary"
          sx={{
            lineHeight: "14px",
            ...(boardRun
              ? {
                  // Accessory controls get their own line instead of
                  // competing with the title for the same column width.
                  flexBasis: "100%",
                  minWidth: 0,
                  whiteSpace: "normal",
                  overflowWrap: "anywhere",
                }
              : {
                  minWidth: "min-content",
                  display: "-webkit-box",
                  WebkitLineClamp: 2,
                  WebkitBoxOrient: "vertical",
                  overflow: "hidden",
                  wordBreak: "normal",
                  overflowWrap: "normal",
                }),
          }}
        >
          {group.name}
        </Typography>
      </CustomTooltip>
      {def && group.kind !== "preference" && (
        <DirectionIcon higherIsBetter={def.higher_is_better ?? null} />
      )}
      {version &&
        !older.length &&
        (boardRun ? (
          <HeaderDetail
            label={`Evaluator version ${version}`}
            explanation="Version of the evaluator used for this run."
          >
            <Box component="span" sx={{ textDecoration: "underline dotted" }}>
              {version}
            </Box>
          </HeaderDetail>
        ) : (
          <Typography
            typography="s3"
            color="text.disabled"
            sx={{ flexShrink: 0, fontVariantNumeric: "tabular-nums" }}
          >
            {version}
          </Typography>
        ))}
      {yellowBand && (
        <HeaderDetail
          label={`${group.name} score shading`}
          explanation={`Yellow marks scores from ${yellowBand}. Shading does not mark a pass or fail.`}
        >
          <Box
            component="span"
            aria-hidden
            sx={{
              width: 10,
              height: 10,
              bgcolor: "var(--score-yellow)",
              border: 1,
              borderColor: "divider",
              borderRadius: 0.5,
            }}
          />
          Shading
        </HeaderDetail>
      )}
      {older.length > 0 && (
        <CustomTooltip
          show
          size="small"
          placement="top"
          arrow
          title={`${group.name} ${group.latestVersion} available · See changes`}
        >
          <Link
            component="button"
            type="button"
            typography="s3"
            underline="hover"
            data-testid="eval-version-drift"
            disabled={!group.onSeeChanges}
            onClick={(e) => {
              e.stopPropagation();
              group.onSeeChanges?.();
            }}
            sx={{
              flexShrink: 0,
              whiteSpace: "nowrap",
              color: "amber.700",
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {version
              ? driftLabel(version, group.latestVersion)
              : `${group.latestVersion} available`}
          </Link>
        </CustomTooltip>
      )}
      {group.mixedVersions && (
        <Typography
          typography="s3"
          color="text.secondary"
          data-testid="eval-mixed-versions"
          sx={{ flexShrink: 0 }}
        >
          mixed versions
        </Typography>
      )}
      {group.versionsDiffer && (
        <CustomTooltip
          show
          size="small"
          placement="top"
          arrow
          title={versionsDifferText(group.versions, group.runLabels)}
        >
          <Box
            aria-label="Eval versions differ"
            sx={{
              width: 7,
              height: 7,
              borderRadius: "50%",
              bgcolor: "amber.500",
              flexShrink: 0,
            }}
          />
        </CustomTooltip>
      )}
      <Box sx={{ flex: 1 }} />
      {items.length > 0 && (
        <IconButton
          ref={btnRef}
          size="small"
          aria-label={`${group.name} menu`}
          aria-haspopup="menu"
          onClick={(e) => setAnchor(e.currentTarget)}
          sx={{ p: 0.25, color: "text.secondary" }}
        >
          <Iconify icon="solar:menu-dots-vertical-linear" width={16} />
        </IconButton>
      )}
      <Menu
        anchorEl={point ? undefined : anchor}
        anchorReference={point ? "anchorPosition" : "anchorEl"}
        anchorPosition={point ?? undefined}
        open={menuOpen}
        onClose={() => {
          setAnchor(null);
          setPoint(null);
        }}
        slotProps={{ paper: { sx: { minWidth: 240 } } }}
      >
        {items.map((item, i) => [
          item.divider && i > 0 ? <Divider key={`d-${i}`} /> : null,
          item.heading ? (
            <Typography
              key={`h-${item.label}`}
              typography="s3"
              color="text.disabled"
              sx={{
                px: 2,
                pt: 1,
                pb: 0.5,
                display: "block",
              }}
            >
              {item.label}
            </Typography>
          ) : (
            <MenuItem
              key={item.label}
              disabled={item.disabled}
              selected={item.selected}
              onClick={() => {
                if (item.keepOpen) {
                  item.onClick?.();
                  return;
                }
                setAnchor(null);
                setPoint(null);
                item.onClick?.();
              }}
            >
              <ListItemIcon sx={{ minWidth: 28 }}>
                {item.icon && <Iconify icon={item.icon} width={14} />}
              </ListItemIcon>
              <ListItemText
                primary={item.label}
                secondary={item.secondary}
                sx={{
                  "& .MuiListItemText-secondary": { whiteSpace: "normal" },
                }}
                primaryTypographyProps={{ typography: "s1" }}
                secondaryTypographyProps={{ typography: "s3" }}
              />
              {item.selected && (
                <Iconify
                  icon="solar:check-linear"
                  width={14}
                  sx={{ color: "primary.main", ml: 1 }}
                />
              )}
            </MenuItem>
          ),
        ])}
      </Menu>
    </Stack>
  );
};

ResultGroupHeader.propTypes = {
  /** Told when the header's own menu opens (true) and closes (false). */
  onMenu: PropTypes.func,
  group: PropTypes.shape({
    key: PropTypes.string,
    kind: PropTypes.string,
    name: PropTypes.string,
    def: PropTypes.object,
    boardRun: PropTypes.bool,
    versions: PropTypes.object,
    versionsDiffer: PropTypes.bool,
    latestVersion: PropTypes.string,
    onSeeChanges: PropTypes.func,
    mixedVersions: PropTypes.bool,
    scoredWith: PropTypes.object,
    runLabels: PropTypes.object,
    menuItems: PropTypes.array,
  }).isRequired,
};

export default ResultGroupHeader;
