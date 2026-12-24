import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Checkbox,
  Collapse,
  FormControlLabel,
  IconButton,
  MenuItem,
  Popover,
  Select,
  Stack,
  Switch,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import { fmtCost, fmtMs } from "src/sections/common/format/fmt";
import { RailDot } from "./TaskRail";
import {
  MAX_LANES,
  RAN_NOT_SCORED,
  dotOf,
  matrixTrialRanUnscored,
} from "./workspaceModel";

export const LANE_SORTS = [
  { value: "matrix", label: "Matrix order" },
  { value: "score", label: "Score" },
  { value: "cost", label: "Cost" },
  { value: "time", label: "Time" },
];

const mean = (xs) => {
  const v = (xs ?? []).filter(Number.isFinite);
  return v.length ? v.reduce((a, b) => a + b, 0) / v.length : null;
};
const passOf = (cell) => (cell?.trials ?? []).filter((t) => t === 1 || t === true).length;

/** Lane order for a sort (baseline stays first). */
export function sortLaneIds(ids, sort, cells) {
  const [base, ...rest] = ids;
  const key = {
    score: (id) => -passOf(cells?.[id]),
    cost: (id) => mean(cells?.[id]?.cost_usd) ?? Infinity,
    time: (id) => mean(cells?.[id]?.wall_ms) ?? Infinity,
  }[sort];
  if (!key) return ids;
  return [base, ...[...rest].sort((a, b) => key(a) - key(b))];
}

const TRIAL_WORD = {
  1: "passed",
  0: "failed",
  error: "errored · counted as a fail",
  infra: "didn't run",
};

/**
 * `Edit lanes ▾`: one row per run in the selection (colour, label + name,
 * its result on this task, expand to its trials), `Sort lanes`, the 4-lane
 * cap with its reason, and `Production · chat-1052` when the task came from
 * production. Changes apply at once (URL `runs`).
 */
