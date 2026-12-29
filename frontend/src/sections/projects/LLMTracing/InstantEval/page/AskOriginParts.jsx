import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Box,
  Button,
  Divider,
  IconButton,
  ListItemIcon,
  ListItemText,
  Menu,
  MenuItem,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { alpha, useTheme } from "@mui/material/styles";
import { ConfirmDialog } from "src/components/custom-dialog";
import Iconify from "src/components/iconify";
import { ANSWER_TYPES } from "../instantEvalPayloads";
import { unitMeta } from "../instantEvalUnits";
import { problemAnswerColor } from "../results/answerColors";
import { splitSides, splitTitle } from "./askOrigin";
import { windowLabel } from "./askFormat";
import { VizCard } from "./viz/vizParts";

// The answers a split side gave a question, without failures and skips.
const answeredOf = (answers = {}) =>
  Object.entries(answers)
    .filter(([label]) => !label.startsWith("__"))
    .reduce((sum, [, n]) => sum + (n || 0), 0);

const pct = (share) => `${(share * 100).toFixed(1)}%`;

/**
 * A run its change explanation split by version (or model, or the time of
 * the change): the Yes share of each side as a bar, the newer side's number
 * red when it has more of the problem answer. The two sides add up to the run, so
 * they average back to the headline answer above. Nothing without a split
 * both sides of which were answered.
 */
export function SplitCard({ split: read, question, origin, unit, runWindow }) {
  const theme = useTheme();
  // The server names the split by its value; the origin kept its label.
  const split = read && { ...read, label: read.label || origin?.split?.label };
  if (!split?.available || !question) return null;
  if (question.answerType === ANSWER_TYPES.CATEGORY) return null;
  const configId = question.configId;
  const sides = ["with", "without"].map((key) => {
    const answers = split[key]?.answers?.[configId] || {};
    const answered = answeredOf(answers);
    return { key, answered, yes: answered ? (answers.Yes || 0) / answered : 0 };
  });
  if (sides.some((side) => !side.answered)) return null;
  const [newer, rest] = sides;
  // The answer the bars' colours mark. A neutral question has no worse side.
  const problem = question.problemAnswer;
  const worse =
    (problem === "Yes" && newer.yes > rest.yes) ||
    (problem === "No" && newer.yes < rest.yes);
  const meta = unitMeta(unit);
  const names = splitSides(split, meta.plural);
  const total = (split.with?.n || 0) + (split.without?.n || 0);
  const newerShare = total
    ? Math.round(((split.with?.n || 0) / total) * 100)
    : 0;
  const onNewer =
    split.by === "window"
      ? `${newerShare}% of these ${meta.plural} came after the change`
      : `${newerShare}% of these ${meta.plural} ran on ${split.label || split.value}`;
  // The days both sides were read, as the design names them.
  const days = windowLabel(runWindow);
  const caption = `Yes share for ${names.with} and ${names.without.toLowerCase()}, same days${days ? ` (${days})` : ""} · ${onNewer}`;
  // The whole track is 100%, so a bar is as long as its number says.
  const bar = (label, share, color, isWorse = false) => (
    <Box
      key={label}
      role="group"
      aria-label={`${label}: ${pct(share)} Yes`}
      sx={{
        display: "grid",
        gridTemplateColumns: "170px minmax(0, 1fr) 72px",
        alignItems: "center",
        columnGap: 1.25,
        mt: 1,
      }}
    >
      <Typography variant="s1" noWrap title={label}>
        {label}
      </Typography>
      <Box
        aria-hidden
        sx={{
          height: 14,
          borderRadius: "4px",
          bgcolor: "action.hover",
          overflow: "hidden",
        }}
      >
        <Box
          sx={{
            height: "100%",
            width: `${share * 100}%`,
            bgcolor: color,
          }}
        />
      </Box>
      <Typography
        variant="s1"
        fontWeight={600}
        color={isWorse ? "status.danger.fg" : undefined}
        sx={{ textAlign: "right", fontVariantNumeric: "tabular-nums" }}
      >
        {pct(share)} Yes
      </Typography>
    </Box>
  );
  // Yes in the colour the rest of the page gives it.
  const yesHue = problemAnswerColor(question, "Yes", theme);
  return (
    <VizCard title={splitTitle(split)} label="Split" caption={caption}>
      <Box data-worse={worse ? "newer" : undefined}>
        {bar(names.with, newer.yes, yesHue, worse)}
        {bar(names.without, rest.yes, alpha(yesHue, 0.55))}
      </Box>
    </VizCard>
  );
}

