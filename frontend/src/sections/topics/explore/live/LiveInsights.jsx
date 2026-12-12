import React, { useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  ButtonBase,
  Skeleton,
  Stack,
  Typography,
  useTheme,
} from "@mui/material";
import { seriesColor } from "src/theme/data-colors";
import {
  formatCount,
  formatCost,
  formatPercent,
} from "src/sections/projects/Insights/insightsFormat";
import { panel, titleStyle } from "../TopicAttention";
import { Choice } from "../TopicsScope";
import { metric } from "../exploreModel";
import { useLiveRead } from "./liveApi";
import { DIAGNOSTICS } from "./liveModel";

const row = {
  direction: "row",
  alignItems: "center",
  flexWrap: "wrap",
  gap: 1,
};
const signals = [
  { id: "reasked", label: "Asked again" },
  { id: "corrected", label: "Corrected the agent" },
  { id: "left_mid", label: "Left early" },
  { id: "asked_human", label: "Asked for a human" },
];
const signs = (v) => (v > 0 ? "+" : "");
function rowValue(view, item, measure) {
  switch (view) {
    case "fixfirst":
      return [
        item.lost,
        `${formatCount(item.lost)} lost`,
        formatPercent(item.running_share),
      ];
    case "spend":
      return [
        item.spend_usd,
        formatCost(item.spend_usd),
        `${formatPercent(item.spend_share)} of spend`,
      ];
    case "silent":
      return [
        item.signal_rate,
        formatPercent(item.signal_rate),
        `${formatPercent(item.error_rate)} errors`,
      ];
    case "trends":
      return [
        item.this_week,
        formatCount(item.this_week),
        item.is_new
          ? "New"
          : `${signs(item.pct_change)}${formatPercent(item.pct_change)}`,
      ];
    case "evals":
      return [
        item.gap,
        `${formatPercent(item.eval_rate)} eval`,
        `${formatPercent(item.outcome_rate)} resolved`,
      ];
    case "hurt":
      return [
        item.gap,
        metric(item.value, measure.unit),
        `${metric(item.rest, measure.unit)} rest`,
      ];
    case "moved":
      return [
        item.value,
        `${signs(item.value)}${metric(item.value, "number")}${measure.unit === "pct" ? " pp" : ""}`,
        item.is_new ? "New" : "",
      ];
    default:
      return [null, "–", ""];
  }
}

