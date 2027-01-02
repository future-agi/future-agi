import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, IconButton, Stack, Tooltip, Typography } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";
import { CitedText } from "./Citation";
import { categoriesFor } from "./insightsDistribution";
import {
  bySeverity,
  citationBudget,
  normalizeFindings,
  splitFirstSentence,
  uncheckedParts,
  verificationNote,
} from "./insightsFindings";
import { useReport } from "./reportContext";
import { CategoryLink, cautionColor } from "./parts";

const SEVERITY_LABEL = {
  high: "High severity",
  medium: "Medium severity",
  low: "Low severity",
};

const severityColor = (theme, severity) =>
  ({
    high: theme.palette.status.danger.fg,
    medium: cautionColor(theme),
    low: theme.palette.status.neutral.fg,
  })[severity] || theme.palette.text.disabled;

function SeverityDot({ severity }) {
  const theme = useTheme();
  const dot = (
    <Box
      component="span"
      aria-label={SEVERITY_LABEL[severity]}
      role={severity ? "img" : undefined}
      sx={{
        display: "inline-block",
        width: 8,
        height: 8,
        borderRadius: "50%",
        bgcolor: severityColor(theme, severity),
        flexShrink: 0,
      }}
    />
  );
  return severity ? (
    <Tooltip title={SEVERITY_LABEL[severity]} arrow placement="top">
      {dot}
    </Tooltip>
  ) : (
    dot
  );
}

SeverityDot.propTypes = { severity: PropTypes.string };

const MAX_CHIPS = 2;
// The hub's findings lay out by their own list's width, not the window's:
// in a narrow one the chip goes under the headline, which then has the
// line's whole width.
const WIDE = "@container (min-width: 640px)";

// A finding with no headline leads with its detail's first sentence.
const withLead = (finding) => {
  const { headline, rest } = splitFirstSentence(finding.detail);
  return { ...finding, headline, detail: rest };
};

