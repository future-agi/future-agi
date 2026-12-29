import PropTypes from "prop-types";
import {
  Box,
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

const EDITOR_LABELS = {
  figma: "Studio layout (Figma)",
  canva: "Template layout (Canva)",
  photoshop: "Pixel layout (Photoshop)",
  powerpoint: "Deck layout (PowerPoint)",
  slides: "Slide layout (Slides)",
  inkscape: "Vector layout (Inkscape)",
};

function isPlainRecord(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function formatScore(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "-";
  return value.toFixed(3);
}

function safeText(value) {
  if (typeof value === "string") {
    const trimmed = value.trim();
    return trimmed || "-";
  }
  if (typeof value === "number" && Number.isFinite(value)) {
    return String(value);
  }
  return "-";
}

/**
 * DesignWorld graded document layers breakdown panel.
 * Renders the editor badge, reward term breakdown, and per-element match scores.
 */
export default function DocumentGradePanel({ documentGrade }) {
  if (!isPlainRecord(documentGrade)) {
    return null;
  }

  const rawElements = Array.isArray(documentGrade.elements)
    ? documentGrade.elements.filter(isPlainRecord)
    : [];
  const editorKey =
    typeof documentGrade.editor === "string"
      ? documentGrade.editor.trim().toLowerCase()
      : "";
  const editorLabel = editorKey
    ? EDITOR_LABELS[editorKey] || documentGrade.editor
    : null;
  const terms = isPlainRecord(documentGrade.terms)
    ? documentGrade.terms
    : documentGrade;

  const termEntries = [
    ["Structure", documentGrade.structure ?? terms.structure],
    ["Visual", documentGrade.visual ?? terms.visual],
    ["Order", documentGrade.order ?? terms.order],
    ["Background", documentGrade.background ?? terms.background],
    ["Gate", documentGrade.gate],
  ].filter(([, val]) => typeof val === "number" && Number.isFinite(val));

  if (
    rawElements.length === 0 &&
    termEntries.length === 0 &&
    !editorLabel &&
    typeof documentGrade.total !== "number"
  ) {
    return null;
  }

  return (
    <Box data-testid="document-grade-panel">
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
          DOCUMENT GRADE ({rawElements.length} elements)
        </Typography>
        <Stack direction="row" spacing={0.75} alignItems="center" flexWrap="wrap" useFlexGap>
          {editorLabel && (
            <Chip
              size="small"
              variant="outlined"
              color="primary"
              data-testid="document-grade-editor"
              label={editorLabel}
            />
          )}
          {typeof documentGrade.reward_version === "string" &&
            documentGrade.reward_version.trim() && (
              <Chip
                size="small"
                variant="outlined"
                data-testid="document-grade-version"
                label={`reward ${documentGrade.reward_version.trim()}`}
                sx={{ fontFamily: "monospace" }}
              />
            )}
          {typeof documentGrade.total === "number" &&
            Number.isFinite(documentGrade.total) && (
              <Chip
                size="small"
                color={documentGrade.total >= 0.8 ? "success" : "default"}
                data-testid="document-grade-total"
                label={`Total: ${formatScore(documentGrade.total)}`}
                sx={{ fontFamily: "monospace" }}
              />
            )}
        </Stack>
      </Stack>

      {termEntries.length > 0 && (
        <Stack
          direction="row"
          spacing={0.75}
          flexWrap="wrap"
          useFlexGap
          data-testid="document-grade-terms"
          sx={{ mb: 1.25 }}
        >
          {termEntries.map(([name, val]) => (
            <Chip
              key={name}
              size="small"
              variant="outlined"
              label={`${name}: ${formatScore(val)}`}
              sx={{ fontFamily: "monospace" }}
            />
          ))}
        </Stack>
      )}

      {rawElements.length > 0 && (
        <Box sx={{ width: "100%", overflowX: "auto" }}>
          <Table size="small" data-testid="document-grade-table">
            <TableHead>
              <TableRow>
                <TableCell>GT ID</TableCell>
                <TableCell>Matched ID</TableCell>
                <TableCell>Score</TableCell>
                <TableCell>Content</TableCell>
                <TableCell>Geometry</TableCell>
                <TableCell>Style</TableCell>
                <TableCell>Note</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {rawElements.map((el, idx) => (
                <TableRow key={`${safeText(el.gt_id)}-${idx}`}>
                  <TableCell sx={{ fontFamily: "monospace" }}>
                    {safeText(el.gt_id)}
                  </TableCell>
                  <TableCell sx={{ fontFamily: "monospace" }}>
                    {el.matched_id ? safeText(el.matched_id) : "unmatched"}
                  </TableCell>
                  <TableCell sx={{ fontFamily: "monospace" }}>
                    {formatScore(el.score)}
                  </TableCell>
                  <TableCell sx={{ fontFamily: "monospace" }}>
                    {formatScore(el.content)}
                  </TableCell>
                  <TableCell sx={{ fontFamily: "monospace" }}>
                    {formatScore(el.geometry)}
                  </TableCell>
                  <TableCell sx={{ fontFamily: "monospace" }}>
                    {formatScore(el.style)}
                  </TableCell>
                  <TableCell>{safeText(el.note)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </Box>
      )}
    </Box>
  );
}

DocumentGradePanel.propTypes = {
  documentGrade: PropTypes.shape({
    editor: PropTypes.string,
    total: PropTypes.number,
    structure: PropTypes.number,
    visual: PropTypes.number,
    order: PropTypes.number,
    background: PropTypes.number,
    coverage: PropTypes.number,
    gate: PropTypes.number,
    reward_version: PropTypes.string,
    terms: PropTypes.object,
    elements: PropTypes.arrayOf(
      PropTypes.shape({
        gt_id: PropTypes.string,
        matched_id: PropTypes.string,
        score: PropTypes.number,
        content: PropTypes.number,
        geometry: PropTypes.number,
        style: PropTypes.number,
        note: PropTypes.string,
      }),
    ),
  }),
};
