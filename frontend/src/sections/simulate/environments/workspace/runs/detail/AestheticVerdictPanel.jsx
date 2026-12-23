import PropTypes from "prop-types";
import { Alert, Box, Chip, Divider, Stack, Typography } from "@mui/material";

function isPlainRecord(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isSafeImageUrl(url) {
  if (typeof url !== "string") return false;
  const trimmed = url.trim();
  if (!trimmed) return false;
  if (trimmed.startsWith("https://") || trimmed.startsWith("http://")) {
    return true;
  }
  return (
    trimmed.startsWith("data:image/png;base64,") ||
    trimmed.startsWith("data:image/jpeg;base64,")
  );
}

/**
 * Watercolour aesthetic verdict & anti-cheat admission gate panel.
 * Renders the generated artwork, SHA-256 hash, admission verdict + violations,
 * paint coverage fraction, and judge provenance (judge_id / judged / quality_scored).
 */
export default function AestheticVerdictPanel({ aestheticVerdict }) {
  if (!isPlainRecord(aestheticVerdict)) {
    return null;
  }

  const hasSafeRender = isSafeImageUrl(aestheticVerdict.render_url);
  const violations = Array.isArray(aestheticVerdict.violations)
    ? aestheticVerdict.violations.filter((v) => typeof v === "string" && v.trim())
    : [];
  const admissible = Boolean(aestheticVerdict.admissible);
  const paintFraction =
    typeof aestheticVerdict.paint_fraction === "number" &&
    Number.isFinite(aestheticVerdict.paint_fraction)
      ? aestheticVerdict.paint_fraction
      : null;
  const judgeId =
    typeof aestheticVerdict.judge_id === "string" && aestheticVerdict.judge_id.trim()
      ? aestheticVerdict.judge_id.trim()
      : null;
  const judged = Boolean(aestheticVerdict.judged);
  const qualityScored = Boolean(aestheticVerdict.quality_scored);
  const renderSha =
    typeof aestheticVerdict.render_sha256 === "string" &&
    aestheticVerdict.render_sha256.trim()
      ? aestheticVerdict.render_sha256.trim()
      : null;

  return (
    <Box data-testid="aesthetic-verdict-panel">
      <Divider sx={{ mb: 1.5 }} />
      <Stack
        direction="row"
        alignItems="center"
        justifyContent="space-between"
        flexWrap="wrap"
        gap={1}
        sx={{ mb: 1 }}
      >
        <Typography variant="caption" color="text.secondary" fontWeight={600}>
          Aesthetic verdict
        </Typography>
        <Stack direction="row" spacing={0.75} alignItems="center" flexWrap="wrap" useFlexGap>
          <Chip
            size="small"
            color={admissible ? "success" : "error"}
            variant="outlined"
            data-testid="aesthetic-admissible-chip"
            label={admissible ? "Admissible" : "Rejected by gate"}
          />
          {paintFraction !== null && (
            <Chip
              size="small"
              variant="outlined"
              data-testid="aesthetic-paint-chip"
              label={`Paint: ${(paintFraction * 100).toFixed(2)}%`}
              sx={{ fontFamily: "monospace" }}
            />
          )}
          <Chip
            size="small"
            color={judged ? "info" : "default"}
            variant="outlined"
            data-testid="aesthetic-judge-chip"
            label={
              judged
                ? `Judge: ${judgeId || "active"}`
                : judgeId
                  ? `${judgeId} (unjudged)`
                  : "Unjudged"
            }
          />
          <Chip
            size="small"
            variant="outlined"
            data-testid="aesthetic-quality-chip"
            label={qualityScored ? "Quality scored" : "Quality unmeasured"}
          />
        </Stack>
      </Stack>

      <Stack
        direction={{ xs: "column", md: "row" }}
        spacing={2}
        alignItems="flex-start"
      >
        {hasSafeRender && (
          <Box
            data-testid="aesthetic-render"
            sx={{
              flexShrink: 0,
              width: { xs: "100%", md: 240 },
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              overflow: "hidden",
              bgcolor: "background.paper",
              p: 0.75,
            }}
          >
            <Box
              component="img"
              src={aestheticVerdict.render_url}
              alt="Watercolour submission render"
              sx={{
                display: "block",
                width: "100%",
                height: "auto",
                borderRadius: 0.5,
                objectFit: "contain",
              }}
            />
          </Box>
        )}

        <Stack spacing={1} sx={{ flex: 1, minWidth: 0 }}>
          {violations.length > 0 && (
            <Alert
              severity="error"
              variant="outlined"
              data-testid="aesthetic-violations"
              sx={{ py: 0.5 }}
            >
              Gate violations: {violations.join(", ")}
            </Alert>
          )}
          {renderSha && (
            <Typography
              variant="caption"
              color="text.secondary"
              data-testid="aesthetic-render-sha"
              sx={{ fontFamily: "monospace", wordBreak: "break-all" }}
            >
              render_sha256: {renderSha}
            </Typography>
          )}
        </Stack>
      </Stack>
    </Box>
  );
}

AestheticVerdictPanel.propTypes = {
  aestheticVerdict: PropTypes.shape({
    render_url: PropTypes.string,
    render_sha256: PropTypes.string,
    admissible: PropTypes.bool,
    violations: PropTypes.arrayOf(PropTypes.string),
    paint_fraction: PropTypes.number,
    judge_id: PropTypes.string,
    judged: PropTypes.bool,
    quality_scored: PropTypes.bool,
  }),
};
