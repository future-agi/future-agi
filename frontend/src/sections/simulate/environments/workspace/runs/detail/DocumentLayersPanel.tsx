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

function formatCoord(value: number | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value)) return "-";
  return Number.isInteger(value) ? String(value) : value.toFixed(1);
}

function layerSummary(el: DocumentLayerElement): string {
  if (typeof el.text === "string" && el.text.trim()) {
    return el.text;
  }
  if (typeof el.asset_id === "string" && el.asset_id.trim()) {
    return el.asset_id;
  }
  if (typeof el.id === "string" && el.id.trim()) {
    return el.id;
  }
  return "-";
}

export default function DocumentLayersPanel({
  documentLayers,
  finalRenderUrl,
}: DocumentLayersPanelProps) {
  const isArray = Array.isArray(documentLayers);
  const doc = !isArray && documentLayers && typeof documentLayers === "object"
    ? documentLayers
    : null;
  const elements: DocumentLayerElement[] = isArray
    ? documentLayers
    : Array.isArray(doc?.elements)
      ? doc.elements
      : [];
  const hasSafeRender = isSafeImageUrl(finalRenderUrl);

  if (!hasSafeRender && elements.length === 0 && !doc) {
    return null;
  }

  const canvasMeta =
    doc && typeof doc.width === "number" && typeof doc.height === "number"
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
          {doc?.source?.app && (
            <Chip size="small" variant="outlined" label={doc.source.app} />
          )}
          {canvasMeta && (
            <Chip
              size="small"
              variant="outlined"
              label={canvasMeta}
              sx={{ fontFamily: "monospace" }}
            />
          )}
          {doc?.truncated && (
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
                {elements.map((el, idx) => (
                  <TableRow key={`${el.id || "layer"}-${idx}`}>
                    <TableCell sx={{ fontFamily: "monospace" }}>
                      {idx + 1}
                    </TableCell>
                    <TableCell>
                      <Chip
                        size="small"
                        variant="outlined"
                        label={el.kind || "unknown"}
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
                ))}
              </TableBody>
            </Table>
          )}
        </Box>
      </Stack>
    </Box>
  );
}