function Finding({ finding: given, index, expandable = false, renderActions }) {
  const report = useReport();
  const [open, setOpen] = useState(false);
  // In the hub the bold line is all a collapsed finding shows.
  const finding = expandable && !given.headline ? withLead(given) : given;
  const categories = categoriesFor(finding.categoryIds, report.categoriesById);
  const hasMore = Boolean(
    finding.detail || finding.trailingRefs.length > 0 || finding.action,
  );
  // In the hub a finding is its one bold line; the detail and the fix open
  // from the chevron.
  const toggle = expandable && hasMore;
  const showMore = !expandable || open;
  // Past four citations, the rest fold into one "+N".
  const budget = citationBudget(finding, (n) => report.refIndex.has(n));
  const fold = (place) => ({
    hiddenRefs: budget.hidden,
    moreRefs:
      budget.at === place || (place === "detail" && budget.at === "trailing")
        ? budget.more
        : undefined,
  });
  return (
    <Box
      component="li"
      sx={{
        display: "grid",
        gridTemplateColumns: expandable
          ? "20px minmax(0, 1fr) auto 28px"
          : "20px minmax(0, 1fr) auto",
        columnGap: 1.25,
        py: 1.5,
        "&:not(:last-of-type)": {
          borderBottom: "1px solid",
          borderColor: "divider",
        },
      }}
    >
      <Typography
        variant="body2"
        color="text.secondary"
        sx={{ fontVariantNumeric: "tabular-nums", lineHeight: "20px" }}
      >
        {index + 1}
      </Typography>
      <Box sx={{ minWidth: 0 }}>
        <Stack direction="row" spacing={1} alignItems="flex-start">
          <Box sx={{ height: 22, display: "flex", alignItems: "center" }}>
            <SeverityDot severity={finding.severity} />
          </Box>
          <CitedText
            text={finding.headline}
            {...fold("headline")}
            component="p"
            sx={{
              m: 0,
              fontWeight: 600,
              typography: "m3",
              color: "text.primary",
            }}
          />
        </Stack>
        {showMore && (finding.detail || finding.trailingRefs.length > 0) && (
          <CitedText
            text={finding.detail}
            extraRefs={finding.trailingRefs}
            {...fold("detail")}
            component="p"
            sx={{
              m: 0,
              mt: 0.5,
              pl: 2,
              typography: "s1_2",
              color: "text.secondary",
            }}
          />
        )}
        {showMore && finding.action && (
          <Stack
            direction="row"
            spacing={0.75}
            alignItems="flex-start"
            sx={{ mt: 0.75, pl: 2 }}
          >
            <Iconify
              icon="solar:arrow-right-linear"
              width={13}
              sx={{ color: "text.secondary", mt: "3px", flexShrink: 0 }}
            />
            <CitedText
              text={finding.action}
              {...fold("action")}
              component="p"
              sx={{
                m: 0,
                typography: "s1_2",
                color: "text.primary",
              }}
            />
          </Stack>
        )}
      </Box>
      <Stack
        spacing={0.5}
        alignItems="flex-end"
        sx={{ pt: "1px", maxWidth: 220, minWidth: 0 }}
      >
        {categories.slice(0, MAX_CHIPS).map((category) => (
          <CategoryLink
            key={category.id}
            category={category}
            color={report.colorOf(category.id)}
            onClick={report.openCategory}
            maxWidth={220}
          />
        ))}
        {categories.length > MAX_CHIPS && (
          <Tooltip
            arrow
            title={categories
              .slice(MAX_CHIPS)
              .map((c) => c.name)
              .join(", ")}
          >
            <Typography variant="caption" color="text.secondary">
              +{categories.length - MAX_CHIPS} more
            </Typography>
          </Tooltip>
        )}
        {renderActions?.(finding)}
      </Stack>
      {expandable && (
        <Box sx={{ height: 22, display: "flex", alignItems: "center" }}>
          {toggle && (
            <Tooltip title={open ? "Hide details" : "Show details"} arrow>
              <IconButton
                size="small"
                aria-label={open ? "Hide details" : "Show details"}
                aria-expanded={open}
                onClick={() => setOpen((value) => !value)}
              >
                <Iconify
                  icon={
                    open
                      ? "solar:alt-arrow-down-linear"
                      : "solar:alt-arrow-right-linear"
                  }
                  width={13}
                />
              </IconButton>
            </Tooltip>
          )}
        </Box>
      )}
    </Box>
  );
}

Finding.propTypes = {
  finding: PropTypes.object.isRequired,
  index: PropTypes.number.isRequired,
  expandable: PropTypes.bool,
  renderActions: PropTypes.func,
};

