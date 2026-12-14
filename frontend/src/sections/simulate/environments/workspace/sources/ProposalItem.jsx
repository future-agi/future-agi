import PropTypes from "prop-types";
import { useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  Checkbox,
  Collapse,
  IconButton,
  Link,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import CustomTooltip from "src/components/tooltip";
import usePrefersReducedMotion from "../../components/usePrefersReducedMotion";
import { neutralCheckboxSx } from "../runs/detail/trace/traceTable.constants";
import ChatMarkdown from "../../buildEnvironment/console/ChatMarkdown";
import PersonalDataChoice from "./PersonalDataChoice";
import {
  PROPOSALS_COPY as COPY,
  PROPOSAL_KINDS,
  isPickable,
} from "./proposals";

const linkSx = {
  mt: 0.5,
  typography: "s3",
  color: "text.tertiary",
  textAlign: "left",
  display: "block",
  "&:hover": { color: "text.primary", textDecoration: "underline" },
};

/**
 * One proposed change: checkbox, what it adds, the passage it came from and
 * a link to that spot. Blocked items carry their way out (pick a side, supply
 * the records, leave the rows out); personal data carries its choice.
 */
export default function ProposalItem({
  item,
  inset,
  checked,
  hideCheckbox,
  edit,
  onToggle,
  onEdit,
  onOpenSource,
  onPick,
  onSupply,
  onLeaveOut,
  onChoose,
  personalReplaced,
  foldText,
}) {
  const [editing, setEditing] = useState(false);
  const timeout = usePrefersReducedMotion() ? 0 : "auto";
  const pickable = isPickable(item);
  const kind = PROPOSAL_KINDS[item.kind];
  const rule = item.kind === "rule";
  // An unticked rule isn't dropped: it goes in as reference, just not graded.
  const notGraded = rule && pickable && !hideCheckbox && !checked;
  const ruleText = edit ?? item.rule ?? item.title.replace(/^Rule:\s*/, "");
  // A rule's wording, or one field of what else it adds (an approval scope).
  const editable = Boolean(onEdit) && (rule || Boolean(item.editable));
  const editValue = rule
    ? ruleText
    : edit ?? item.actor?.[item.editable?.field] ?? "";

  if (item.kind === "reference")
    return (
      <ReferenceItem
        item={item}
        inset={inset}
        folded={foldText}
        onOpen={
          onOpenSource &&
          (() => onOpenSource(item.cite?.sourceId, item.cite?.at))
        }
      />
    );

  return (
    <Stack
      direction="row"
      spacing={1.25}
      sx={{
        px: inset,
        py: 1.25,
        borderTop: "1px solid",
        borderColor: "divider",
        "& .pi-actions": { opacity: editing ? 1 : 0 },
        "&:hover .pi-actions, &:focus-within .pi-actions": { opacity: 1 },
      }}
    >
      <Checkbox
        size="small"
        checked={pickable && checked}
        disabled={!pickable}
        onChange={onToggle}
        inputProps={{ "aria-label": item.title }}
        sx={{
          ...neutralCheckboxSx,
          p: 0,
          mt: "1px",
          alignSelf: "flex-start",
          // A choice isn't a change to pick; Add and Reject decide it.
          ...(item.kind === "personal" && { visibility: "hidden" }),
          ...(hideCheckbox && { display: "none" }),
        }}
      />
      <Box sx={{ flex: 1, minWidth: 0 }}>
        <Stack direction="row" spacing={0.75} alignItems="flex-start">
          {item.blocking && kind && (
            <Iconify
              icon={kind.icon}
              width={14}
              sx={{ color: "status.warning.fg", flexShrink: 0, mt: "2px" }}
            />
          )}
          {/* The group heading names the kind, so a rule reads as the rule. */}
          <Typography
            sx={{
              typography: "s1",
              fontWeight: 500,
              flex: 1,
              minWidth: 0,
              color: notGraded ? "text.secondary" : "text.primary",
              transition: timeout === 0 ? "none" : "color .15s ease",
            }}
          >
            {rule ? ruleText : item.title}
          </Typography>
          {editable && pickable && (
            <CustomTooltip
              show
              arrow
              describeChild
              title={rule ? COPY.editHint : COPY.editOtherHint}
            >
              {editing ? (
                <Button
                  size="small"
                  variant="outlined"
                  onClick={() => setEditing(false)}
                  sx={{ minWidth: 0, py: 0, px: 1, flexShrink: 0 }}
                >
                  {COPY.editDone}
                </Button>
              ) : (
                <IconButton
                  size="small"
                  className="pi-actions"
                  aria-label={rule ? COPY.editRule : COPY.edit}
                  onClick={() => setEditing(true)}
                  sx={{
                    p: 0.25,
                    color: "text.tertiary",
                    flexShrink: 0,
                    "&:hover": { color: "text.primary" },
                  }}
                >
                  <Iconify icon="solar:pen-linear" width={14} />
                </IconButton>
              )}
            </CustomTooltip>
          )}
          {item.inferred && (
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {COPY.inferred}
            </Typography>
          )}
        </Stack>
        <Collapse in={notGraded} timeout={timeout} unmountOnExit>
          <Typography
            sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
          >
            {COPY.notGraded}
          </Typography>
        </Collapse>
        {item.detail &&
          (item.blocking ||
            ["missing", "conflict", "unreadable"].includes(item.kind)) && (
            <Typography
              sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
            >
              {item.detail}
            </Typography>
          )}
        {item.kind === "missing" && item.present !== false && (
          <Typography
            sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
          >
            {item.affects?.length
              ? COPY.missingAffects(item.affects.length)
              : COPY.missingKept}
          </Typography>
        )}
        <Collapse
          in={!rule && edit != null && !editing}
          timeout={timeout}
          unmountOnExit
        >
          <Typography
            sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
          >
            {COPY.edited(item.editable?.label, edit)}
          </Typography>
        </Collapse>
        <Collapse in={editing} timeout={timeout} unmountOnExit>
          <TextField
            size="small"
            fullWidth
            autoFocus
            label={rule ? COPY.ruleLabel : item.editable?.label}
            value={editValue}
            onChange={(event) => onEdit(event.target.value)}
            onKeyDown={(event) => event.key === "Enter" && setEditing(false)}
            sx={{ mt: 0.75 }}
          />
        </Collapse>
        {personalReplaced && (
          <Typography
            sx={{ mt: 0.5, typography: "s3", color: "text.tertiary" }}
          >
            {COPY.personalReplaced}
          </Typography>
        )}
        {/* A file that couldn't be read has nothing to point at. */}
        {item.cite && item.kind !== "unreadable" && (
          <>
            {item.cite.excerpt &&
              item.cite.excerpt.trim() !== String(item.rule || "").trim() &&
              item.kind !== "table" && (
                <Typography
                  sx={{
                    mt: 0.5,
                    pl: 1,
                    borderLeft: "1px solid",
                    borderColor: "divider",
                    typography: "s3",
                    color: "text.secondary",
                  }}
                >
                  {`“${item.cite.excerpt}”`}
                </Typography>
              )}
            {onOpenSource ? (
              <ButtonBase
                onClick={() => onOpenSource(item.cite.sourceId, item.cite.at)}
                sx={linkSx}
              >
                {COPY.from(item.cite.ref)}
              </ButtonBase>
            ) : (
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                {COPY.from(item.cite.ref)}
              </Typography>
            )}
          </>
        )}
        {item.kind === "conflict" && (
          <Stack spacing={0.5} sx={{ mt: 0.75 }} role="radiogroup">
            {item.options.map((option) => {
              const on = item.pick?.sourceId === option.sourceId;
              return (
                <ButtonBase
                  key={option.sourceId}
                  role="radio"
                  aria-checked={on}
                  onClick={() => onPick(option)}
                  sx={{
                    justifyContent: "flex-start",
                    gap: 0.75,
                    typography: "s3",
                    textAlign: "left",
                  }}
                >
                  <Iconify
                    icon={
                      on ? "solar:check-circle-bold" : "solar:circle-linear"
                    }
                    width={14}
                    sx={{ flexShrink: 0 }}
                  />
                  {COPY.conflictOption(option)}
                </ButtonBase>
              );
            })}
          </Stack>
        )}
        {item.kind === "missing" && (
          <Stack direction="row" spacing={1} sx={{ mt: 0.75 }}>
            <Button
              size="small"
              variant="outlined"
              onClick={(event) => onSupply(event.currentTarget)}
            >
              {COPY.supply}
            </Button>
            <Button size="small" variant="outlined" onClick={onLeaveOut}>
              {COPY.leaveOut}
            </Button>
          </Stack>
        )}
        {item.kind === "personal" && (
          <Box sx={{ mt: 0.75 }}>
            <PersonalDataChoice
              compact
              suggested={item.suggested}
              choice={item.choice}
              onChoose={onChoose}
            />
          </Box>
        )}
      </Box>
    </Stack>
  );
}

ProposalItem.propTypes = {
  item: PropTypes.shape({
    id: PropTypes.string.isRequired,
    kind: PropTypes.string.isRequired,
    title: PropTypes.string.isRequired,
    detail: PropTypes.string,
    rule: PropTypes.string,
    inferred: PropTypes.bool,
    blocking: PropTypes.bool,
    present: PropTypes.bool,
    affects: PropTypes.array,
    options: PropTypes.array,
    pick: PropTypes.object,
    actor: PropTypes.object,
    // The one field of a non-rule item that can be edited before adding.
    editable: PropTypes.shape({
      field: PropTypes.string.isRequired,
      label: PropTypes.string.isRequired,
    }),
    suggested: PropTypes.string,
    choice: PropTypes.string,
    cite: PropTypes.shape({
      sourceId: PropTypes.string,
      ref: PropTypes.string,
      excerpt: PropTypes.string,
      at: PropTypes.string,
    }),
  }).isRequired,
  inset: PropTypes.number.isRequired,
  checked: PropTypes.bool,
  // One change only: Add and Reject already decide it.
  hideCheckbox: PropTypes.bool,
  // The rule's wording as edited, if it was.
  edit: PropTypes.string,
  onToggle: PropTypes.func,
  onEdit: PropTypes.func,
  // (sourceId, at): opens the file at the cited spot.
  onOpenSource: PropTypes.func,
  onPick: PropTypes.func,
  // Gets the button to anchor the Add source menu on.
  onSupply: PropTypes.func,
  onLeaveOut: PropTypes.func,
  onChoose: PropTypes.func,
  personalReplaced: PropTypes.bool,
  // A reference shows its facts with its passages folded behind Show text.
  foldText: PropTypes.bool,
};

/*
  A whole file joining as background: what it is and how it's used, then
  what it says by section. No checkbox: Add and Reject decide it.
*/
// Passages shown before "Show all".
const SHOWN = 6;
const PASSAGES_SX = {
  display: "grid",
  gridTemplateColumns: "80px minmax(0, 1fr)",
  borderColor: "divider",
  "& > *": { borderBottom: "1px solid", borderColor: "divider", py: 0.75 },
};

const PASSAGE_TEXT_SX = {
  typography: "s1",
  "& p": { m: 0, mb: 1, whiteSpace: "pre-line" },
  "& > :first-child": { mt: 0 },
  "& > :last-child": { mb: 0 },
};

// A span, so a read-only review's disabled fieldset doesn't disable reading.
const toggleProps = { component: "span", role: "button" };

function ReferenceItem({ item, inset, folded, onOpen }) {
  const [all, setAll] = useState(false);
  const [open, setOpen] = useState(!folded);
  const timeout = usePrefersReducedMotion() ? 0 : "auto";
  const read = item.read || { sections: 0, words: 0, passages: [] };
  const rows = read.passages;
  // A passage's section shows only where it changes from the one before.
  const cells = (from, to) =>
    rows.slice(from, to).map((passage, i) => {
      const n = from + i;
      return [
        <Typography
          key={`${passage.id}-where`}
          sx={{
            typography: "s1",
            color: "text.tertiary",
            fontVariantNumeric: "tabular-nums",
          }}
        >
          {n === 0 || rows[n - 1].where !== passage.where
            ? passage.where.replace(/^section /, "")
            : ""}
        </Typography>,
        // Files keep their Markdown and line breaks, as the file has them.
        <ChatMarkdown
          key={`${passage.id}-text`}
          text={passage.text}
          dim
          sx={PASSAGE_TEXT_SX}
        />,
      ];
    });
  const fileSx = {
    typography: "s1",
    fontWeight: 500,
    color: "text.primary",
    textDecoration: "underline",
    textUnderlineOffset: 3,
    textDecorationColor: (theme) => theme.palette.text.disabled,
    "&:hover": { textDecorationColor: "currentColor" },
  };
  let file = item.cite?.ref;
  if (onOpen)
    file = (
      <ButtonBase onClick={onOpen} sx={fileSx}>
        {file}
      </ButtonBase>
    );
  else if (item.cite?.href)
    file = (
      <Link
        href={item.cite.href}
        target="_blank"
        rel="noopener noreferrer"
        sx={fileSx}
      >
        {file}
      </Link>
    );
  const readValue = COPY.reference.readValue(item);
  const facts = [
    [COPY.reference.file, file],
    [
      COPY.reference.usedAs,
      COPY.reference.usedAsValue(item.testedAgent, item.role),
    ],
    [COPY.reference.rules, COPY.reference.rulesValue(item)],
    [COPY.reference.read, readValue],
  ].filter(([, value]) => value);
  return (
    <Box sx={{ px: inset, pb: 2 }}>
      <Box component="table" sx={{ borderCollapse: "collapse", mb: 1.5 }}>
        <Box component="tbody">
          {facts.map(([label, value]) => (
            <Box component="tr" key={label}>
              <Box
                component="td"
                sx={{
                  typography: "s1",
                  color: "text.tertiary",
                  width: 88,
                  py: 0.5,
                  pr: 1.5,
                  verticalAlign: "top",
                }}
              >
                {label}
              </Box>
              <Box
                component="td"
                sx={{ typography: "s1", color: "text.primary", py: 0.5 }}
              >
                {value}
              </Box>
            </Box>
          ))}
        </Box>
      </Box>
      {read.passages.length > 0 && folded && (
        <ButtonBase
          {...toggleProps}
          aria-expanded={open}
          onClick={() => setOpen((value) => !value)}
          sx={{ display: "block", typography: "s3", color: "primary.main" }}
        >
          {COPY.reference.showText}
        </ButtonBase>
      )}
      {read.passages.length > 0 && (
        <Collapse in={open} timeout={timeout} unmountOnExit>
          <Box sx={{ ...PASSAGES_SX, borderTop: "1px solid" }}>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {COPY.reference.section}
            </Typography>
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {COPY.reference.says}
            </Typography>
            {cells(0, SHOWN)}
          </Box>
          {/* The rest slide open under the first six. */}
          <Collapse in={all} timeout={timeout} unmountOnExit>
            <Box sx={PASSAGES_SX}>{cells(SHOWN)}</Box>
          </Collapse>
          {read.passages.length > SHOWN && (
            <ButtonBase
              {...toggleProps}
              onClick={() => setAll((value) => !value)}
              sx={{
                mt: 0.75,
                typography: "s1",
                fontWeight: 500,
                color: "text.secondary",
                textDecoration: "underline",
                textUnderlineOffset: 3,
              }}
            >
              {all
                ? COPY.reference.showFewer
                : COPY.reference.showAll(read.passages.length)}
            </ButtonBase>
          )}
        </Collapse>
      )}
    </Box>
  );
}

ReferenceItem.propTypes = {
  item: PropTypes.object.isRequired,
  inset: PropTypes.number.isRequired,
  folded: PropTypes.bool,
  onOpen: PropTypes.func,
};