SplitCard.propTypes = {
  // The summary's split: {by, value, at, available, with, without}.
  split: PropTypes.object,
  question: PropTypes.object,
  origin: PropTypes.object,
  unit: PropTypes.string.isRequired,
  // The run's days, [from, to], named in the caption.
  runWindow: PropTypes.arrayOf(PropTypes.string),
};

/**
 * "Differs from Topics": a sample's Yes share outside its own margin of
 * Topics' resolution rate. Agreement is no news, so it shows nothing.
 */
export function AgreementChip({ agreement, answered }) {
  if (!agreement?.differs) return null;
  // Topics' figure here counts a handover the user asked for as resolved,
  // which its Resolved share does not: the tip names that measure.
  const tip = `${pct(agreement.yes)} Yes vs Topics ${pct(agreement.topics)} resolved or handed over on request, give or take ${agreement.margin.toFixed(1)} points on a random ${answered.toLocaleString()}. A handover the user asked for counts as Yes.`;
  return (
    <Tooltip title={tip} arrow describeChild>
      <Stack
        direction="row"
        spacing={0.5}
        alignItems="center"
        tabIndex={0}
        sx={{
          px: 1,
          py: 0.25,
          borderRadius: "4px",
          bgcolor: "action.hover",
          color: "text.secondary",
          cursor: "help",
          alignSelf: "center",
        }}
      >
        <Iconify icon="solar:info-circle-linear" width={13} />
        <Typography variant="s1" component="span">
          Differs from Topics
        </Typography>
      </Stack>
    </Tooltip>
  );
}

AgreementChip.propTypes = {
  // {differs, yes, topics, margin}: see useAskOrigin's agreement().
  agreement: PropTypes.object,
  answered: PropTypes.number,
};

/**
 * The hub run's ⋯ menu: the larger random run of a "did it resolve?"
 * question asked of the rows in view, edit it as a new question, its
 * evaluator in Evals, its answers as CSV with Jev's reasons, its link, and
 * Delete (asked first; not while it is still answering).
 */
