import PropTypes from "prop-types";
import { forwardRef, useRef, useState } from "react";
import { Box, Chip, Stack, Typography, Button, Checkbox } from "@mui/material";

import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import TrialsPicker from "./TrialsPicker";
import OrganiseMenu from "./OrganiseMenu";
import { SCENARIOS_COPY } from "./scenarios.constants";

/**
 * @typedef {object} SelectionBarProps
 * @property {number} count
 * @property {number} [trials]
 * @property {number | null} [lockedRepeats]
 * @property {(trials: number) => void} [onTrialsChange]
 * @property {(trials: number) => void} [onRun]
 * @property {string} [runBlockedReason]
 * @property {() => void} [onDelete]
 * @property {string} [deleteBlockedReason]
 * @property {() => void} onClear
 * @property {{ mode: "include" | "all", total: number, pageCount: number, onSelectAll: () => void }} [matching]
 * @property {{ composition_id?: string, partner_count?: number } | null} [composition]
 * @property {(anchor: HTMLElement | null) => void} [onTag]
 * @property {(mustPass: boolean) => void} [onBulkMustPass]
 * @property {boolean} [allMustPass]
 * @property {() => void} [onBulkValidate]
 * @property {string} [validateBlockedReason]
 * @property {(anchor: HTMLElement | null) => void} [onSuite]
 * @property {() => void} [onArchive]
 * @property {() => void} [onPromote]
 * @property {() => void} [onEditInChat]
 */

