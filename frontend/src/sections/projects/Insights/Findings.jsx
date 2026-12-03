import React from "react";
import PropTypes from "prop-types";
import { Box, Stack, Tooltip, Typography } from "@mui/material";
import { useTheme } from "@mui/material/styles";
import Iconify from "src/components/iconify";
import { CitedText } from "./Citation";
import { categoriesFor } from "./insightsDistribution";
import {
  citationBudget,
  normalizeFindings,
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

function Finding({ finding, index, renderActions }) {
  const report = useReport();
  const categories = categoriesFor(finding.categoryIds, report.categoriesById);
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
        gridTemplateColumns: "20px minmax(0, 1fr) auto",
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
        {(finding.detail || finding.trailingRefs.length > 0) && (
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
        {finding.action && (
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
    </Box>
  );
}

Finding.propTypes = {
  finding: PropTypes.object.isRequired,
  index: PropTypes.number.isRequired,
  renderActions: PropTypes.func,
};

/**
 * The executive summary: numbered, scannable findings with their citations.
 * `renderActions(finding)`, when given, adds a finding's next steps under its
 * categories (the simulation run page's Improve agent and Debug).
 */
export default function Findings({ summary, renderActions }) {
  if (!summary || summary.error)
    return (
      <Typography variant="body2" color="text.secondary">
        Analysis is complete, but the summary could not be written. This is a
        partial report; the categories, statistics and evidence remain
        available.
      </Typography>
    );
  const findings = normalizeFindings(summary);
  if (!findings.length)
    return (
      <Typography variant="body2" color="text.secondary">
        The summary found nothing it could state with numbers from this run. The
        categories below are complete.
      </Typography>
    );
  const note = verificationNote(summary, findings.length);
  return (
    <Box component="section" aria-label="Findings">
      <Box component="ol" sx={{ m: 0, p: 0, listStyle: "none" }}>
        {findings.map((finding, index) => (
          <Finding
            key={index}
            finding={finding}
            index={index}
            renderActions={renderActions}
          />
        ))}
      </Box>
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
          {note.text}. Hover <b>#n</b> to preview an example.
        </Typography>
      </Stack>
    </Box>
  );
}

Findings.propTypes = {
  summary: PropTypes.object,
  renderActions: PropTypes.func,
};
