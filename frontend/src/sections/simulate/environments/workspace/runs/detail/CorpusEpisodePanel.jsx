import PropTypes from "prop-types";
import { useMemo, useState } from "react";
import { diffChars, diffWords } from "diff";
import {
  Alert,
  Box,
  Button,
  Chip,
  Divider,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  Typography,
} from "@mui/material";
import { alpha } from "@mui/material/styles";
import Iconify from "src/components/iconify";

const REVEAL_SPLITS = new Set(["train", "validation"]);

function isPlainRecord(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isSafeMediaUrl(url, mediaKind) {
  if (typeof url !== "string") return false;
  const trimmed = url.trim();
  if (!trimmed) return false;
  if (trimmed.startsWith("/") && !trimmed.startsWith("//")) return true;
  if (trimmed.startsWith("https://") || trimmed.startsWith("http://")) {
    return true;
  }
  if (mediaKind === "audio") {
    return (
      trimmed.startsWith("data:audio/wav;base64,") ||
      trimmed.startsWith("data:audio/mpeg;base64,")
    );
  }
  return (
    trimmed.startsWith("data:image/png;base64,") ||
    trimmed.startsWith("data:image/jpeg;base64,") ||
    trimmed.startsWith("data:image/webp;base64,")
  );
}

function stringifyValue(value) {
  if (value === null || value === undefined) return "";
  if (typeof value === "string") return value;
  if (typeof value === "number" || typeof value === "boolean") {
    return String(value);
  }
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}

function formatNumber(value, digits = 3) {
  if (typeof value !== "number" || !Number.isFinite(value)) return null;
  return value.toFixed(digits);
}

function formatErrorRate(rate, unit) {
  if (typeof rate !== "number" || !Number.isFinite(rate)) return null;
  const label =
    typeof unit === "string" && unit.trim() ? unit.trim().toUpperCase() : "CER";
  return `${label}: ${(rate * 100).toFixed(2)}%`;
}

/**
 * Synthetic corpus episode replay panel (OCR, ASR, Multimodal VQA).
 *
 * Security invariant (defense-in-depth with server-side sanitizer):
 * - On train/validation splits (when not redacted), displays prediction vs reference
 *   with an inline char/word diff and per-field match table.
 * - On test, blind, unknown, or missing splits (or whenever reference_redacted is true),
 *   renders score-only with an explicit held-out notice and NEVER renders reference data.
 */
export default function CorpusEpisodePanel({ corpusEpisode }) {
  const [zoomed, setZoomed] = useState(false);

  const isRecord = isPlainRecord(corpusEpisode);
  const mediaKind =
    isRecord && typeof corpusEpisode.media_kind === "string"
      ? corpusEpisode.media_kind.trim().toLowerCase()
      : null;
  const normalizedSplit =
    isRecord && typeof corpusEpisode.split === "string"
      ? corpusEpisode.split.trim().toLowerCase()
      : "";
  const allowReference =
    isRecord &&
    corpusEpisode.reference_redacted !== true &&
    REVEAL_SPLITS.has(normalizedSplit);

  const predictionText =
    isRecord && corpusEpisode.prediction !== undefined && corpusEpisode.prediction !== null
      ? stringifyValue(corpusEpisode.prediction)
      : "";
  const referenceText =
    allowReference &&
    corpusEpisode.reference !== undefined &&
    corpusEpisode.reference !== null
      ? stringifyValue(corpusEpisode.reference)
      : "";

  const errorUnitLower =
    isRecord && typeof corpusEpisode.error_unit === "string"
      ? corpusEpisode.error_unit.trim().toLowerCase()
      : "";
  const useWordDiff = mediaKind === "audio" || errorUnitLower === "wer";

  const diffSegments = useMemo(() => {
    if (!allowReference || !referenceText) return [];
    return useWordDiff
      ? diffWords(referenceText, predictionText)
      : diffChars(referenceText, predictionText);
  }, [allowReference, predictionText, referenceText, useWordDiff]);

  if (!isRecord) {
    return null;
  }

  const mediaUrl = isSafeMediaUrl(corpusEpisode.media_url, mediaKind)
    ? corpusEpisode.media_url.trim()
    : null;
  const caption =
    typeof corpusEpisode.caption === "string" && corpusEpisode.caption.trim()
      ? corpusEpisode.caption.trim()
      : null;
  const verifierId =
    typeof corpusEpisode.verifier_id === "string" &&
    corpusEpisode.verifier_id.trim()
      ? corpusEpisode.verifier_id.trim()
      : null;
  const scoreLabel = formatNumber(corpusEpisode.score);
  const passed =
    typeof corpusEpisode.passed === "boolean" ? corpusEpisode.passed : null;
  const errorRateLabel = formatErrorRate(
    corpusEpisode.error_rate,
    corpusEpisode.error_unit,
  );
  const ttsBackend =
    typeof corpusEpisode.tts_backend === "string" &&
    corpusEpisode.tts_backend.trim()
      ? corpusEpisode.tts_backend.trim()
      : null;
  const licenseSpdx =
    typeof corpusEpisode.license_spdx === "string" &&
    corpusEpisode.license_spdx.trim()
      ? corpusEpisode.license_spdx.trim()
      : null;
  const evaluationOnly = corpusEpisode.evaluation_only === true;
  const fieldMatches = Array.isArray(corpusEpisode.field_matches)
    ? corpusEpisode.field_matches.filter(isPlainRecord)
    : [];

  const hasContent =
    Boolean(mediaUrl) ||
    Boolean(predictionText) ||
    Boolean(referenceText) ||
    Boolean(verifierId) ||
    scoreLabel !== null ||
    passed !== null ||
    Boolean(errorRateLabel) ||
    fieldMatches.length > 0;

  if (!hasContent) {
    return null;
  }

  return (
    <Box data-testid="corpus-episode-panel">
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
          Corpus episode
        </Typography>
        <Stack
          direction="row"
          spacing={0.75}
          alignItems="center"
          flexWrap="wrap"
          useFlexGap
        >
          {passed !== null && (
            <Chip
              size="small"
              color={passed ? "success" : "error"}
              variant="outlined"
              data-testid="corpus-pass-chip"
              label={passed ? "Passed" : "Failed"}
            />
          )}
          {scoreLabel !== null && (
            <Chip
              size="small"
              variant="outlined"
              data-testid="corpus-score-chip"
              label={`Score: ${scoreLabel}`}
              sx={{ fontFamily: "monospace" }}
            />
          )}
          {errorRateLabel && (
            <Chip
              size="small"
              variant="outlined"
              color={corpusEpisode.error_rate <= 0.1 ? "success" : "warning"}
              data-testid="corpus-error-rate-chip"
              label={errorRateLabel}
              sx={{ fontFamily: "monospace" }}
            />
          )}
          {verifierId && (
            <Chip
              size="small"
              variant="outlined"
              data-testid="corpus-verifier-chip"
              label={verifierId}
              sx={{ fontFamily: "monospace" }}
            />
          )}
          {normalizedSplit && (
            <Chip
              size="small"
              variant="outlined"
              data-testid="corpus-split-chip"
              label={`Split: ${normalizedSplit}`}
            />
          )}
        </Stack>
      </Stack>

      {(ttsBackend || licenseSpdx || evaluationOnly) && (
        <Stack
          direction="row"
          spacing={0.75}
          flexWrap="wrap"
          useFlexGap
          data-testid="corpus-provenance-row"
          sx={{ mb: 1.5 }}
        >
          {ttsBackend && (
            <Chip
              size="small"
              variant="outlined"
              data-testid="corpus-tts-chip"
              label={`TTS: ${ttsBackend}`}
            />
          )}
          {licenseSpdx && (
            <Chip
              size="small"
              variant="outlined"
              data-testid="corpus-license-chip"
              label={`License: ${licenseSpdx}`}
              sx={{ fontFamily: "monospace" }}
            />
          )}
          {evaluationOnly && (
            <Chip
              size="small"
              color="warning"
              variant="outlined"
              data-testid="corpus-eval-only-chip"
              label="Evaluation only"
            />
          )}
        </Stack>
      )}

      <Stack spacing={1.5}>
        {mediaUrl && mediaKind === "audio" && (
          <Box
            data-testid="corpus-audio-container"
            sx={{
              p: 1.25,
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              bgcolor: "background.neutral",
            }}
          >
            <Stack spacing={0.75}>
              <Stack direction="row" spacing={0.75} alignItems="center">
                <Iconify icon="solar:volume-loud-linear" width={16} />
                <Typography variant="caption" color="text.secondary" fontWeight={600}>
                  Audio input
                </Typography>
              </Stack>
              <Box
                component="audio"
                controls
                src={mediaUrl}
                data-testid="corpus-episode-audio"
                sx={{ width: "100%" }}
              />
              {caption && (
                <Typography variant="caption" color="text.secondary">
                  {caption}
                </Typography>
              )}
            </Stack>
          </Box>
        )}

        {mediaUrl && mediaKind !== "audio" && (
          <Box
            data-testid="corpus-image-container"
            sx={{
              p: 1,
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
              bgcolor: "background.paper",
            }}
          >
            <Stack
              direction="row"
              alignItems="center"
              justifyContent="space-between"
              sx={{ mb: 0.75 }}
            >
              <Typography variant="caption" color="text.secondary" fontWeight={600}>
                {caption || "Document input"}
              </Typography>
              <Button
                size="small"
                variant="outlined"
                onClick={() => setZoomed((prev) => !prev)}
                startIcon={
                  <Iconify
                    icon={
                      zoomed
                        ? "solar:magnifier-zoom-out-linear"
                        : "solar:magnifier-zoom-in-linear"
                    }
                    width={14}
                  />
                }
              >
                {zoomed ? "Reset zoom" : "Zoom in"}
              </Button>
            </Stack>
            <Box
              sx={{
                maxHeight: zoomed ? 720 : 320,
                overflow: "auto",
                borderRadius: 0.5,
                bgcolor: "background.neutral",
              }}
            >
              <Box
                component="img"
                src={mediaUrl}
                alt={caption || "Corpus episode document"}
                data-testid="corpus-episode-image"
                sx={{
                  display: "block",
                  width: zoomed ? "160%" : "100%",
                  maxWidth: zoomed ? "none" : "100%",
                  height: "auto",
                  objectFit: "contain",
                }}
              />
            </Box>
          </Box>
        )}

        {!allowReference ? (
          <Alert
            severity="info"
            variant="outlined"
            icon={<Iconify icon="solar:lock-keyhole-linear" width={18} />}
            data-testid="corpus-heldout-notice"
          >
            Held-out split — reference hidden. Score-only metrics are shown for
            this episode.
          </Alert>
        ) : (
          <>
            {(predictionText || referenceText) && (
              <Stack spacing={1} data-testid="corpus-comparison">
                <Stack direction={{ xs: "column", md: "row" }} spacing={1.5}>
                  <Box
                    sx={{
                      flex: 1,
                      minWidth: 0,
                      p: 1.25,
                      border: "1px solid",
                      borderColor: "divider",
                      borderRadius: 1,
                      bgcolor: "background.neutral",
                    }}
                  >
                    <Typography
                      variant="caption"
                      color="text.secondary"
                      fontWeight={600}
                      sx={{ display: "block", mb: 0.5 }}
                    >
                      Prediction
                    </Typography>
                    <Typography
                      variant="body2"
                      data-testid="corpus-prediction-text"
                      sx={{
                        fontFamily: "monospace",
                        whiteSpace: "pre-wrap",
                        wordBreak: "break-word",
                      }}
                    >
                      {predictionText || "-"}
                    </Typography>
                  </Box>

                  {referenceText && (
                    <Box
                      sx={{
                        flex: 1,
                        minWidth: 0,
                        p: 1.25,
                        border: "1px solid",
                        borderColor: "divider",
                        borderRadius: 1,
                        bgcolor: "background.neutral",
                      }}
                    >
                      <Typography
                        variant="caption"
                        color="text.secondary"
                        fontWeight={600}
                        sx={{ display: "block", mb: 0.5 }}
                      >
                        Reference
                      </Typography>
                      <Typography
                        variant="body2"
                        data-testid="corpus-reference-text"
                        sx={{
                          fontFamily: "monospace",
                          whiteSpace: "pre-wrap",
                          wordBreak: "break-word",
                        }}
                      >
                        {referenceText}
                      </Typography>
                    </Box>
                  )}
                </Stack>

                {diffSegments.length > 0 && (
                  <Box
                    data-testid="corpus-inline-diff"
                    sx={{
                      p: 1.25,
                      border: "1px solid",
                      borderColor: "divider",
                      borderRadius: 1,
                      bgcolor: "background.paper",
                    }}
                  >
                    <Typography
                      variant="caption"
                      color="text.secondary"
                      fontWeight={600}
                      sx={{ display: "block", mb: 0.5 }}
                    >
                      Inline diff ({useWordDiff ? "word" : "character"})
                    </Typography>
                    <Box
                      sx={{
                        fontFamily: "monospace",
                        fontSize: 12,
                        whiteSpace: "pre-wrap",
                        wordBreak: "break-word",
                        lineHeight: 1.6,
                      }}
                    >
                      {diffSegments.map((part, idx) => {
                        if (part.added) {
                          return (
                            <Box
                              key={idx}
                              component="span"
                              data-diff="added"
                              sx={{
                                bgcolor: (theme) =>
                                  alpha(theme.palette.error.main, 0.14),
                                color: "error.main",
                                borderRadius: 0.5,
                                px: 0.25,
                              }}
                            >
                              {part.value}
                            </Box>
                          );
                        }
                        if (part.removed) {
                          return (
                            <Box
                              key={idx}
                              component="span"
                              data-diff="removed"
                              sx={{
                                bgcolor: (theme) =>
                                  alpha(theme.palette.success.main, 0.14),
                                color: "success.main",
                                textDecoration: "line-through",
                                borderRadius: 0.5,
                                px: 0.25,
                              }}
                            >
                              {part.value}
                            </Box>
                          );
                        }
                        return <span key={idx}>{part.value}</span>;
                      })}
                    </Box>
                  </Box>
                )}
              </Stack>
            )}

            {fieldMatches.length > 0 && (
              <Box sx={{ width: "100%", overflowX: "auto" }}>
                <Typography
                  variant="caption"
                  color="text.secondary"
                  fontWeight={600}
                  sx={{ display: "block", mb: 0.75 }}
                >
                  Field matches ({fieldMatches.length})
                </Typography>
                <Table size="small" data-testid="corpus-field-matches-table">
                  <TableHead>
                    <TableRow>
                      <TableCell>Field</TableCell>
                      <TableCell>Predicted</TableCell>
                      <TableCell>Expected</TableCell>
                      <TableCell>Status</TableCell>
                    </TableRow>
                  </TableHead>
                  <TableBody>
                    {fieldMatches.map((row, idx) => {
                      const fieldLabel =
                        stringifyValue(row.field ?? row.key ?? row.name) || "-";
                      const predictedVal =
                        stringifyValue(row.predicted ?? row.prediction) || "-";
                      const expectedVal =
                        stringifyValue(row.expected ?? row.reference) || "-";
                      const isMatch =
                        typeof row.matched === "boolean"
                          ? row.matched
                          : typeof row.exact === "boolean"
                            ? row.exact
                            : null;
                      return (
                        <TableRow key={`${fieldLabel}-${idx}`}>
                          <TableCell sx={{ fontFamily: "monospace" }}>
                            {fieldLabel}
                          </TableCell>
                          <TableCell sx={{ fontFamily: "monospace" }}>
                            {predictedVal}
                          </TableCell>
                          <TableCell sx={{ fontFamily: "monospace" }}>
                            {expectedVal}
                          </TableCell>
                          <TableCell>
                            {isMatch !== null ? (
                              <Chip
                                size="small"
                                variant="outlined"
                                color={isMatch ? "success" : "error"}
                                label={isMatch ? "Match" : "Mismatch"}
                              />
                            ) : (
                              formatNumber(row.score) || "-"
                            )}
                          </TableCell>
                        </TableRow>
                      );
                    })}
                  </TableBody>
                </Table>
              </Box>
            )}
          </>
        )}
      </Stack>
    </Box>
  );
}

CorpusEpisodePanel.propTypes = {
  corpusEpisode: PropTypes.shape({
    media_kind: PropTypes.string,
    media_url: PropTypes.string,
    caption: PropTypes.string,
    prediction: PropTypes.any,
    reference: PropTypes.any,
    split: PropTypes.string,
    reference_redacted: PropTypes.bool,
    verifier_id: PropTypes.string,
    score: PropTypes.number,
    passed: PropTypes.bool,
    error_rate: PropTypes.number,
    error_unit: PropTypes.string,
    field_matches: PropTypes.arrayOf(
      PropTypes.shape({
        field: PropTypes.string,
        key: PropTypes.string,
        name: PropTypes.string,
        predicted: PropTypes.any,
        prediction: PropTypes.any,
        expected: PropTypes.any,
        reference: PropTypes.any,
        matched: PropTypes.bool,
        exact: PropTypes.bool,
        score: PropTypes.number,
      }),
    ),
    tts_backend: PropTypes.string,
    license_spdx: PropTypes.string,
    evaluation_only: PropTypes.bool,
  }),
};