// Inside the Insights hub a finding is one line: its number, its headline,
// one category chip and a chevron. The detail and the fix open under the
// headline when the row is clicked. No severity dot: the chip carries colour.
function HubFinding({ finding: given, index }) {
  const report = useReport();
  const [open, setOpen] = useState(false);
  // A finding with no headline leads with its detail's first sentence, so a
  // collapsed row still says something; only the rest opens.
  const finding = given.headline ? given : withLead(given);
  const category = categoriesFor(finding.categoryIds, report.categoriesById)[0];
  const budget = citationBudget(finding, (n) => report.refIndex.has(n));
  const fold = (place) => ({
    hiddenRefs: budget.hidden,
    moreRefs:
      budget.at === place || (place === "detail" && budget.at === "trailing")
        ? budget.more
        : undefined,
  });
  // Refs cited only after the detail open with it, so they count too.
  const canOpen = Boolean(
    finding.detail || finding.action || finding.trailingRefs.length > 0,
  );
  const toggle = () => {
    if (canOpen) setOpen((value) => !value);
  };
  return (
    <Box
      component="li"
      sx={{ borderBottom: "1px solid", borderColor: "divider" }}
    >
      <Box
        role={canOpen ? "button" : undefined}
        tabIndex={canOpen ? 0 : undefined}
        aria-expanded={canOpen ? open : undefined}
        onClick={toggle}
        onKeyDown={(event) => {
          // The chip and the citations inside the row handle their own keys.
          if (event.target !== event.currentTarget) return;
          if (event.key === "Enter" || event.key === " ") {
            event.preventDefault();
            toggle();
          }
        }}
        sx={{
          display: "grid",
          gridTemplateColumns: "20px minmax(0, 1fr) 28px",
          columnGap: 1,
          rowGap: 1,
          alignItems: "start",
          py: 2,
          cursor: canOpen ? "pointer" : "default",
          [WIDE]: { gridTemplateColumns: "20px minmax(0, 1fr) auto 28px" },
          ...(canOpen && {
            "&:hover [data-finding-headline]": {
              textDecoration: "underline",
              textDecorationColor: (theme) => theme.palette.text.disabled,
              textUnderlineOffset: "3px",
            },
          }),
          "&:focus-visible": {
            outline: "2px solid",
            outlineColor: "border.focus",
            outlineOffset: 2,
          },
        }}
      >
        <Typography
          variant="s1"
          component="span"
          color="text.tertiary"
          sx={{ pt: "2px", fontVariantNumeric: "tabular-nums" }}
        >
          {index + 1}
        </Typography>
        <Box sx={{ minWidth: 0, pt: "2px" }}>
          {/* Collapsed, the headline keeps to one line (three in a narrow
              list); its full text is the tooltip, and opening the row shows
              all of it. A row with nothing to open shows its whole
              headline. */}
          <Box
            data-finding-headline=""
            title={canOpen && !open ? finding.headline : undefined}
            sx={{ minWidth: 0 }}
          >
            <CitedText
              text={finding.headline}
              {...fold("headline")}
              component="p"
              sx={{
                m: 0,
                typography: "m3",
                fontWeight: 600,
                color: "text.primary",
                fontVariantNumeric: "tabular-nums",
                ...(canOpen &&
                  !open && {
                    display: "-webkit-box",
                    WebkitLineClamp: 3,
                    WebkitBoxOrient: "vertical",
                    overflow: "hidden",
                    textOverflow: "ellipsis",
                    [WIDE]: { display: "block", whiteSpace: "nowrap" },
                  }),
              }}
            />
          </Box>
          {open && (finding.detail || finding.trailingRefs.length > 0) && (
            <CitedText
              text={finding.detail}
              extraRefs={finding.trailingRefs}
              {...fold("detail")}
              component="p"
              sx={{
                m: 0,
                mt: 0.75,
                typography: "s1",
                color: "text.secondary",
              }}
            />
          )}
          {open && finding.action && (
            <Stack
              direction="row"
              spacing={0.75}
              alignItems="flex-start"
              sx={{ mt: 0.75 }}
            >
              <Iconify
                icon="solar:arrow-right-linear"
                width={13}
                sx={{ color: "text.secondary", mt: "2px", flexShrink: 0 }}
              />
              <CitedText
                text={finding.action}
                {...fold("action")}
                component="p"
                sx={{ m: 0, typography: "s1", color: "text.primary" }}
              />
            </Stack>
          )}
        </Box>
        <Box
          data-finding-category=""
          sx={{
            display: "flex",
            minWidth: 0,
            gridColumn: 2,
            gridRow: 2,
            [WIDE]: {
              justifyContent: "flex-end",
              maxWidth: 220,
              gridColumn: 3,
              gridRow: 1,
            },
          }}
        >
          {category && (
            <CategoryLink
              category={category}
              color={report.colorOf(category.id)}
              // Focuses the category's row below, as the share card does.
              onClick={report.pickCategory || report.openCategory}
              maxWidth={220}
            />
          )}
        </Box>
        <Box
          aria-hidden
          sx={{
            display: "flex",
            justifyContent: "flex-end",
            pt: "4px",
            color: "text.tertiary",
            gridColumn: 3,
            gridRow: 1,
            [WIDE]: { gridColumn: 4 },
          }}
        >
          {canOpen && (
            <Iconify
              icon="solar:alt-arrow-right-linear"
              width={13}
              sx={{
                transition: "transform 120ms",
                transform: open ? "rotate(90deg)" : "none",
              }}
            />
          )}
        </Box>
      </Box>
    </Box>
  );
}