/** @param {SelectionBarProps} props */
export default function SelectionBar({
  count,
  trials = 1,
  lockedRepeats = null,
  onTrialsChange,
  onRun,
  runBlockedReason,
  onDelete,
  deleteBlockedReason,
  onClear,
  matching,
  composition,
  onTag,
  onBulkMustPass,
  allMustPass = false,
  onBulkValidate,
  validateBlockedReason,
  onSuite,
  onArchive,
  onPromote,
  onEditInChat,
}) {
  const organiseButtonRef = useRef(null);
  const [organiseAnchor, setOrganiseAnchor] = useState(null);
  const hasOrganiseActions = Boolean(
    onSuite || onTag || onBulkValidate || onPromote || onArchive,
  );
  const k =
    lockedRepeats != null && lockedRepeats > 0
      ? lockedRepeats
      : Math.max(1, Math.min(20, Number(trials) || 1));
  const totalRuns = count * k;
  const estSeconds = totalRuns * 10;
  const timeHint =
    estSeconds < 60
      ? `~${estSeconds}s`
      : `~${Math.max(1, Math.round(estSeconds / 60))} min`;
  const runLabel = "Run selected";

  const isAll = matching?.mode === "all";
  const canEscalate =
    matching &&
    !isAll &&
    matching.pageCount > 0 &&
    matching.total > matching.pageCount;

  const selectedLabel = isAll
    ? `All ${count.toLocaleString()} matching scenarios selected`
    : `${count.toLocaleString()} ${count === 1 ? "scenario" : "scenarios"} selected`;

  return (
    <Stack
      direction="row"
      alignItems="center"
      columnGap={1.25}
      rowGap={1}
      flexWrap="wrap"
      sx={{ width: "100%", pb: 1.5 }}
    >
      <Stack
        direction="row"
        alignItems="center"
        spacing={0.75}
        sx={{ flexShrink: 0 }}
      >
        <Checkbox
          size="small"
          checked
          color="primary"
          onChange={onClear}
          inputProps={{ "aria-label": "Deselect all" }}
          sx={{ p: 0 }}
        />
        <Typography
          sx={{
            typography: "s1",
            fontWeight: "fontWeightSemiBold",
            color: "text.primary",
            whiteSpace: "nowrap",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {selectedLabel}
        </Typography>
        <CustomTooltip show arrow size="small" title="Clear selection">
          <Box
            component="button"
            type="button"
            onClick={onClear}
            aria-label="Clear selection"
            sx={{
              display: "inline-flex",
              alignItems: "center",
              justifyContent: "center",
              width: 22,
              height: 22,
              borderRadius: "4px",
              bgcolor: "transparent",
              border: "none",
              cursor: "pointer",
              color: "text.subtitle",
              transition: "background-color 120ms, color 120ms",
              "&:hover": {
                bgcolor: "action.hover",
                color: "text.primary",
              },
            }}
          >
            <Iconify icon="solar:close-linear" width={13} />
          </Box>
        </CustomTooltip>
      </Stack>

      {canEscalate && (
        <Button
          size="small"
          variant="outlined"
          color="inherit"
          onClick={matching.onSelectAll}
          sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
        >
          Select all {matching.total.toLocaleString()} matching
        </Button>
      )}

      <Stack
        direction="row"
        alignItems="center"
        spacing={1}
        sx={{ ml: "auto", flexShrink: 0 }}
      >
        {hasOrganiseActions && (
          <>
            <Button
              ref={organiseButtonRef}
              size="small"
              variant="outlined"
              color="inherit"
              aria-haspopup="menu"
              aria-expanded={organiseAnchor ? "true" : undefined}
              onClick={(event) => setOrganiseAnchor(event.currentTarget)}
              endIcon={
                <Iconify icon="solar:alt-arrow-down-linear" width={11} />
              }
              sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
            >
              {SCENARIOS_COPY.organise}
            </Button>
            <OrganiseMenu
              anchorEl={organiseAnchor}
              onClose={() => setOrganiseAnchor(null)}
              onSuite={
                onSuite ? () => onSuite(organiseButtonRef.current) : undefined
              }
              onTag={onTag ? () => onTag(organiseButtonRef.current) : undefined}
              onValidate={onBulkValidate}
              validateBlockedReason={validateBlockedReason}
              onPromote={onPromote}
              onArchive={onArchive}
            />
          </>
        )}

        {onBulkMustPass && (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={() => onBulkMustPass(!allMustPass)}
            startIcon={
              <Iconify
                icon={
                  allMustPass
                    ? "solar:shield-check-bold"
                    : "solar:shield-linear"
                }
                width={13}
              />
            }
            sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
          >
            {allMustPass ? "Remove must pass" : "Must pass"}
          </Button>
        )}

        {onEditInChat && (
          <CustomTooltip
            show
            arrow
            size="small"
            title={SCENARIOS_COPY.editInChat}
          >
            <Button
              size="small"
              variant="outlined"
              color="inherit"
              aria-label={SCENARIOS_COPY.editInChat}
              onClick={onEditInChat}
              sx={{ minWidth: 32, px: 0, flexShrink: 0 }}
            >
              <Iconify icon="solar:pen-new-square-linear" width={14} />
            </Button>
          </CustomTooltip>
        )}

        {onDelete &&
          (deleteBlockedReason ? (
            <CustomTooltip show arrow size="small" title={deleteBlockedReason}>
              <Box
                component="span"
                sx={{ display: "inline-flex", flexShrink: 0 }}
              >
                <DeleteButton disabled />
              </Box>
            </CustomTooltip>
          ) : (
            <CustomTooltip
              show
              arrow
              size="small"
              title="Delete selected scenarios"
            >
              <DeleteButton onClick={onDelete} />
            </CustomTooltip>
          ))}

        {/* TRIALS — reliability dial (locked for public benchmarks) */}
        {lockedRepeats != null && lockedRepeats > 0 ? (
          <CustomTooltip
            show
            arrow
            size="small"
            title={`Repeats locked at ${lockedRepeats} by benchmark release`}
          >
            <span>
              <Chip
                size="small"
                variant="outlined"
                icon={<Iconify icon="solar:lock-keyhole-linear" width={11} />}
                label={`${lockedRepeats} repeat${lockedRepeats === 1 ? "" : "s"}`}
              />
            </span>
          </CustomTooltip>
        ) : (
          onTrialsChange && (
            <TrialsPicker
              trials={k}
              onChange={onTrialsChange}
              scenarioCount={count}
              composition={composition}
            />
          )
        )}

        {onRun ? (
          <CustomTooltip
            show
            arrow
            size="small"
            title={
              k > 1
                ? `${count} ${count === 1 ? "scenario" : "scenarios"} × ${k} repeats = ${totalRuns} runs · ${timeHint}`
                : `${count} ${count === 1 ? "scenario" : "scenarios"} × 1 repeat · ${timeHint}`
            }
          >
            <RunButton label={runLabel} onClick={() => onRun(k)} />
          </CustomTooltip>
        ) : runBlockedReason ? (
          <CustomTooltip show arrow size="small" title={runBlockedReason}>
            <Box
              component="span"
              sx={{ display: "inline-flex", flexShrink: 0 }}
            >
              <RunButton label={runLabel} disabled />
            </Box>
          </CustomTooltip>
        ) : null}
      </Stack>
    </Stack>
  );
}

const DeleteButton = forwardRef(function DeleteButton(props, ref) {
  return (
    <Button
      ref={ref}
      aria-label="Delete"
      {...props}
      size="small"
      variant="outlined"
      color="inherit"
      sx={{
        minWidth: 32,
        px: 0,
        flexShrink: 0,
        color: "error.main",
        borderColor: "error.light",
        "&:hover": {
          borderColor: "error.main",
          bgcolor: "status.danger.bg",
        },
      }}
    >
      <Iconify icon="solar:trash-bin-trash-linear" width={14} />
    </Button>
  );
});

const RunButton = forwardRef(function RunButton(
  { label, onClick, disabled = false, ...other },
  ref,
) {
  return (
    <Button
      ref={ref}
      {...other}
      size="small"
      variant="contained"
      color="primary"
      disabled={disabled}
      onClick={onClick}
      startIcon={<Iconify icon="solar:play-bold" width={13} />}
      sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
    >
      {label}
    </Button>
  );
});
RunButton.propTypes = {
  label: PropTypes.string.isRequired,
  onClick: PropTypes.func,
  disabled: PropTypes.bool,
};

SelectionBar.propTypes = {
  count: PropTypes.number.isRequired,
  trials: PropTypes.number,
  lockedRepeats: PropTypes.number,
  onTrialsChange: PropTypes.func,
  onRun: PropTypes.func,
  runBlockedReason: PropTypes.string,
  onDelete: PropTypes.func,
  deleteBlockedReason: PropTypes.string,
  onClear: PropTypes.func.isRequired,
  onTag: PropTypes.func,
  onBulkMustPass: PropTypes.func,
  allMustPass: PropTypes.bool,
  onBulkValidate: PropTypes.func,
  validateBlockedReason: PropTypes.string,
  onSuite: PropTypes.func,
  onArchive: PropTypes.func,
  onPromote: PropTypes.func,
  onEditInChat: PropTypes.func,
  matching: PropTypes.shape({
    mode: PropTypes.oneOf(["include", "all"]).isRequired,
    total: PropTypes.number.isRequired,
    pageCount: PropTypes.number.isRequired,
    onSelectAll: PropTypes.func.isRequired,
  }),
  composition: PropTypes.shape({
    composition_id: PropTypes.string,
    partner_count: PropTypes.number,
  }),
};
