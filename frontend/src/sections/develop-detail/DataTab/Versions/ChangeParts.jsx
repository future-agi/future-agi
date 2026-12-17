import React from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack, Typography } from "@mui/material";
import { alpha, useTheme } from "@mui/material/styles";
import useMediaQuery from "@mui/material/useMediaQuery";
import Iconify from "src/components/iconify";
import { SplitChip } from "src/sections/common/Datasets/SplitChips";
import CustomTooltip from "src/components/tooltip";
import TextDiff from "src/sections/common/ValueViewer/TextDiff";
import { mediaValueInfo } from "./changeLabels";
import { shortValue } from "./versionText";

// Shared rows of the Save version list and the Changes dialog, so a change
// reads the same before and after it is saved.

const usePhone = () => {
  const theme = useTheme();
  return useMediaQuery(theme.breakpoints.down("sm"));
};

/** The Save version footer note: its own line above the buttons on a phone. */
export const FooterNote = ({ children }) => {
  const phone = usePhone();
  return (
    <Typography
      data-testid="save-footer-note"
      typography="s3"
      color="text.disabled"
      sx={{
        mr: phone ? 0 : "auto",
        flex: phone ? "1 1 100%" : "0 1 auto",
        flexBasis: phone ? "100%" : "auto",
        mb: phone ? 1.5 : 0,
      }}
    >
      {children}
    </Typography>
  );
};

FooterNote.propTypes = { children: PropTypes.node };

/** One change inside a row: label column, content, optional action. */
export const ChangeItem = ({
  label,
  children,
  onRevert,
  revertLabel = "Revert",
}) => {
  const phone = usePhone();
  return (
    <Stack
      data-testid="change-item"
      direction={phone ? "column" : "row"}
      gap={phone ? 0.5 : 1.5}
      alignItems={phone ? "stretch" : "flex-start"}
      sx={{ py: 0.75 }}
    >
      <Typography
        typography="s2"
        color="text.secondary"
        sx={{
          width: phone ? "auto" : 148,
          flexShrink: 0,
          pt: phone ? 0 : 0.25,
          wordBreak: "break-word",
        }}
      >
        {label}
      </Typography>
      <Box sx={{ flex: 1, minWidth: 0, typography: "s2" }}>{children}</Box>
      {onRevert && (
        <Button
          size="small"
          color="inherit"
          onClick={onRevert}
          startIcon={<Iconify icon="solar:restart-linear" width={16} />}
          sx={{
            flexShrink: 0,
            color: "text.secondary",
            minWidth: 0,
            px: 1,
            alignSelf: phone ? "flex-start" : "auto",
          }}
        >
          {revertLabel}
        </Button>
      )}
    </Stack>
  );
};

ChangeItem.propTypes = {
  label: PropTypes.node,
  children: PropTypes.node,
  onRevert: PropTypes.func,
  revertLabel: PropTypes.string,
};

/** `+ hard  − test` with the split chips. */
export const SplitDelta = ({ add = [], remove = [], splitOf }) => (
  <Stack direction="row" gap={0.75} flexWrap="wrap" alignItems="center">
    {add.map((id) => (
      <Stack key={`a-${id}`} direction="row" gap={0.25} alignItems="center">
        <Typography typography="s2" color="status.success.fg" fontWeight={600}>
          +
        </Typography>
        <SplitChip split={splitOf(id)} />
      </Stack>
    ))}
    {remove.map((id) => (
      <Stack key={`r-${id}`} direction="row" gap={0.25} alignItems="center">
        <Typography typography="s2" color="status.danger.fg" fontWeight={600}>
          −
        </Typography>
        <Box sx={{ textDecoration: "line-through", opacity: 0.7 }}>
          <SplitChip split={splitOf(id)} />
        </Box>
      </Stack>
    ))}
  </Stack>
);

SplitDelta.propTypes = {
  add: PropTypes.array,
  remove: PropTypes.array,
  splitOf: PropTypes.func.isRequired,
};

const KIND_STYLE = {
  added: { label: "Added", color: "green" },
  modified: { label: "Edited", color: "blue" },
  deleted: { label: "Deleted", color: "red" },
  new: { label: "New", color: "green" },
  splits: { label: "Splits", color: "orange" },
};

/** `Added` / `Edited` / `Deleted` tag in the change colours. */
export const KindBadge = ({ kind }) => {
  const s = KIND_STYLE[kind];
  if (!s) return null;
  return (
    <Box
      component="span"
      sx={{
        typography: "s3",
        fontWeight: 500,
        px: 0.75,
        lineHeight: "18px",
        borderRadius: 0.5,
        bgcolor: (t) => alpha(t.palette[s.color][500], 0.12),
        color: (t) =>
          t.palette.mode === "dark"
            ? t.palette[s.color][400]
            : t.palette[s.color][700],
        flexShrink: 0,
      }}
    >
      {s.label}
    </Box>
  );
};

KindBadge.propTypes = { kind: PropTypes.string };

/** Bordered scroll list of row groups. */
export const ChangeList = ({ children, maxHeight = 320 }) => (
  <Box
    sx={{
      border: "1px solid",
      borderColor: "divider",
      borderRadius: 1,
      maxHeight,
      overflowY: "auto",
      "& > * + *": { borderTop: "1px solid", borderColor: "divider" },
    }}
  >
    {children}
  </Box>
);

