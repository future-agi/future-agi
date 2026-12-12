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

// A finding with no headline leads with its detail's first sentence.
const withLead = (finding) => {
  const { headline, rest } = splitFirstSentence(finding.detail);
  return { ...finding, headline, detail: rest };
};

function Finding({ finding: given, index, expandable = false }) {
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
          ? {
              xs: "16px minmax(0, 1fr) 28px",
              md: "20px minmax(0, 1fr) auto 28px",
            }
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
        sx={{ fontVariantNumeric: "tabular-nums", lineHeight: "22px" }}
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
              width={14}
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
        sx={{
          pt: "1px",
          maxWidth: 220,
          minWidth: 0,
          ...(expandable && {
            gridColumn: { xs: "2 / -1", md: "auto" },
            gridRow: { xs: 2, md: "auto" },
            justifySelf: { xs: "start", md: "end" },
            mt: { xs: categories.length ? 0.75 : 0, md: 0 },
          }),
        }}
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
                  width={14}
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
};

/** The executive summary: numbered, scannable findings with their citations. */
export default function Findings({ summary, engine }) {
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
  if (!findings.length)
    return (
      <Typography variant="body2" color="text.secondary">
        The summary found nothing it could state with numbers from this run. The
        categories below are complete.
      </Typography>
    );
  // In the hub the verdict is read from where the run's engine records it,
  // as the Checks row in "How this report was made" reads it.
  const note = verificationNote(
    summary,
    findings.length,
    inHub ? engine : undefined,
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
            width={14}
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

Findings.propTypes = { summary: PropTypes.object, engine: PropTypes.object };
