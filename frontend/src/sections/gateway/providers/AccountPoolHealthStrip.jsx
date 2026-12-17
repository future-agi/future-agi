import React, { useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Chip from "@mui/material/Chip";
import LinearProgress from "@mui/material/LinearProgress";
import Popover from "@mui/material/Popover";
import Stack from "@mui/material/Stack";
import Typography from "@mui/material/Typography";
import { alpha, useTheme } from "@mui/material/styles";

const CARD_SX = {
  p: 1.75,
  borderRadius: "8px",
  border: "1px solid",
  borderColor: "divider",
  bgcolor: "background.paper",
  minWidth: 0,
};

function formatCompactTokens(n) {
  const v = Number(n || 0);
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(1)}M`;
  if (v >= 1_000) return `${(v / 1_000).toFixed(1)}K`;
  return String(v);
}

export default function AccountPoolHealthStrip({ health, models }) {
  const theme = useTheme();
  const [modelsAnchor, setModelsAnchor] = useState(null);

  const activeCount = health?.active_accounts ?? 0;
  const coolingCount = health?.cooling_accounts ?? 0;
  const totalCount = health?.total_accounts ?? 0;
  const headroom = Math.max(
    0,
    Math.min(100, Math.round(health?.headroom_pct ?? 100)),
  );
  const failovers = health?.total_failovers ?? 0;
  const cacheHitRate = Math.max(
    0,
    Math.min(100, Math.round(health?.cache_hit_rate_pct ?? 0)),
  );
  const cacheReadTokens = health?.total_cache_read_tokens ?? 0;
  const cacheSavings = Number(health?.estimated_cache_savings_usd ?? 0);
  const stickySessions = health?.total_sticky_sessions ?? 0;
  const modelList = Array.isArray(models) ? models : [];
  const modelsCount = modelList.length || health?.models_available || 0;

  return (
    <>
      <Box
        data-testid="account-pool-health-strip"
        sx={{
          display: "grid",
          gridTemplateColumns: {
            xs: "1fr",
            sm: "repeat(2, minmax(0, 1fr))",
            lg: "repeat(4, minmax(0, 1fr))",
          },
          gap: 1.5,
        }}
      >
        {/* KPI 1: Connected Accounts */}
        <Box sx={CARD_SX}>
          <Typography variant="caption" color="text.secondary" fontWeight={500}>
            Connected Accounts
          </Typography>
          <Stack
            direction="row"
            alignItems="baseline"
            spacing={1}
            sx={{ mt: 0.75 }}
          >
            <Typography
              variant="h5"
              fontWeight={600}
              sx={{ fontVariantNumeric: "tabular-nums" }}
              data-testid="pool-health-total"
            >
              {totalCount}
            </Typography>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              {activeCount} active · {coolingCount} cooling
            </Typography>
          </Stack>
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{
              display: "block",
              mt: 0.5,
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {health?.workspace_pool_count ?? 0} team shared ·{" "}
            {health?.personal_count ?? 0} personal
          </Typography>
        </Box>

        {/* KPI 2: Balanced Headroom */}
        <Box sx={CARD_SX}>
          <Typography variant="caption" color="text.secondary" fontWeight={500}>
            Balanced Headroom
          </Typography>
          <Stack
            direction="row"
            alignItems="baseline"
            justifyContent="space-between"
            sx={{ mt: 0.75 }}
          >
            <Typography
              variant="h5"
              fontWeight={600}
              sx={{ fontVariantNumeric: "tabular-nums" }}
              data-testid="pool-health-headroom"
            >
              {headroom}%
            </Typography>
            <Typography
              variant="caption"
              color="text.secondary"
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              Soft cap {Math.round(health?.soft_balance_cap_pct ?? 80)}%
            </Typography>
          </Stack>
          <LinearProgress
            variant="determinate"
            value={headroom}
            color={
              headroom > 40 ? "success" : headroom > 15 ? "warning" : "error"
            }
            sx={{
              mt: 1,
              height: 5,
              borderRadius: 3,
              bgcolor: alpha(theme.palette.text.primary, 0.08),
            }}
          />
        </Box>

        {/* KPI 3: Prompt Cache Hit Rate */}
        <Box sx={CARD_SX}>
          <Typography variant="caption" color="text.secondary" fontWeight={500}>
            Prompt Cache Hit Rate
          </Typography>
          <Stack
            direction="row"
            alignItems="baseline"
            justifyContent="space-between"
            sx={{ mt: 0.75 }}
          >
            <Typography
              variant="h5"
              fontWeight={600}
              sx={{ fontVariantNumeric: "tabular-nums" }}
              data-testid="pool-health-cache-hit"
            >
              {cacheHitRate}%
            </Typography>
            <Typography
              variant="caption"
              color="success.main"
              fontWeight={600}
              sx={{ fontVariantNumeric: "tabular-nums" }}
            >
              {formatCompactTokens(cacheReadTokens)} cached tok
            </Typography>
          </Stack>
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{
              display: "block",
              mt: 0.5,
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {stickySessions} sticky{" "}
            {stickySessions === 1 ? "session" : "sessions"} · ~$
            {cacheSavings.toFixed(2)} saved
          </Typography>
        </Box>

        {/* KPI 4: Failover Protection */}
        <Box sx={CARD_SX}>
          <Typography variant="caption" color="text.secondary" fontWeight={500}>
            Failover Protection
          </Typography>
          <Stack
            direction="row"
            alignItems="center"
            justifyContent="space-between"
            spacing={1}
            sx={{ mt: 0.75 }}
          >
            <Chip
              size="small"
              color="success"
              variant="outlined"
              label="Active"
              data-testid="pool-failover-status"
            />
            <Chip
              clickable
              size="small"
              color="primary"
              variant="outlined"
              data-testid="pool-models-pill"
              label={`${modelsCount} ${modelsCount === 1 ? "model" : "models"}`}
              onClick={(e) => setModelsAnchor(e.currentTarget)}
              sx={{ fontVariantNumeric: "tabular-nums" }}
            />
          </Stack>
          <Typography
            variant="caption"
            color="text.secondary"
            sx={{
              display: "block",
              mt: 0.75,
              fontVariantNumeric: "tabular-nums",
            }}
          >
            {failovers} automatic 429{" "}
            {failovers === 1 ? "failover" : "failovers"}
          </Typography>
        </Box>
      </Box>

      <Popover
        open={Boolean(modelsAnchor)}
        anchorEl={modelsAnchor}
        onClose={() => setModelsAnchor(null)}
        anchorOrigin={{ vertical: "bottom", horizontal: "left" }}
        transformOrigin={{ vertical: "top", horizontal: "left" }}
        slotProps={{
          paper: {
            sx: {
              p: 1.75,
              width: 340,
              maxWidth: "calc(100vw - 32px)",
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "8px",
            },
          },
        }}
      >
        <Typography variant="subtitle2" fontWeight={600} sx={{ mb: 0.5 }}>
          Unlocked Models ({modelsCount})
        </Typography>
        <Typography
          variant="caption"
          color="text.secondary"
          sx={{ display: "block", mb: 1.25 }}
        >
          Routed automatically with prompt-cache affinity across Gateway API,
          Claude Code, Codex & Omega Console.
        </Typography>
        {modelList.length === 0 ? (
          <Typography variant="body2" color="text.secondary">
            Connect an account to unlock balanced models.
          </Typography>
        ) : (
          <Stack spacing={0.75} sx={{ maxHeight: 260, overflowY: "auto" }}>
            {modelList.map((m) => (
              <Stack
                key={`${m.provider}-${m.id}`}
                direction="row"
                alignItems="center"
                justifyContent="space-between"
                spacing={1}
                sx={{
                  px: 1,
                  py: 0.75,
                  borderRadius: "6px",
                  border: "1px solid",
                  borderColor: "divider",
                }}
              >
                <Box sx={{ minWidth: 0 }}>
                  <Typography variant="body2" fontWeight={500} noWrap>
                    {m.id}
                  </Typography>
                  <Typography variant="caption" color="text.secondary">
                    {m.provider} · {m.active_accounts}/{m.account_count} active
                  </Typography>
                </Box>
                <Chip
                  size="small"
                  variant="outlined"
                  label={`${Math.round(m.headroom_pct ?? 100)}%`}
                  sx={{ fontVariantNumeric: "tabular-nums" }}
                />
              </Stack>
            ))}
          </Stack>
        )}
      </Popover>
    </>
  );
}

AccountPoolHealthStrip.propTypes = {
  health: PropTypes.object,
  models: PropTypes.array,
};
