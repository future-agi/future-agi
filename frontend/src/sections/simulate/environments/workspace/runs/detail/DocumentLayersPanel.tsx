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

export interface DocumentLayerElement {
  id?: string;
  kind?: string;
  x?: number;
  y?: number;
  width?: number;
  height?: number;
  angle?: number;
  opacity?: number;
  asset_id?: string;
  text?: string;
  font_family?: string;
  font_size?: number;
}

export interface DocumentLayersData {
  schema_version?: string;
  source?: {
    kind?: string;
    app?: string;
    version?: string;
  };
  width?: number;
  height?: number;
  background?: string;
  elements?: DocumentLayerElement[];
  truncated?: boolean;
}

export interface DocumentLayersPanelProps {
  documentLayers?: DocumentLayersData | DocumentLayerElement[] | null;
  finalRenderUrl?: string | null;
}

function isSafeImageUrl(url: string | null | undefined): boolean {
  if (!url || typeof url !== "string") return false;
  const trimmed = url.trim();
  if (!trimmed) return false;
  if (trimmed.startsWith("https://") || trimmed.startsWith("http://")) {
    return true;
  }
  return trimmed.startsWith("data:image/png;base64,") || trimmed.startsWith("data:image/jpeg;base64,");
}

function isPlainRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function safeLabel(value: unknown): string | null {
  if (typeof value === "string") {
    const trimmed = value.trim();
    return trimmed ? trimmed : null;
  }
  if (typeof value === "number" && Number.isFinite(value)) {
    return String(value);
  }
  if (typeof value === "boolean") {
    return String(value);
  }
  return null;
}

function formatCoord(value: unknown): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "-";
  return Number.isInteger(value) ? String(value) : value.toFixed(1);
}

function layerSummary(el: DocumentLayerElement): string {
  return safeLabel(el.text) ?? safeLabel(el.asset_id) ?? safeLabel(el.id) ?? "-";
}

export default function DocumentLayersPanel({
  documentLayers,
  finalRenderUrl,
}: DocumentLayersPanelProps) {
  const isArray = Array.isArray(documentLayers);
  const doc = !isArray && isPlainRecord(documentLayers)
    ? (documentLayers as DocumentLayersData)
    : null;
  const rawElements: unknown[] = isArray
    ? documentLayers
    : doc && Array.isArray(doc.elements)
      ? doc.elements
      : [];
  const elements: DocumentLayerElement[] = rawElements.filter(isPlainRecord) as DocumentLayerElement[];
  const hasSafeRender = isSafeImageUrl(finalRenderUrl);

  if (!hasSafeRender && elements.length === 0 && !doc) {
    return null;
  }

  const sourceApp =
    doc && isPlainRecord(doc.source) ? safeLabel(doc.source.app) : null;
  const canvasMeta =
    doc &&
    typeof doc.width === "number" &&
    Number.isFinite(doc.width) &&
    typeof doc.height === "number" &&
    Number.isFinite(doc.height)
      ? `${doc.width} × ${doc.height}`
      : null;

  return (
    <Box data-testid="document-layers-panel">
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
          DOCUMENT LAYERS ({elements.length})
        </Typography>
        <Stack direction="row" spacing={0.75} alignItems="center">
          {sourceApp && (
            <Chip size="small" variant="outlined" label={sourceApp} />
          )}
          {canvasMeta && (
            <Chip
              size="small"
              variant="outlined"
              label={canvasMeta}
              sx={{ fontFamily: "monospace" }}
            />
          )}
          {doc?.truncated === true && (
            <Chip size="small" color="warning" variant="outlined" label="Truncated" />
          )}
        </Stack>
      </Stack>

      <Stack direction={{ xs: "column", md: "row" }} spacing={2} alignItems="flex-start">
        {hasSafeRender && (
          <Box
            data-testid="document-final-render"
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
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ display: "block", mb: 0.5 }}
            >
              Final render
            </Typography>
            <Box
              component="img"
              src={finalRenderUrl || ""}
              alt="Final rendered design document"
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

        <Box sx={{ flex: 1, minWidth: 0, width: "100%", overflowX: "auto" }}>
          {elements.length === 0 ? (
            <Typography
              variant="body2"
              color="text.secondary"
              data-testid="document-layers-empty"
              sx={{ py: 1 }}
            >
              No document layers recorded.
            </Typography>
          ) : (
            <Table size="small" data-testid="document-layers-table">
              <TableHead>
                <TableRow>
                  <TableCell>Order</TableCell>
                  <TableCell>Kind</TableCell>
                  <TableCell>Text / Asset</TableCell>
                  <TableCell>Position</TableCell>
                  <TableCell>Size</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {elements.map((el, idx) => {
                  const rowKey = `${safeLabel(el.id) ?? "layer"}-${idx}`;
                  const kindLabel = safeLabel(el.kind) ?? "unknown";
                  return (
                    <TableRow key={rowKey}>
                      <TableCell sx={{ fontFamily: "monospace" }}>
                        {idx + 1}
                      </TableCell>
                      <TableCell>
                        <Chip
                          size="small"
                          variant="outlined"
                          label={kindLabel}
                        />
                      </TableCell>
                      <TableCell
                        sx={{
                          maxWidth: 260,
                          overflow: "hidden",
                          textOverflow: "ellipsis",
                          whiteSpace: "nowrap",
                        }}
                      >
                        {layerSummary(el)}
                      </TableCell>
                      <TableCell sx={{ fontFamily: "monospace", whiteSpace: "nowrap" }}>
                        {formatCoord(el.x)}, {formatCoord(el.y)}
                      </TableCell>
                      <TableCell sx={{ fontFamily: "monospace", whiteSpace: "nowrap" }}>
                        {formatCoord(el.width)} × {formatCoord(el.height)}
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          )}
        </Box>
      </Stack>
    </Box>
  );
}