export default function LiveInsights({ scope, measure, view, onView, onOpen }) {
  const theme = useTheme();
  const [signal, setSignal] = useState("reasked");
  const [evalId, setEvalId] = useState("");
  const [limit, setLimit] = useState(12);
  const opts = { ...scope, view };
  if (view === "silent") opts.signal = signal;
  if (view === "evals" && evalId) opts.eval_id = evalId;
  if (!["moved", "hurt"].includes(view)) delete opts.measure;
  const query = useLiveRead("explore", opts);
  const data = query.data;
  const items = (data?.items ?? []).filter(
    (item) => item.topic_id || item.kind === "others",
  );
  const values = items.map((item) => rowValue(view, item, measure));
  const max = Math.max(0.00001, ...values.map(([n]) => Math.abs(n ?? 0)));
  const evals = data?.extra?.evals ?? [];
  const lens = scope.lens === "short" ? "short" : "want";
  return (
    <Box sx={panel}>
      <Stack
        {...row}
        sx={{ p: 2, borderBottom: "1px solid", borderColor: "divider" }}
      >
        <Typography component="h2" sx={{ ...titleStyle, flex: "1 1 180px" }}>
          {data?.title ?? DIAGNOSTICS.find((d) => d.id === view)?.label}
        </Typography>
        {view === "silent" && (
          <Choice
            label="Signal"
            options={signals}
            value={signal}
            onSelect={setSignal}
          />
        )}
        {view === "evals" && evals.length > 1 && (
          <Choice
            label="Eval"
            options={evals}
            value={evalId || data.extra.eval_id}
            onSelect={setEvalId}
          />
        )}
        <Button size="small" color="inherit" onClick={() => onView("bars")}>
          Back to topics
        </Button>
      </Stack>
      {query.isError ? (
        <Alert
          severity="warning"
          action={<Button onClick={() => query.refetch()}>Retry</Button>}
        >
          Could not load this view.
        </Alert>
      ) : query.isLoading ? (
        <Skeleton height={240} variant="rounded" />
      ) : (
        <Box sx={{ p: 2 }}>
          <Stack {...row} sx={{ mb: 1 }}>
            {data?.answer?.text && (
              <Typography variant="m3" sx={{ fontWeight: 600 }}>
                {data.answer.text}
              </Typography>
            )}
            <Typography variant="s1" color="text.secondary">
              {data?.scope_tag}
            </Typography>
          </Stack>
          {(data?.note || !items.length) && (
            <Typography variant="s1" color="text.secondary">
              {data?.note || "No qualifying groups in this period."}
            </Typography>
          )}
          {items.slice(0, limit).map((item, i) => {
            const [n, value, detail] = values[i];
            const daily = Array.isArray(item.daily) ? item.daily : null;
            const peak = daily ? Math.max(1, ...daily) : 0;
            return (
              <ButtonBase
                key={`${item.topic_id}-${i}`}
                disabled={!item.topic_id}
                onClick={() =>
                  onOpen(
                    { ...item, lens },
                    view === "fixfirst" ? "fix" : undefined,
                  )
                }
                sx={{
                  display: "grid",
                  gridTemplateColumns: {
                    xs: "minmax(0,1fr) auto",
                    md: "minmax(160px,1fr) minmax(160px,2fr) 130px 140px",
                  },
                  width: "100%",
                  gap: 1.5,
                  borderTop: "1px solid",
                  borderColor: "divider",
                  py: 1.25,
                  px: 0.75,
                  textAlign: "left",
                  typography: "s1",
                  "&:hover": { bgcolor: "action.hover" },
                  "&.Mui-focusVisible": {
                    outline: "2px solid",
                    outlineColor: "border.focus",
                  },
                }}
              >
                <Box sx={{ minWidth: 0 }}>
                  <Typography
                    variant="s1"
                    display="block"
                    noWrap
                    title={item.name}
                  >
                    {item.name}
                  </Typography>
                  {view === "hurt" && (
                    <Typography
                      variant="s1"
                      color="text.secondary"
                      display="block"
                      noWrap
                    >
                      {item.property?.label || item.property?.key} · {item.v}
                    </Typography>
                  )}
                </Box>
                <Box
                  sx={{
                    display: "flex",
                    gap: 0.5,
                    height: 20,
                    gridRow: { xs: 2, md: "auto" },
                    alignItems: daily ? "end" : "center",
                  }}
                >
                  {daily ? (
                    daily.map((k, j) => (
                      <Box
                        key={j}
                        title={formatCount(k)}
                        sx={{
                          height: `${(100 * k) / peak}%`,
                          flex: 1,
                          bgcolor: seriesColor(theme, 0),
                          borderRadius: "2px",
                        }}
                      />
                    ))
                  ) : (
                    <Box
                      sx={{
                        height: 9,
                        width: `${(100 * Math.abs(n ?? 0)) / max}%`,
                        borderRadius: "3px",
                        bgcolor: seriesColor(theme, 0),
                        opacity: 0.72,
                      }}
                    />
                  )}
                </Box>
                <Box sx={{ textAlign: "right", fontWeight: 600 }}>{value}</Box>
                <Box sx={{ textAlign: "right", color: "text.secondary" }}>
                  {detail}
                </Box>
              </ButtonBase>
            );
          })}
          {items.length > limit && (
            <Button size="small" onClick={() => setLimit(limit + 12)}>
              Show more
            </Button>
          )}
        </Box>
      )}
    </Box>
  );
}
LiveInsights.propTypes = {
  scope: PropTypes.object.isRequired,
  measure: PropTypes.object.isRequired,
  view: PropTypes.string.isRequired,
  onView: PropTypes.func.isRequired,
  onOpen: PropTypes.func.isRequired,
};
