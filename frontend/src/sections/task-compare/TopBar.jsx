import React from "react";
import PropTypes from "prop-types";
import { Box, Button, Stack, Typography, useTheme } from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import CopyId from "src/sections/common/ux/CopyId";
import KeyHintTooltip from "src/sections/common/ux/KeyHintTooltip";
import { ActionBar } from "src/sections/common/ux/oneview";
import { useRegisterCommands } from "src/sections/common/CommandPalette/commandRegistry";
import OneLine from "./OneLine";
import ExpectedCard from "./ExpectedCard";

export const TOP_BAR_ROW = 40;

const quietLink = {
  p: 0,
  border: 0,
  bgcolor: "transparent",
  cursor: "pointer",
  typography: "s3",
  color: "primary.main",
  whiteSpace: "nowrap",
  "&:hover": { textDecoration: "underline" },
  "&:focus-visible": { outline: "2px solid", outlineColor: "primary.main" },
};

/** Opens the lane picker that the bar renders (⌘K `Edit lanes`). */
const openLanePicker = () =>
  document.querySelector("[data-lane-picker-btn]")?.click();

/**
 * One-line top bar at desktop widths (ONE-VIEW-SPEC §7.1 item 1), 40 px: `← Matrix` · `T26`
 * · title · `⧉` (copy the task id) · `◎ Expected` (hover card) · `From session …
 * ↗` · spacer · ActionBar: `Edit lanes ▾` · `Blind` · `Copy link` (icon) ·
 * `Ask Falcon` (outlined). What does not fit folds into `More ▾`; every
 * action is in ⌘K by its label. At narrow widths the actions get their own row.
 */
// Exactly one notice, chosen from the requested roster and the mapped row.
const CLASSIC_NOTICE = {
  mixed:
    "Classic experiments can't be shown as lanes, so they're left out of this comparison.",
  pending:
    "Lanes aren't available for Classic experiments. Classic experiments have no Production traces.",
  saved:
    "Classic experiments show saved answers only. Analysis and Matrix need run records. Classic experiments have no Production traces.",
  partial:
    "Some Classic answers aren't available for this task. Classic experiments have no Production traces.",
  missing:
    "Classic experiments can't be lined up row by row here. Classic experiments have no Production traces.",
};

