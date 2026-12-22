import React from "react";
import PropTypes from "prop-types";
import Typography from "@mui/material/Typography";

import StackedRowCards from "../components/StackedRowCards";
import { formatMs } from "../logs/logStatus";
import { perRequest } from "../utils/analyticsHelpers";
import { EMPTY } from "../utils/formatters";

const pct = (v) => (v == null ? EMPTY : `${Number(v).toFixed(1)}%`);

/**
 * Monitoring providers below 640px (shell contract section 5): one stacked
 * card per provider. The provider leads and its error rate is the pill
 * position; format, models, requests and latency follow as meta lines.
 */
export default function ProviderCards({ rows }) {
  return (
    <StackedRowCards
      aria-label="Providers"
      rows={rows || []}
      getId={(p, i) => String(p.id || p.name || i)}
      renderTitle={(p) => p.display_name || p.name}
      renderMeta={(p) => {
        const models = Array.isArray(p.models) ? p.models.length : 0;
        return [
          p.display_name && p.display_name !== p.name ? p.name : null,
          `${p.api_format || EMPTY} · ${models} ${models === 1 ? "model" : "models"}`,
          `${Number(p.request_count ?? 0).toLocaleString()} requests (24 h)`,
          `Avg latency ${formatMs(perRequest(p.request_count, p.avg_latency))}`,
        ];
      }}
      renderStatus={(p) => {
        const rate = perRequest(p.request_count, p.error_rate);
        return (
          <Typography
            component="span"
            typography="s3"
            color="text.primary"
            sx={{ whiteSpace: "nowrap" }}
          >
            {`${pct(rate)} errors`}
          </Typography>
        );
      }}
    />
  );
}

ProviderCards.propTypes = { rows: PropTypes.array };