ChangeList.propTypes = {
  children: PropTypes.node,
  maxHeight: PropTypes.number,
};

export const sectionLabelSx = {
  typography: "s3",
  fontWeight: "fontWeightMedium",
  color: "text.secondary",
};

/**
 * A media value as a small thumbnail (images) or a file chip (other media)
 * with its name and size, never the data: URL or the raw list.
 */
export const MediaValue = ({ info, struck = false }) => (
  <Stack
    direction="row"
    alignItems="center"
    gap={1}
    data-testid="media-value"
    sx={{ minWidth: 0, opacity: struck ? 0.7 : 1 }}
  >
    {info.kind === "image" ? (
      <Box
        component="img"
        src={info.src}
        alt={info.name}
        sx={{
          width: 40,
          height: 40,
          objectFit: "contain",
          bgcolor: "background.neutral",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "6px",
          flexShrink: 0,
        }}
      />
    ) : (
      <Iconify icon="solar:document-linear" width={20} sx={{ flexShrink: 0 }} />
    )}
    <Typography
      typography="s2"
      noWrap
      sx={{
        minWidth: 0,
        textDecoration: struck ? "line-through" : "none",
      }}
    >
      {info.name}
    </Typography>
    {info.size && (
      <Typography typography="s3" color="text.secondary" noWrap>
        {info.size}
      </Typography>
    )}
  </Stack>
);

MediaValue.propTypes = {
  info: PropTypes.object.isRequired,
  struck: PropTypes.bool,
};

const isJsonish = (v) =>
  (v !== null && typeof v === "object") ||
  (typeof v === "string" && /^\s*[[{]/.test(v) && /[\]}]\s*$/.test(v));

const isEmptyValue = (v) =>
  v == null || v === "" || (Array.isArray(v) && v.length === 0);

/** One side of a cell change: media thumbnail or text, `empty` when none. */
const CellSide = ({ value, struck = false, testId, full = false }) => {
  const info = isEmptyValue(value) ? null : mediaValueInfo(value);
  let body;
  if (isEmptyValue(value))
    body = (
      <Typography
        typography="s2"
        color="text.disabled"
        sx={{ fontStyle: "italic" }}
      >
        empty
      </Typography>
    );
  else if (info) body = <MediaValue info={info} struck={struck} />;
  else
    body = (
      <Box
        sx={{
          minWidth: 0,
          // Same colours as the legend: the old value is removed, the new
          // one is added.
          color: struck ? "status.danger.fg" : "status.success.fg",
          textDecoration: struck ? "line-through" : "none",
        }}
      >
        <ValueLine value={value} />
      </Box>
    );
  return (
    <Box
      data-testid={testId}
      sx={{ minWidth: 0, maxWidth: "100%", ...(full && { width: "100%" }) }}
    >
      {body}
    </Box>
  );
};

CellSide.propTypes = {
  value: PropTypes.any,
  struck: PropTypes.bool,
  testId: PropTypes.string,
  full: PropTypes.bool,
};

/**
 * One cell's change as `before -> after`: the old value muted and struck
 * through, then the new one; media as a small thumbnail on both sides and
 * `empty` when a side has no value. JSON keeps its word diff.
 */
export const CellValueChange = ({ before, after }) => {
  const phone = usePhone();
  if (
    !mediaValueInfo(before) &&
    !mediaValueInfo(after) &&
    (isJsonish(before) || isJsonish(after))
  )
    return <TextDiff from={before ?? ""} to={after ?? ""} kind="json" />;
  return (
    <Stack
      data-testid="cell-change"
      direction={phone ? "column" : "row"}
      gap={phone ? 0.5 : 1}
      alignItems={phone ? "stretch" : "center"}
      flexWrap="wrap"
    >
      <CellSide value={before} struck testId="cell-before" full={phone} />
      {!phone && (
        <Box
          component="span"
          data-testid="cell-arrow"
          sx={{ display: "inline-flex", color: "text.secondary", flexShrink: 0 }}
        >
          <Iconify icon="solar:arrow-right-linear" width={16} />
        </Box>
      )}
      <CellSide value={after} testId="cell-after" full={phone} />
    </Stack>
  );
};

CellValueChange.propTypes = { before: PropTypes.any, after: PropTypes.any };

/** One value on one line: media as a chip, long text cut with a tooltip. */
export const ValueLine = ({ value, max = 140 }) => {
  const info = mediaValueInfo(value);
  if (info) return <MediaValue info={info} />;
  const short = shortValue(value, max);
  const full =
    typeof value === "string" ? value : JSON.stringify(value ?? "") ?? "";
  return (
    <CustomTooltip
      show={full.length > short.length}
      title={full.slice(0, 1000)}
      placement="top"
      size="small"
      arrow
    >
      <Typography typography="s2" noWrap sx={{ minWidth: 0 }}>
        {short}
      </Typography>
    </CustomTooltip>
  );
};

ValueLine.propTypes = { value: PropTypes.any, max: PropTypes.number };