export default function TopBar({
  row,
  rowId,
  noExample,
  onBack,
  backLabel,
  onCopyLink,
  onAskFalcon,
  blind,
  onBlind,
  onOpenSource,
  lanePicker,
  classicNotice,
  phone = false,
  shownRuns,
  selectionCount,
  onCards,
}) {
  const mixed = classicNotice === "mixed";
  const narrow = useTheme().breakpoints.down(mixed ? 1280 : "sm");
  const taskId = row?.id || rowId;
  const compactTarget = phone ? { minHeight: 44, minWidth: 44 } : {};
  const syntheticTask =
    mixed && /^(?:Task\s+)?(\d+)$/i.exec(String(row?.label ?? "").trim());
  const syntheticNumber =
    syntheticTask &&
    row?.title?.trim().replace(/^Task\s+/i, "") === syntheticTask[1]
      ? syntheticTask[1]
      : null;
  const label = row?.label;
  const labelAlreadyInTitle =
    classicNotice &&
    !mixed &&
    label === "Classic" &&
    /^Classic\s*·\s*/i.test(row?.title ?? "");
  // IT-R1 G4: Blind moved into `Lanes ▾` and the steps `View ▾`; it stays
  // in ⌘K.
  useRegisterCommands(
    "taskCompare.blind",
    onBlind
      ? [
          {
            id: "taskCompare.action.blind",
            group: "Actions",
            label: blind
              ? "Blind review: off (show run names)"
              : "Blind review",
            keywords: ["blind", "hide names"],
            icon: "solar:eye-closed-linear",
            run: onBlind,
          },
        ]
      : [],
    [Boolean(blind), Boolean(onBlind)],
  );
  const actions = [
    lanePicker
      ? {
          id: "lanes",
          label: "Edit lanes",
          icon: "solar:slider-vertical-minimalistic-linear",
          priority: 1,
          keywords: ["lanes", "runs", "add run", "remove run"],
          run: openLanePicker,
          render: () => lanePicker,
        }
      : null,
    {
      id: "copyLink",
      label: "Copy link",
      icon: "solar:link-linear",
      priority: 2,
      variant: "icon",
      shortcut: "copyLink",
      run: onCopyLink,
    },
    {
      id: "falcon",
      label: "Ask Falcon",
      icon: "solar:stars-minimalistic-linear",
      priority: 1,
      variant: "outlined",
      shortcut: "askFalcon",
      run: onAskFalcon,
    },
  ];
  const actionBar = (
    <ActionBar
      surface="taskCompare"
      actions={actions.filter(Boolean)}
      sx={
        phone
          ? { flexBasis: "100%", minWidth: 0, "& button": compactTarget }
          : classicNotice
            ? { flex: "0 0 auto", minWidth: 160 }
            : {
                ml: "16px !important",
                minWidth: 330,
                [narrow]: {
                  ml: "0 !important",
                  minWidth: 0,
                  flexBasis: "100%",
                },
              }
      }
    />
  );
  const notice = classicNotice ? (
    <Typography
      component="p"
      typography="s3"
      color="text.secondary"
      data-classic-notice={classicNotice}
      sx={{
        minWidth: 0,
        whiteSpace: "normal",
        overflowWrap: "anywhere",
        flexBasis: mixed && !phone ? undefined : "100%",
      }}
    >
      {CLASSIC_NOTICE[classicNotice]}
    </Typography>
  ) : null;
  return (
    <Stack
      component="header"
      direction="row"
      alignItems="center"
      spacing={phone || classicNotice ? 0 : 1}
      sx={{
        px: classicNotice && !phone ? 2 : 1.5,
        height: TOP_BAR_ROW,
        flexShrink: 0,
        minWidth: 0,
        borderBottom: "1px solid",
        borderColor: "divider",
        bgcolor: "background.paper",
        ...(classicNotice && {
          height: "auto",
          minHeight: TOP_BAR_ROW,
          gap: 1,
          flexWrap: "wrap",
          py: 0.75,
        }),
        ...(phone && { "& button": compactTarget }),
        [narrow]: {
          flexWrap: "wrap",
          rowGap: 0.5,
          columnGap: 1,
          height: "auto",
          minHeight: TOP_BAR_ROW,
          py: 0.5,
          "& > :not(style) ~ :not(style)": { ml: 0 },
        },
      }}
    >
      <KeyHintTooltip title={`Back to ${backLabel}`} action="escape">
        <Button
          size="small"
          color="inherit"
          onClick={onBack}
          startIcon={<Iconify icon="solar:arrow-left-linear" width={16} />}
          sx={{
            flexShrink: 0,
            color: "text.secondary",
            minWidth: 0,
            ...compactTarget,
          }}
        >
          {backLabel}
        </Button>
      </KeyHintTooltip>
      <Box
        sx={{ width: "1px", height: 20, bgcolor: "divider", flexShrink: 0 }}
      />
      {(row && (phone || classicNotice)) ||
      (!row && (classicNotice || rowId)) ? (
        <Typography
          typography="s1"
          fontWeight={600}
          data-testid="tc-task-title"
          sx={{
            minWidth: 0,
            overflowWrap: "anywhere",
            flex: phone ? "1 0 100%" : "1 1 auto",
          }}
        >
          {!row ? (
            "Task"
          ) : syntheticNumber ? (
            `Task ${syntheticNumber}`
          ) : (
            <>
              {label && !labelAlreadyInTitle ? `${label} · ` : null}
              <Box component="span">{row.title}</Box>
            </>
          )}
        </Typography>
      ) : row ? (
        <>
          <Typography
            typography="m3"
            fontWeight="fontWeightSemiBold"
            sx={{
              flexShrink: 0,
              fontVariantNumeric: "tabular-nums",
              [narrow]: {
                maxWidth: "28%",
                overflow: "hidden",
                textOverflow: "ellipsis",
                whiteSpace: "nowrap",
              },
            }}
          >
            {row.label}
          </Typography>
          <Box
            sx={{
              minWidth: 60,
              flex: "0 1 auto",
              [narrow]: { minWidth: 0, flex: "1 1 60px" },
            }}
          >
            <OneLine
              text={row.title}
              sx={{ typography: "s1", fontWeight: 500 }}
            />
          </Box>
        </>
      ) : null}
      {taskId ? (
        <Box sx={{ flexShrink: 0, display: "flex" }}>
          <CopyId
            id={taskId}
            label="Task id"
            short={4}
            sx={{
              px: 0.5,
              ...compactTarget,
              "& .MuiTypography-root": { display: "none" },
            }}
          />
        </Box>
      ) : null}
      <ExpectedCard row={row} noExample={noExample} phone={phone} />
      {row?.source?.ref && (!classicNotice || mixed || row.source.trace_id) ? (
        <CustomTooltip
          describeChild
          show
          size="small"
          title={`This task came from the production conversation ${row.source.ref} in ${row.source.project_name ?? "Observe"}. Opens its trace.`}
        >
          <Button
            size="small"
            color="inherit"
            onClick={onOpenSource}
            endIcon={<Iconify icon="solar:arrow-right-up-linear" width={14} />}
            sx={{
              flexShrink: 0,
              typography: "s2",
              color: "text.secondary",
              display: { xs: "none", lg: "inline-flex" },
            }}
          >
            From session {row.source.ref}
          </Button>
        </CustomTooltip>
      ) : null}
      {!classicNotice && selectionCount > shownRuns ? (
        <Typography
          typography="s3"
          color="text.secondary"
          sx={{
            flexShrink: 0,
            whiteSpace: "nowrap",
            display: { xs: "none", xl: "block" },
          }}
        >
          {shownRuns} of {selectionCount} runs
          {selectionCount > 4 ? (
            <>
              {" · "}
              <Box
                component="button"
                type="button"
                onClick={onCards}
                sx={quietLink}
              >
                Cards
              </Box>
            </>
          ) : null}
        </Typography>
      ) : null}
      {mixed && !phone ? (
        <Box
          sx={{
            display: "flex",
            alignItems: "center",
            justifyContent: "flex-end",
            flexWrap: "wrap",
            gap: 1,
            minWidth: 0,
            maxWidth: "100%",
            ml: "auto",
            [narrow]: { flexBasis: "100%", justifyContent: "space-between" },
          }}
        >
          {notice}
          {actionBar}
        </Box>
      ) : phone ? (
        <>
          {notice}
          {actionBar}
        </>
      ) : (
        <>
          {actionBar}
          {notice}
        </>
      )}
    </Stack>
  );
}

TopBar.propTypes = {
  row: PropTypes.object,
  rowId: PropTypes.string,
  noExample: PropTypes.bool,
  onBack: PropTypes.func.isRequired,
  backLabel: PropTypes.string.isRequired,
  onCopyLink: PropTypes.func.isRequired,
  onAskFalcon: PropTypes.func.isRequired,
  blind: PropTypes.bool,
  onBlind: PropTypes.func,
  onOpenSource: PropTypes.func,
  lanePicker: PropTypes.node,
  classicNotice: PropTypes.oneOf(Object.keys(CLASSIC_NOTICE)),
  phone: PropTypes.bool,
  shownRuns: PropTypes.number,
  selectionCount: PropTypes.number,
  onCards: PropTypes.func,
};
