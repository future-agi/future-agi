import React, { useState } from "react";
import PropTypes from "prop-types";
import { Box, Stack, Typography } from "@mui/material";
import TraceDetailDrawerV2 from "src/components/traceDetail/TraceDetailDrawerV2";

const preview = (v) =>
  v == null ? "" : typeof v === "string" ? v : JSON.stringify(v);

// A shared session: its traces in order. Each opens through the same share
// token (shared/<token>/traces/<trace_id>/), read-only.
export default function SharedSessionView({ token, data }) {
  const [openId, setOpenId] = useState(null);
  const traces = Array.isArray(data?.traces) ? data.traces : [];

  return (
    <Box data-shared-content sx={{ flex: 1, overflow: "auto", p: 2 }}>
      {traces.length === 0 ? (
        <Typography color="text.secondary">
          No traces in this session.
        </Typography>
      ) : (
        <Stack gap={1}>
          {traces.map((t, i) => (
            <Box
              key={t.trace_id}
              data-testid="shared-session-trace"
              role="button"
              tabIndex={0}
              onClick={() => setOpenId(t.trace_id)}
              onKeyDown={(e) => {
                if (e.key === "Enter") setOpenId(t.trace_id);
              }}
              sx={{
                p: 1.5,
                border: "1px solid",
                borderColor: "divider",
                borderRadius: 1,
                cursor: "pointer",
              }}
            >
              <Typography typography="s1" fontWeight="fontWeightMedium">
                {t.name || `Trace ${i + 1}`}
              </Typography>
              {t.start_time && (
                <Typography typography="s2" color="text.secondary">
                  {t.start_time}
                </Typography>
              )}
              {t.input != null && (
                <Typography typography="s2" noWrap>
                  {preview(t.input)}
                </Typography>
              )}
              {t.output != null && (
                <Typography typography="s2" color="text.secondary" noWrap>
                  {preview(t.output)}
                </Typography>
              )}
            </Box>
          ))}
        </Stack>
      )}
      <TraceDetailDrawerV2
        open={Boolean(openId)}
        onClose={() => setOpenId(null)}
        traceId={openId}
        sharedToken={token}
        readOnly
      />
    </Box>
  );
}

SharedSessionView.propTypes = {
  token: PropTypes.string.isRequired,
  data: PropTypes.shape({
    session_id: PropTypes.string,
    project: PropTypes.object,
    traces: PropTypes.array,
  }),
};