export function HubRunMenu({
  questions,
  larger,
  keep,
  explain,
  canEdit = true,
  onEditAsNew,
  onOpenEvaluator,
  onExport,
  onCopyLink,
  onDelete,
  deleting = false,
  deleteDisabledReason,
  deleteTitle,
}) {
  const [anchor, setAnchor] = useState(null);
  const [confirm, setConfirm] = useState(false);
  const [keepConfirm, setKeepConfirm] = useState(false);
  const close = () => setAnchor(null);
  const evaluator = questions.find((question) => question.templateId);
  const pick = (action) => () => {
    close();
    action?.();
  };
  return (
    <>
      <IconButton
        size="small"
        aria-label="More actions"
        aria-haspopup="menu"
        onClick={(event) => setAnchor(event.currentTarget)}
        sx={{ border: "1px solid", borderColor: "divider" }}
      >
        <Iconify icon="solar:menu-dots-bold" width={16} />
      </IconButton>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={close}
        anchorOrigin={{ vertical: "bottom", horizontal: "right" }}
        transformOrigin={{ vertical: "top", horizontal: "right" }}
      >
        {/* Keep answering: the question answers every new row as a live
            eval; once on, the same item stops it (ask.js:712). */}
        {keep && (
          <MenuItem
            disabled={keep.disabled || (keep.live && Boolean(keep.stopBlocked))}
            onClick={() => {
              close();
              if (keep.live) keep.onStop();
              else setKeepConfirm(true);
            }}
          >
            <ListItemIcon>
              <Iconify
                icon={
                  keep.live
                    ? "solar:minus-circle-linear"
                    : "solar:play-circle-linear"
                }
                width={14}
              />
            </ListItemIcon>
            <ListItemText
              secondary={(keep.live && keep.stopBlocked) || undefined}
            >
              {keep.live
                ? `Stop answering new ${keep.plural}`
                : "Keep answering"}
            </ListItemText>
          </MenuItem>
        )}
        {/* A new report on why the rows got the problem answer. */}
        {explain && (
          <MenuItem
            disabled={explain.disabled}
            title={explain.title}
            onClick={pick(explain.onClick)}
          >
            <ListItemIcon>
              <Iconify icon="solar:stars-minimalistic-linear" width={14} />
            </ListItemIcon>
            <ListItemText>{explain.label}</ListItemText>
          </MenuItem>
        )}
        {larger && (
          <MenuItem onClick={pick(larger.onClick)}>
            <ListItemIcon>
              <Iconify icon="solar:magic-stick-3-linear" width={14} />
            </ListItemIcon>
            <ListItemText secondary="The same question on a random 1,000">
              {larger.label}
            </ListItemText>
          </MenuItem>
        )}
        {larger && <Divider />}
        <MenuItem disabled={!canEdit} onClick={pick(onEditAsNew)}>
          <ListItemIcon>
            <Iconify icon="solar:pen-linear" width={14} />
          </ListItemIcon>
          <ListItemText>Edit as a new question</ListItemText>
        </MenuItem>
        <MenuItem
          disabled={!evaluator}
          onClick={pick(() => onOpenEvaluator(evaluator))}
        >
          <ListItemIcon>
            <Iconify icon="solar:checklist-linear" width={14} />
          </ListItemIcon>
          <ListItemText>Open the evaluator in Evals</ListItemText>
        </MenuItem>
        <MenuItem disabled={!onExport} onClick={pick(onExport)}>
          <ListItemIcon>
            <Iconify icon="solar:download-linear" width={14} />
          </ListItemIcon>
          <ListItemText>Export answers (CSV)</ListItemText>
        </MenuItem>
        <MenuItem onClick={pick(onCopyLink)}>
          <ListItemIcon>
            <Iconify icon="solar:link-linear" width={14} />
          </ListItemIcon>
          <ListItemText>Copy link to this run</ListItemText>
        </MenuItem>
        <Divider />
        <MenuItem
          disabled={Boolean(deleteDisabledReason) || !onDelete}
          title={deleteTitle}
          onClick={() => {
            close();
            setConfirm(true);
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:trash-bin-trash-linear" width={14} />
          </ListItemIcon>
          <ListItemText secondary={deleteDisabledReason || undefined}>
            Delete
          </ListItemText>
        </MenuItem>
      </Menu>
      <ConfirmDialog
        open={confirm}
        onClose={() => setConfirm(false)}
        title="Delete this run?"
        content="Its answers go with it. The question stays saved as an evaluator in Evals."
        action={
          <Button
            variant="contained"
            color="error"
            disabled={deleting}
            onClick={async () => {
              await onDelete?.();
              setConfirm(false);
            }}
          >
            Delete
          </Button>
        }
      />
      {keep && (
        <ConfirmDialog
          open={keepConfirm}
          onClose={() => setKeepConfirm(false)}
          title={`Keep answering new ${keep.plural}?`}
          // Without an AI key a live question would answer nothing: the
          // dialog says so and cannot start one.
          content={keep.blocked ? `${keep.what} ${keep.blocked}` : keep.what}
          action={
            <Button
              variant="contained"
              color="primary"
              disabled={keep.disabled || Boolean(keep.blocked)}
              onClick={async () => {
                setKeepConfirm(false);
                await keep.onStart();
              }}
            >
              Keep answering
            </Button>
          }
        />
      )}
    </>
  );
}

HubRunMenu.propTypes = {
  questions: PropTypes.array.isRequired,
  // Keep answering: {live, plural, what, disabled, onStart, onStop}, where
  // `what` says what a start saves and bills; or nothing where it can't.
  keep: PropTypes.shape({
    live: PropTypes.bool,
    plural: PropTypes.string.isRequired,
    what: PropTypes.string.isRequired,
    disabled: PropTypes.bool,
    // Why it cannot start (no AI key), said in the dialog; null when it can.
    blocked: PropTypes.string,
    // Why a live task cannot be stopped yet (not running); null when it can.
    stopBlocked: PropTypes.string,
    onStart: PropTypes.func.isRequired,
    onStop: PropTypes.func.isRequired,
  }),
  // The random 1,000's way in: {label, onClick}, or null.
  larger: PropTypes.shape({
    label: PropTypes.string.isRequired,
    onClick: PropTypes.func.isRequired,
  }),
  // Explain "<answer>" in Insights: {label, onClick, disabled, title}, or
  // null before anything is answered.
  explain: PropTypes.shape({
    label: PropTypes.string.isRequired,
    onClick: PropTypes.func.isRequired,
    disabled: PropTypes.bool,
    title: PropTypes.string,
  }),
  // Off for a Viewer, who reads the run but can't start one.
  canEdit: PropTypes.bool,
  onEditAsNew: PropTypes.func.isRequired,
  onOpenEvaluator: PropTypes.func.isRequired,
  onExport: PropTypes.func,
  onCopyLink: PropTypes.func.isRequired,
  onDelete: PropTypes.func,
  deleting: PropTypes.bool,
  // Why Delete is off (a run still answering), or nothing.
  deleteDisabledReason: PropTypes.string,
  // Delete's tooltip where it is off for another reason (a Viewer).
  deleteTitle: PropTypes.string,
};