HubFinding.propTypes = {
  finding: PropTypes.object.isRequired,
  index: PropTypes.number.isRequired,
};

/**
 * The executive summary: numbered, scannable findings with their citations.
 * `renderActions(finding)`, when given, adds a finding's next steps under its
 * categories (the simulation run page's Improve agent and Debug).
 */
export default function Findings({ summary, engine, renderActions }) {
  const { inHub } = useInsightsHub();
  if (!summary || summary.error)
    return (
      <Typography variant="body2" color="text.secondary">
        Analysis is complete, but the summary could not be written. This is a
        partial report; the categories, statistics and evidence remain
        available.
      </Typography>
    );
  // In the hub the most severe come first; elsewhere, in the summary's order.
  const normalized = normalizeFindings(summary);
  const findings = inHub ? bySeverity(normalized) : normalized;
  const note = verificationNote(summary, findings.length, engine);
  if (!findings.length) {
    if (!note.checked)
      return (
        <Stack
          direction="row"
          spacing={0.75}
          alignItems="center"
          sx={{ color: "status.warning.fg" }}
        >
          <Iconify icon="solar:danger-triangle-linear" width={13} />
          <Typography variant="body2" color="text.secondary">
            The summary&apos;s findings could not be verified and were held back.
            The categories below are complete.
          </Typography>
        </Stack>
      );
    return (
      <Typography variant="body2" color="text.secondary">
        The summary found nothing it could state with numbers from this run. The
        categories below are complete.
      </Typography>
    );
  }
  // In the hub what the findings were checked against sits in the method
  // popover on the meta line. A failed check still shows here, as a warning,
  // and so does what could not be checked: what it said is not on the page.
  const unchecked = uncheckedParts(summary);
  const warning = note.checked
    ? unchecked &&
      `${unchecked} could not be checked in full against the cited examples. What was not checked is left out.`
    : note.text;
  if (inHub)
    return (
      <Box
        component="section"
        aria-label="Findings"
        sx={{ containerType: "inline-size" }}
      >
        <Box component="ol" sx={{ m: 0, p: 0, listStyle: "none" }}>
          {findings.map((finding, index) => (
            <HubFinding key={index} finding={finding} index={index} />
          ))}
        </Box>
        {warning && (
          <Stack
            direction="row"
            spacing={0.75}
            alignItems="center"
            sx={{ mt: 1, color: "status.warning.fg" }}
          >
            <Iconify icon="solar:danger-triangle-linear" width={13} />
            <Typography variant="caption" color="inherit">
              {warning}
            </Typography>
          </Stack>
        )}
      </Box>
    );
  return (
    <Box component="section" aria-label="Findings">
      <Box component="ol" sx={{ m: 0, p: 0, listStyle: "none" }}>
        {findings.map((finding, index) => (
          <Finding
            key={`${finding.headline}-${index}`}
            finding={finding}
            index={index}
            expandable={inHub}
            renderActions={renderActions}
          />
        ))}
      </Box>
      {/* In the hub the checks sit in "How this report was made"; only a
          warning stays under the findings. */}
      {(!inHub || !note.checked) && (
        <Stack
          direction="row"
          spacing={0.75}
          alignItems="center"
          sx={{
            mt: 0.5,
            color: note.checked ? "text.secondary" : "status.warning.fg",
          }}
        >
          <Iconify
            icon={
              !note.checked
                ? "solar:danger-triangle-linear"
                : note.verifier
                  ? "solar:shield-check-linear"
                  : "solar:check-circle-linear"
            }
            width={13}
            sx={{ color: note.checked ? "status.success.fg" : "inherit" }}
          />
          <Typography variant="caption" color="inherit">
            {note.text}.
            {!inHub && (
              <>
                {" "}
                Hover <b>#n</b> to preview an example.
              </>
            )}
          </Typography>
        </Stack>
      )}
    </Box>
  );
}

Findings.propTypes = {
  summary: PropTypes.object,
  engine: PropTypes.object,
  renderActions: PropTypes.func,
};
