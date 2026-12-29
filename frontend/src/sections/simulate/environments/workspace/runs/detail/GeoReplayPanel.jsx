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

function isPlainRecord(value) {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isSafeImageSrc(url) {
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

function resolveMinimapSrc(minimap) {
  if (!isPlainRecord(minimap)) return null;
  if (isSafeImageSrc(minimap.url)) return minimap.url.trim();
  if (
    typeof minimap.png_base64 === "string" &&
    minimap.png_base64.trim() &&
    /^[A-Za-z0-9+/=]+$/.test(minimap.png_base64.trim())
  ) {
    return `data:image/png;base64,${minimap.png_base64.trim()}`;
  }
  return null;
}

function formatCoord(lat, lon) {
  if (
    typeof lat !== "number" ||
    !Number.isFinite(lat) ||
    typeof lon !== "number" ||
    !Number.isFinite(lon)
  ) {
    return "-";
  }
  return `${lat.toFixed(4)}, ${lon.toFixed(4)}`;
}

/**
 * Street Geolocation (GeoGuesser) replay panel.
 * Renders the minimap, placed pins, terminal-only truth marker, distance/country/region
 * credit, applied action cost ledger, and mandatory Mapillary CC-BY-SA-4.0 attribution.
 */
export default function GeoReplayPanel({ geoReplay }) {
  if (!isPlainRecord(geoReplay)) {
    return null;
  }

  const minimapSrc = resolveMinimapSrc(geoReplay.minimap);
  const pins = Array.isArray(geoReplay.pins)
    ? geoReplay.pins.filter(isPlainRecord)
    : [];
  const guess = isPlainRecord(geoReplay.guess) ? geoReplay.guess : null;
  const truth = isPlainRecord(geoReplay.truth) ? geoReplay.truth : null;
  const costLedger = isPlainRecord(geoReplay.cost_ledger)
    ? geoReplay.cost_ledger
    : null;
  const attribution = isPlainRecord(geoReplay.attribution)
    ? geoReplay.attribution
    : null;
  const creditLine =
    (typeof attribution?.credit_line === "string" &&
      attribution.credit_line.trim()) ||
    "Imagery © Mapillary contributors (CC BY-SA 4.0)";

  const hasContent =
    Boolean(minimapSrc) ||
    pins.length > 0 ||
    Boolean(guess) ||
    Boolean(truth) ||
    typeof geoReplay.distance_km === "number";

  if (!hasContent) {
    return null;
  }

  return (
    <Box data-testid="geo-replay-panel">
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
          Geo replay
        </Typography>
        <Stack direction="row" spacing={0.75} alignItems="center" flexWrap="wrap" useFlexGap>
          {typeof geoReplay.distance_km === "number" &&
            Number.isFinite(geoReplay.distance_km) && (
              <Chip
                size="small"
                variant="outlined"
                data-testid="geo-distance-chip"
                label={`Distance: ${geoReplay.distance_km.toFixed(2)} km`}
                sx={{ fontFamily: "monospace" }}
              />
            )}
          {typeof geoReplay.country_hit === "boolean" && (
            <Chip
              size="small"
              color={geoReplay.country_hit ? "success" : "default"}
              variant="outlined"
              data-testid="geo-country-chip"
              label={geoReplay.country_hit ? "Country hit" : "Country miss"}
            />
          )}
          {typeof geoReplay.region_hit === "boolean" && (
            <Chip
              size="small"
              color={geoReplay.region_hit ? "success" : "default"}
              variant="outlined"
              data-testid="geo-region-chip"
              label={geoReplay.region_hit ? "Region hit" : "Region miss"}
            />
          )}
        </Stack>
      </Stack>

      {minimapSrc && (
        <Box
          data-testid="geo-minimap"
          sx={{
            mb: 1.25,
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
            src={minimapSrc}
            alt="Street geolocation replay minimap"
            sx={{
              display: "block",
              width: "100%",
              maxWidth: 680,
              height: "auto",
              borderRadius: 0.5,
            }}
          />
        </Box>
      )}

      <Stack
        direction={{ xs: "column", sm: "row" }}
        spacing={1.5}
        sx={{ mb: 1.25 }}
      >
        {guess && (
          <Box
            data-testid="geo-guess-marker"
            sx={{
              flex: 1,
              p: 1,
              border: "1px solid",
              borderColor: "divider",
              borderRadius: 1,
            }}
          >
            <Typography variant="caption" color="text.secondary" fontWeight={600}>
              Submitted guess
            </Typography>
            <Typography variant="body2" sx={{ fontFamily: "monospace" }}>
              {formatCoord(guess.lat, guess.lon)}
            </Typography>
            {guess.country && (
              <Typography variant="caption" color="text.secondary">
                {guess.country}
              </Typography>
            )}
          </Box>
        )}

        {truth && (
          <Box
            data-testid="geo-truth-marker"
            sx={{
              flex: 1,
              p: 1,
              border: "1px solid",
              borderColor: "success.light",
              borderRadius: 1,
            }}
          >
            <Typography variant="caption" color="text.secondary" fontWeight={600}>
              Truth marker (terminal)
            </Typography>
            <Typography variant="body2" sx={{ fontFamily: "monospace" }}>
              {formatCoord(truth.lat, truth.lon)}
            </Typography>
            {(truth.country || truth.subregion) && (
              <Typography variant="caption" color="text.secondary">
                {[truth.country, truth.subregion].filter(Boolean).join(" · ")}
              </Typography>
            )}
          </Box>
        )}
      </Stack>

      {costLedger && Object.keys(costLedger).length > 0 && (
        <Stack
          direction="row"
          spacing={0.75}
          flexWrap="wrap"
          useFlexGap
          data-testid="geo-cost-ledger"
          sx={{ mb: 1.25 }}
        >
          {Object.entries(costLedger).map(([key, val]) => (
            <Chip
              key={key}
              size="small"
              variant="outlined"
              label={`${key}: ${String(val)}`}
              sx={{ fontFamily: "monospace" }}
            />
          ))}
        </Stack>
      )}

      {pins.length > 0 && (
        <Box sx={{ width: "100%", overflowX: "auto", mb: 1 }}>
          <Table size="small" data-testid="geo-pins-table">
            <TableHead>
              <TableRow>
                <TableCell>#</TableCell>
                <TableCell>Label</TableCell>
                <TableCell>Coordinates</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {pins.map((pin, idx) => (
                <TableRow key={`pin-${idx}`}>
                  <TableCell sx={{ fontFamily: "monospace" }}>{idx + 1}</TableCell>
                  <TableCell>{pin.label || "-"}</TableCell>
                  <TableCell sx={{ fontFamily: "monospace" }}>
                    {formatCoord(pin.lat, pin.lon)}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </Box>
      )}

      <Typography
        variant="caption"
        color="text.secondary"
        data-testid="geo-attribution"
        sx={{ display: "block", mt: 0.5 }}
      >
        {creditLine}
      </Typography>
    </Box>
  );
}

GeoReplayPanel.propTypes = {
  geoReplay: PropTypes.shape({
    minimap: PropTypes.shape({
      url: PropTypes.string,
      png_base64: PropTypes.string,
      width: PropTypes.number,
      height: PropTypes.number,
      reveal_truth: PropTypes.bool,
    }),
    pins: PropTypes.arrayOf(
      PropTypes.shape({
        lat: PropTypes.number,
        lon: PropTypes.number,
        label: PropTypes.string,
      }),
    ),
    guess: PropTypes.shape({
      lat: PropTypes.number,
      lon: PropTypes.number,
      country: PropTypes.string,
    }),
    truth: PropTypes.shape({
      lat: PropTypes.number,
      lon: PropTypes.number,
      country: PropTypes.string,
      subregion: PropTypes.string,
    }),
    distance_km: PropTypes.number,
    country_hit: PropTypes.bool,
    region_hit: PropTypes.bool,
    cost_ledger: PropTypes.object,
    attribution: PropTypes.shape({
      credit_line: PropTypes.string,
      licence: PropTypes.string,
      source: PropTypes.string,
    }),
  }),
};
