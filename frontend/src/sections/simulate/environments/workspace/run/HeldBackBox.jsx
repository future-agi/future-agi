import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Collapse,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";

import { RUN_DIALOG_COPY as COPY } from "../workspace.constants";
import { READY_TO_RUN_COPY } from "./readiness/readiness.constants";
import { ChangedSinceProvedRow } from "./ChangedSinceProvedRow";
import NoteRow from "./NoteRow";
import { asLine } from "./readiness/readinessView";

// Names shown under a reason before "Show all".
const NAMES = 5;
const GRID_SX = {
  display: "grid",
  gridTemplateColumns: "96px minmax(0, 1fr)",
  columnGap: 1.5,
  rowGap: 0.75,
  // Under the reason's words, past its dot.
  pl: 2.5,
  pb: 1.25,
};
const GRID_LABEL_SX = { typography: "s3", color: "text.secondary" };
const chevronSx = (open) => ({
  flexShrink: 0,
  color: "text.secondary",
  transition: (theme) => theme.transitions.create("transform"),
  transform: open ? "rotate(180deg)" : "none",
});

function Reason({ reason, open, onToggle, onFix }) {
  const [allNames, setAllNames] = useState(false);
  const names = allNames ? reason.names : reason.names.slice(0, NAMES);
  return (
    <Box sx={{ borderTop: "1px solid", borderColor: "divider", px: 1.5 }}>
      <ButtonBase
        onClick={onToggle}
        aria-expanded={open}
        sx={{
          width: "100%",
          justifyContent: "flex-start",
          textAlign: "left",
          gap: 1,
          py: 0.875,
        }}
      >
        <Box
          component="span"
          aria-hidden="true"
          sx={{
            width: 8,
            height: 8,
            flexShrink: 0,
            borderRadius: "50%",
            bgcolor: "status.danger.solid",
          }}
        />
        <Typography
          noWrap
          title={reason.text}
          sx={{ typography: "s1", flex: 1, minWidth: 0 }}
        >
          {reason.text}
        </Typography>
        <Typography
          sx={{
            typography: "s3",
            color: "text.secondary",
            flexShrink: 0,
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {COPY.heldScenarios(reason.count)}
        </Typography>
        <Iconify
          icon="solar:alt-arrow-down-linear"
          width={14}
          sx={chevronSx(open)}
        />
      </ButtonBase>
      <Collapse in={open} unmountOnExit>
        <Box sx={GRID_SX}>
          {(reason.names.length > 0 || reason.unlisted > 0) && (
            <>
              <Typography sx={GRID_LABEL_SX}>
                {COPY.heldGrid.scenarios}
              </Typography>
              <Stack spacing={0.25} minWidth={0}>
                {names.map((name) => (
                  <Typography
                    key={name.name}
                    noWrap
                    title={name.name}
                    sx={{ typography: "s1" }}
                  >
                    {name.name}
                    {name.count > 1 && (
                      <Box component="span" sx={{ color: "text.tertiary" }}>
                        {` × ${name.count}`}
                      </Box>
                    )}
                  </Typography>
                ))}
                {reason.unlisted > 0 && (
                  <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                    {COPY.heldUnlisted(reason.unlisted)}
                  </Typography>
                )}
                {reason.names.length > NAMES && (
                  <ButtonBase
                    onClick={() => setAllNames((all) => !all)}
                    sx={{
                      alignSelf: "flex-start",
                      typography: "s3",
                      color: "text.secondary",
                      "&:hover": { color: "text.primary" },
                    }}
                  >
                    {allNames
                      ? COPY.showFewer
                      : COPY.showAllNames(reason.names.length)}
                  </ButtonBase>
                )}
              </Stack>
            </>
          )}
          {reason.details.length > 0 && (
            <>
              <Typography sx={GRID_LABEL_SX}>{COPY.heldGrid.saw}</Typography>
              <Stack spacing={0.25} minWidth={0}>
                {reason.details.map((detail) => (
                  <Typography key={detail} sx={{ typography: "s1" }}>
                    {detail}
                  </Typography>
                ))}
              </Stack>
            </>
          )}
          {reason.area && onFix && (
            <>
              <Typography sx={{ ...GRID_LABEL_SX, pt: 0.5 }}>
                {COPY.heldGrid.fix}
              </Typography>
              <Box>
                <Button
                  size="small"
                  variant="outlined"
                  onClick={() => onFix(reason.area)}
                  endIcon={
                    <Iconify icon="solar:arrow-down-linear" width={14} />
                  }
                >
                  {READY_TO_RUN_COPY.areas[reason.area] || reason.area}
                </Button>
              </Box>
            </>
          )}
        </Box>
      </Collapse>
    </Box>
  );
}
Reason.propTypes = {
  reason: PropTypes.shape({
    key: PropTypes.string,
    text: PropTypes.string,
    count: PropTypes.number,
    names: PropTypes.array,
    unlisted: PropTypes.number,
    details: PropTypes.arrayOf(PropTypes.string),
    area: PropTypes.string,
  }).isRequired,
  open: PropTypes.bool,
  onToggle: PropTypes.func.isRequired,
  onFix: PropTypes.func,
};

/** The held-back scenarios grouped by reason: who they are, what the check saw and the Ready to run line that fixes it. */
function heldReasons(selection, rows = [], areaOf = () => null) {
  const held = selection?.held_back;
  if (!held?.count) return [];
  const byKey = held.by_key ?? {};
  const ownReason = held.reason_by_key ?? {};
  const rowsById = new Map(rows.map((row) => [row.id, row]));
  const groups = new Map();
  const groupOf = (rowId) => {
    const key = rowId || "";
    if (!groups.has(key)) {
      const row = rowsById.get(rowId);
      groups.set(key, {
        key,
        // Ours first: a row's words from the server are every scenario's own reason joined. A failed check's are the
        // reason a run is refused with.
        text:
          (rowId === "pair_failed" && asLine(selection.reasons?.[rowId])) ||
          COPY.heldCodes[rowId] ||
          selection.reasons?.[rowId] ||
          row?.reason ||
          rowId ||
          COPY.heldFallback,
        count: 0,
        names: [],
        unlisted: 0,
        details: row?.reason ? [row.reason] : [],
        area: rowId ? areaOf(rowId) : null,
      });
    }
    return groups.get(key);
  };
  (held.keys ?? []).forEach((key) => {
    const group = groupOf(byKey[key]);
    group.count += 1;
    const name = held.names?.[key] || key;
    const seen = group.names.find((one) => one.name === name);
    if (seen) seen.count += 1;
    else group.names.push({ name, count: 1 });
    const own = ownReason[key];
    if (own && !group.details.includes(own)) group.details.push(own);
  });
  // A reason's scenarios past the report's list are counted, not named.
  Object.entries(held.by ?? {}).forEach(([rowId, n]) => {
    if (!n) return;
    const group = groupOf(rowId);
    if (n > group.count) {
      group.unlisted = n - group.count;
      group.count = n;
    }
  });
  return [...groups.values()].filter((group) => group.count > 0);
}

/**
 * Under the Readiness row: the scenarios a run holds back, one line per reason that opens on them, then the ones that
 * changed since they were last proved. Held ones are never sent.
 */
export default function HeldBackBox({
  selection,
  rows,
  areaOf,
  changed = [],
  onFix,
}) {
  const [openKey, setOpenKey] = useState(null);
  const reasons = heldReasons(selection, rows, areaOf);
  const count = selection?.held_back?.count ?? 0;
  if (!count && !changed.length) return null;
  const firstArea = reasons.find((reason) => reason.area)?.area;
  return (
    <Box
      sx={{
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        overflow: "hidden",
      }}
    >
      {count > 0 && (
        <NoteRow
          data-testid="run-held-back"
          label={COPY.heldBackLabel}
          count={count}
          note={COPY.heldBackNote}
          action={
            onFix && firstArea ? (
              <ButtonBase
                onClick={() => onFix(firstArea)}
                sx={{
                  typography: "s3",
                  fontWeight: "fontWeightMedium",
                  gap: 0.25,
                  "&:hover": { textDecoration: "underline" },
                }}
              >
                {COPY.howToFix}
                <Iconify icon="solar:arrow-down-linear" width={12} />
              </ButtonBase>
            ) : null
          }
        >
          <Box sx={{ mx: -1.5, mb: -1 }}>
            {reasons.map((reason) => (
              <Reason
                key={reason.key}
                reason={reason}
                open={openKey === reason.key}
                onToggle={() =>
                  setOpenKey((key) => (key === reason.key ? null : reason.key))
                }
                onFix={onFix}
              />
            ))}
          </Box>
        </NoteRow>
      )}
      <ChangedSinceProvedRow warnings={changed} />
    </Box>
  );
}

HeldBackBox.propTypes = {
  // The report's selection for the picked versions and scenarios.
  selection: PropTypes.shape({
    held_back: PropTypes.shape({
      count: PropTypes.number,
      keys: PropTypes.arrayOf(PropTypes.string),
      names: PropTypes.object,
      by: PropTypes.object,
      // The row each listed scenario is held under, by key.
      by_key: PropTypes.objectOf(PropTypes.string),
      // Its own reason, by key, where it has one; a row's reason is joined from every scenario it holds.
      reason_by_key: PropTypes.objectOf(PropTypes.string),
    }),
    reasons: PropTypes.object,
  }),
  // The report's rows, for what each held-back row saw.
  rows: PropTypes.arrayOf(PropTypes.object),
  // (rowId) → the Ready to run area whose line fixes it, or null.
  areaOf: PropTypes.func,
  // The run plan's scenarios_need_revalidation warnings.
  changed: PropTypes.array,
  // (area) → open that Ready to run line.
  onFix: PropTypes.func,
};