export default function LanePicker({
  runs,
  laneIds,
  cells,
  onChange,
  sort,
  onSort,
  sourceRef,
  productionId,
  onCards,
  blind,
  blindOn,
  onBlind,
  phone = false,
}) {
  const dialogId = useId();
  const [anchor, setAnchor] = useState(null);
  const [open, setOpen] = useState({});
  const close = () => setAnchor(null);
  const target = phone ? { minWidth: 44, minHeight: 44 } : {};
  const wrap = phone ? { whiteSpace: "normal", overflowWrap: "anywhere" } : {};
  const paperLimit = {
    maxWidth: "calc(100vw - 32px)",
    maxHeight: "calc(100dvh - 32px)",
  };
  // IT-R2 G4 P9: any 2–4 runs; the baseline is not pinned (unpicking it
  // makes the next lane the baseline). With 4 shown, picking another takes
  // the last lane's place (the tooltip says which).
  const toggle = (id) => {
    if (laneIds.includes(id)) {
      if (laneIds.length <= 1) return;
      onChange(laneIds.filter((x) => x !== id));
    } else if (laneIds.length < MAX_LANES) onChange([...laneIds, id]);
    else onChange([...laneIds.slice(0, -1), id]);
  };
  const full = laneIds.length >= MAX_LANES;
  const lastLabel = runs.find(
    (r) => r.run_id === laneIds[laneIds.length - 1],
  )?.label;
  return (
    <>
      <CustomTooltip
        describeChild
        show
        size="small"
        title="Choose which runs to compare (up to 4 lanes)"
        disableFocusListener
      >
        <Button
          size="small"
          color="inherit"
          onClick={(e) => {
            if (phone) e.currentTarget.focus({ preventScroll: true });
            setAnchor(e.currentTarget);
          }}
          endIcon={<Iconify icon="solar:alt-arrow-down-linear" width={14} />}
          sx={{
            flexShrink: 0,
            color: "text.secondary",
            whiteSpace: "nowrap",
            ...target,
          }}
          aria-haspopup="dialog"
          aria-expanded={phone ? Boolean(anchor) : undefined}
          aria-controls={phone && anchor ? dialogId : undefined}
          data-lane-picker-btn
        >
          Lanes
        </Button>
      </CustomTooltip>
      <Popover
        open={Boolean(anchor)}
        anchorEl={anchor}
        onClose={close}
        marginThreshold={16}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        disableScrollLock={phone}
        slotProps={
          phone
            ? {
                paper: {
                  id: dialogId,
                  role: "dialog",
                  "aria-modal": true,
                  "aria-labelledby": `${dialogId}-title`,
                  sx: {
                    inlineSize: "min(380px, calc(100vw - 32px))",
                    maxBlockSize: "calc(100dvh - 32px)",
                    display: "flex",
                    overflow: "hidden",
                    boxSizing: "border-box",
                  },
                },
              }
            : undefined
        }
      >
        <Box
          sx={
            phone
              ? {
                  width: "100%",
                  minWidth: 0,
                  minHeight: 0,
                  p: 1.25,
                  boxSizing: "border-box",
                  display: "flex",
                  flexDirection: "column",
                  gap: 1,
                }
              : { width: 380, p: 1.25 }
          }
          data-lane-picker
        >
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            // Phone: the sort row wraps under the title and count; a gap (not
            // a margin) keeps the full-width row and its chevron in the paper.
            useFlexGap={phone}
            sx={{
              mb: phone ? 0 : 0.75,
              flexShrink: 0,
              flexWrap: phone ? "wrap" : undefined,
            }}
          >
            <Typography
              id={phone ? `${dialogId}-title` : undefined}
              typography="s1"
              fontWeight={600}
            >
              Lanes
            </Typography>
            <Typography typography="s3" color="text.secondary">
              {laneIds.length} shown · up to {MAX_LANES}
            </Typography>
            {phone ? null : <Box sx={{ flex: 1 }} />}
            <Select
              size="small"
              value={sort}
              onChange={(e) => onSort(e.target.value)}
              sx={{
                typography: "s2",
                ...(phone && { flexBasis: "100%", minWidth: 0 }),
                "& .MuiSelect-select": phone
                  ? {
                      ...target,
                      ...wrap,
                      display: "flex",
                      alignItems: "center",
                      boxSizing: "border-box",
                    }
                  : { py: 0.25 },
              }}
              aria-label="Sort lanes"
              inputProps={phone ? { "aria-label": "Sort lanes" } : undefined}
              MenuProps={
                phone
                  ? {
                      marginThreshold: 16,
                      disableScrollLock: true,
                      PaperProps: { sx: paperLimit },
                    }
                  : undefined
              }
            >
              {LANE_SORTS.map((s) => (
                <MenuItem
                  key={s.value}
                  value={s.value}
                  sx={{ typography: "s2", ...wrap, ...target }}
                >
                  Sort lanes: {s.label}
                </MenuItem>
              ))}
            </Select>
          </Stack>
          <Stack sx={{ maxHeight: 360, minHeight: 0, overflowY: "auto" }}>
            {runs.map((r) => {
              const on = laneIds.includes(r.run_id);
              const cell = cells?.[r.run_id];
              const disabled = on && laneIds.length <= 1;
              const replaces = !on && full;
              const names = (
                <>
                  <Typography
                    typography="s2"
                    fontWeight={600}
                    sx={{ flexShrink: 0, ...wrap }}
                  >
                    {r.label}
                  </Typography>
                  <Typography
                    typography="s3"
                    color="text.secondary"
                    noWrap={!phone}
                    sx={{ minWidth: 0, flex: 1, ...wrap }}
                  >
                    {r.name}
                  </Typography>
                </>
              );
              // A run the matrix didn't read has no result to name here.
              const outcomes = r.unread ? null : (
                <>
                  <RailDot cell={cell} run={r} />
                  <Typography
                    typography="s3"
                    color="text.secondary"
                    sx={{
                      flexShrink: phone ? 1 : 0,
                      minWidth: 0,
                      ...wrap,
                      fontVariantNumeric: "tabular-nums",
                    }}
                  >
                    {dotOf(cell).summary}
                  </Typography>
                </>
              );
              return (
                <Box key={r.run_id}>
                  <CustomTooltip
                    describeChild
                    show
                    size="small"
                    placement="left"
                    title={
                      disabled
                        ? "Keep at least one lane"
                        : replaces
                          ? `Up to ${MAX_LANES} side by side: shows it in place of ${lastLabel ?? "the last lane"}`
                          : ""
                    }
                  >
                    <Stack
                      direction="row"
                      alignItems="center"
                      // Phone: a grid with its own gap; Stack's sibling
                      // margins would push the trials control out of its track.
                      spacing={phone ? 0 : 0.75}
                      sx={{
                        py: 0.25,
                        px: 0.5,
                        borderRadius: 1,
                        ...(phone && {
                          display: "grid",
                          gap: 0.75,
                          gridTemplateColumns: "44px 10px minmax(0,1fr) 44px",
                          "& > *": { m: 0 },
                          alignItems: "center",
                        }),
                        "&:hover": { bgcolor: "action.hover" },
                      }}
                    >
                      <Checkbox
                        size="small"
                        checked={on}
                        disabled={disabled}
                        onChange={() => toggle(r.run_id)}
                        inputProps={{
                          "aria-label": `Lane ${r.label}`,
                        }}
                        sx={{
                          p: 0.5,
                          ...target,
                          ...(phone && { gridColumn: 1, gridRow: "1 / 3" }),
                        }}
                      />
                      <Box
                        sx={{
                          width: 10,
                          height: 10,
                          borderRadius: "50%",
                          bgcolor: blind ? "text.disabled" : r.color?.solid,
                          flexShrink: 0,
                          ...(phone && { gridColumn: 2, gridRow: 1 }),
                        }}
                      />
                      {phone ? (
                        <Box sx={{ minWidth: 0, gridColumn: 3, gridRow: 1 }}>
                          {names}
                        </Box>
                      ) : (
                        names
                      )}
                      {phone ? (
                        <Stack
                          direction="row"
                          gap={0.5}
                          alignItems="center"
                          sx={{ gridColumn: "2 / 4", gridRow: 2, minWidth: 0 }}
                        >
                          {outcomes}
                        </Stack>
                      ) : (
                        outcomes
                      )}
                      <IconButton
                        size="small"
                        onClick={() =>
                          setOpen((o) => ({
                            ...o,
                            [r.run_id]: !o[r.run_id],
                          }))
                        }
                        aria-label={`Trials of ${r.label}`}
                        aria-expanded={
                          phone ? Boolean(open[r.run_id]) : undefined
                        }
                        aria-controls={
                          phone && open[r.run_id]
                            ? `${dialogId}-trials-${r.run_id}`
                            : undefined
                        }
                        sx={{
                          p: 0.25,
                          ...target,
                          ...(phone && { gridColumn: 4, gridRow: "1 / 3" }),
                        }}
                        disabled={!cell}
                      >
                        <Iconify
                          icon={
                            open[r.run_id]
                              ? "solar:alt-arrow-up-linear"
                              : "solar:alt-arrow-down-linear"
                          }
                          width={14}
                        />
                      </IconButton>
                    </Stack>
                  </CustomTooltip>
                  <Collapse
                    id={phone ? `${dialogId}-trials-${r.run_id}` : undefined}
                    in={Boolean(open[r.run_id])}
                    unmountOnExit
                  >
                    <Stack sx={{ pl: 5, pb: 0.5, minWidth: 0 }}>
                      {(cell?.trials ?? []).map((t, i) => (
                        <Typography
                          key={i}
                          typography="s3"
                          color="text.secondary"
                          sx={{ fontVariantNumeric: "tabular-nums", ...wrap }}
                        >
                          Trial {i + 1} ·{" "}
                          {matrixTrialRanUnscored(cell, i)
                            ? RAN_NOT_SCORED.toLowerCase()
                            : TRIAL_WORD[t] ?? "no result"}
                          {Number.isFinite(cell?.cost_usd?.[i]) && t !== "infra"
                            ? ` · ${fmtCost(cell.cost_usd[i])}`
                            : ""}
                          {Number.isFinite(cell?.wall_ms?.[i]) && t !== "infra"
                            ? ` · ${fmtMs(cell.wall_ms[i])}`
                            : ""}
                        </Typography>
                      ))}
                    </Stack>
                  </Collapse>
                </Box>
              );
            })}
            {sourceRef ? (
              <CustomTooltip
                describeChild
                show
                size="small"
                placement="left"
                title={`The real conversation this task came from (${sourceRef}). Trace only: no checks.`}
              >
                <Stack
                  direction="row"
                  alignItems="center"
                  spacing={phone ? 0 : 0.75}
                  sx={{
                    py: 0.25,
                    px: 0.5,
                    mt: 0.5,
                    borderTop: "1px dashed",
                    borderColor: "divider",
                    ...(phone && {
                      display: "grid",
                      gridTemplateColumns: "44px minmax(0,1fr)",
                      gap: 0.5,
                      "& > *": { m: 0 },
                      "& > .MuiCheckbox-root": { gridRow: "1 / 3" },
                    }),
                  }}
                >
                  <Checkbox
                    size="small"
                    checked={laneIds.includes(productionId)}
                    disabled={!laneIds.includes(productionId) && full}
                    onChange={() => toggle(productionId)}
                    inputProps={{ "aria-label": `Production · ${sourceRef}` }}
                    sx={{ p: 0.5, ...target }}
                  />
                  {!phone ? (
                    <Iconify
                      icon="solar:radar-2-linear"
                      width={13}
                      sx={{ color: "text.secondary" }}
                    />
                  ) : null}
                  <Typography typography="s2" fontWeight={600} sx={wrap}>
                    Production · {sourceRef}
                  </Typography>
                  <Typography typography="s3" color="text.secondary" sx={wrap}>
                    trace only
                  </Typography>
                </Stack>
              </CustomTooltip>
            ) : null}
          </Stack>
          {runs.length > MAX_LANES ? (
            <Button
              size="small"
              sx={{ mt: phone ? 0 : 1, px: 0.5, ...target }}
              onClick={() => (setAnchor(null), onCards())}
              startIcon={<Iconify icon="solar:widget-4-linear" width={14} />}
            >
              See all {runs.length} as cards
            </Button>
          ) : null}
          {onBlind ? (
            // IT-R1 G4: Blind review lives with the lanes (and View ▾ / ⌘K).
            <FormControlLabel
              sx={{
                m: 0,
                mt: phone ? 0 : 1,
                pt: 0.75,
                minWidth: 0,
                flexShrink: 0,
                ...(phone && { "& .MuiSwitch-root": target }),
                width: "100%",
                borderTop: "1px solid",
                borderColor: "divider",
              }}
              control={
                <Switch
                  size="small"
                  checked={Boolean(blindOn)}
                  onChange={() => onBlind()}
                />
              }
              label={
                <Typography typography="s2">
                  Blind review · hide run names while you rate
                </Typography>
              }
            />
          ) : null}
          {phone ? (
            <Button
              size="small"
              color="inherit"
              onClick={close}
              sx={{ ...target, alignSelf: "flex-end", flexShrink: 0 }}
            >
              Done
            </Button>
          ) : null}
        </Box>
      </Popover>
    </>
  );
}

LanePicker.propTypes = {
  phone: PropTypes.bool,
  runs: PropTypes.array.isRequired,
  laneIds: PropTypes.array.isRequired,
  cells: PropTypes.object,
  onChange: PropTypes.func.isRequired,
  sort: PropTypes.string,
  onSort: PropTypes.func,
  sourceRef: PropTypes.string,
  productionId: PropTypes.string,
  onCards: PropTypes.func,
  blind: PropTypes.bool,
  blindOn: PropTypes.bool,
  onBlind: PropTypes.func,
};
