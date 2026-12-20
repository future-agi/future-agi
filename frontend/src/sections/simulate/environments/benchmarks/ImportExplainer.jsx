import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import Iconify from "src/components/iconify";
import {
  IMPORT_EXPLAINER_COPY,
  aboutImportOf,
  importOutcomeOf,
  importScopeOf,
} from "./importExplainerCopy";

// Explains, step by step, what the import does with a public benchmark
// (TH-14318). Copy and logic live in importExplainerCopy.js.

function SectionTitle({ children }) {
  return (
    <Typography
      sx={{ typography: "s3", fontWeight: 600, color: "text.secondary" }}
    >
      {children}
    </Typography>
  );
}
SectionTitle.propTypes = { children: PropTypes.node };

/** Step 1: inside the selected benchmark card. */
export function ImportOutcomeSummary({ benchmark }) {
  const rows = importOutcomeOf(benchmark);
  if (rows.length === 0) return null;
  return (
    <Box
      data-testid="import-outcome-summary"
      sx={{ mt: 1.5, pt: 1.25, borderTop: "1px solid", borderColor: "divider" }}
    >
      <SectionTitle>{IMPORT_EXPLAINER_COPY.outcomeTitle}</SectionTitle>
      <Stack component="ul" spacing={0.5} sx={{ m: 0, mt: 0.75, p: 0 }}>
        {rows.map((row) => (
          <Stack
            key={row.key}
            component="li"
            direction="row"
            spacing={1}
            alignItems="center"
            sx={{ listStyle: "none" }}
          >
            <Iconify
              icon={row.icon}
              width={14}
              sx={{ color: "text.tertiary", flexShrink: 0 }}
            />
            <Typography sx={{ typography: "s2", color: "text.primary" }}>
              {row.text}
            </Typography>
          </Stack>
        ))}
      </Stack>
    </Box>
  );
}
ImportOutcomeSummary.propTypes = { benchmark: PropTypes.object };

/** Step 2: version, split and task scope being imported. */
export function ImportScopeSummary(props) {
  const rows = importScopeOf(props);
  if (rows.length === 0) return null;
  return (
    <Box
      data-testid="import-scope-summary"
      sx={{
        px: 1.5,
        py: 1.25,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: "8px",
      }}
    >
      <SectionTitle>{IMPORT_EXPLAINER_COPY.scopeTitle}</SectionTitle>
      <Stack
        direction="row"
        flexWrap="wrap"
        useFlexGap
        columnGap={3}
        rowGap={0.5}
        sx={{ mt: 0.75 }}
      >
        {rows.map((row) => (
          <Typography
            key={row.key}
            sx={{ typography: "s2", color: "text.primary" }}
          >
            <Box component="span" sx={{ color: "text.tertiary" }}>
              {`${row.label}: `}
            </Box>
            <Box
              component="span"
              sx={
                row.isSubset
                  ? { color: "status.warning.fg", fontWeight: 500 }
                  : undefined
              }
            >
              {row.value}
            </Box>
          </Typography>
        ))}
      </Stack>
    </Box>
  );
}
ImportScopeSummary.propTypes = {
  benchmark: PropTypes.object,
  revision: PropTypes.string,
  taskSelectionMode: PropTypes.oneOf(["all", "subset"]),
  subsetCount: PropTypes.number,
  subsetLabel: PropTypes.string,
};

function AboutRow({ label, items, tone = "default" }) {
  return (
    <Stack
      direction={{ xs: "column", sm: "row" }}
      spacing={{ xs: 0.5, sm: 2 }}
      sx={{
        px: 1.5,
        py: 1,
        borderTop: "1px solid",
        borderColor: "divider",
      }}
    >
      <Typography
        sx={{
          typography: "s2",
          color: "text.tertiary",
          width: { sm: 140 },
          flexShrink: 0,
        }}
      >
        {label}
      </Typography>
      <Stack component="ul" spacing={0.5} sx={{ m: 0, p: 0, minWidth: 0 }}>
        {items.map((item) => (
          <Stack
            key={item.key}
            component="li"
            direction="row"
            spacing={0.75}
            alignItems="flex-start"
            sx={{ listStyle: "none" }}
          >
            {tone === "warning" && (
              <Iconify
                icon="solar:danger-triangle-linear"
                width={14}
                sx={{ color: "status.warning.fg", mt: "3px", flexShrink: 0 }}
              />
            )}
            <Typography sx={{ typography: "s2", color: "text.primary" }}>
              {item.text}
            </Typography>
          </Stack>
        ))}
      </Stack>
    </Stack>
  );
}
AboutRow.propTypes = {
  label: PropTypes.node.isRequired,
  items: PropTypes.arrayOf(
    PropTypes.shape({ key: PropTypes.string, text: PropTypes.node }),
  ).isRequired,
  tone: PropTypes.oneOf(["default", "warning"]),
};

/** Before locking: graders, adaptations and every score-changing difference. */
export function AboutThisImport({ importDetail, benchmark }) {
  const about = aboutImportOf(importDetail, benchmark);
  if (!about) return null;
  const hasDifferences = about.differences.length > 0;
  return (
    <Box
      component="section"
      aria-label={IMPORT_EXPLAINER_COPY.aboutTitle}
      sx={{ border: "1px solid", borderColor: "divider", borderRadius: "8px" }}
    >
      <Box sx={{ px: 1.5, py: 1 }}>
        <Typography sx={{ typography: "s1", fontWeight: 600 }}>
          {IMPORT_EXPLAINER_COPY.aboutTitle}
        </Typography>
        {hasDifferences && (
          <Typography sx={{ typography: "s3", color: "status.warning.fg" }}>
            {IMPORT_EXPLAINER_COPY.differencesWarning}
          </Typography>
        )}
      </Box>
      {about.graders.length > 0 && (
        <AboutRow
          label={IMPORT_EXPLAINER_COPY.gradersLabel}
          items={about.graders}
        />
      )}
      <AboutRow
        label={IMPORT_EXPLAINER_COPY.adaptedLabel}
        items={about.adapted}
      />
      <AboutRow
        label={IMPORT_EXPLAINER_COPY.differencesLabel}
        items={
          hasDifferences
            ? about.differences
            : [{ key: "none", text: IMPORT_EXPLAINER_COPY.noDifferences }]
        }
        tone={hasDifferences ? "warning" : "default"}
      />
      <Stack
        direction="row"
        spacing={0.75}
        alignItems="center"
        sx={{
          px: 1.5,
          py: 1,
          borderTop: "1px solid",
          borderColor: "divider",
          bgcolor: "background.neutral",
          borderBottomLeftRadius: "8px",
          borderBottomRightRadius: "8px",
        }}
      >
        <Iconify
          icon="solar:arrow-right-linear"
          width={14}
          sx={{ color: "text.tertiary" }}
        />
        <Typography sx={{ typography: "s3", color: "text.secondary" }}>
          {IMPORT_EXPLAINER_COPY.nextStep}
        </Typography>
      </Stack>
    </Box>
  );
}
AboutThisImport.propTypes = {
  importDetail: PropTypes.object,
  benchmark: PropTypes.object,
};
