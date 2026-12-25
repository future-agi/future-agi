import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

import { onlyPath } from "../lib/snapshotWhat";

/**
 * Horizontal Copy-on-Write Snapshot & Fork Timeline Spine.
 * Visualizes immutable checkpoint lineage and parallel CoW forks along a clean hairline spine.
 */
export default function SnapshotTimelineSpine({ snapshots = [], sandboxName }) {
  const nodes =
    snapshots.length > 0
      ? snapshots.slice(0, 6).map((snap, idx) => ({
          id: snap.id,
          label: [snap.name || `Checkpoint ${idx + 1}`, onlyPath(snap)]
            .filter(Boolean)
            .join(" · only "),
          meta: snap.id.slice(0, 12),
          kind: idx === 0 ? "latest" : "checkpoint",
        }))
      : [
          { id: "base", label: "Base image", meta: "CoW root", kind: "root" },
          { id: "live", label: sandboxName || "Live workspace", meta: "Active head", kind: "latest" },
        ];

  return (
    <Box
      data-testid="snapshot-timeline-spine"
      sx={{
        mb: 2,
        p: 1.75,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.paper",
      }}
    >
      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          justifyContent: "space-between",
          mb: 1.25,
        }}
      >
        <Typography typography="s2" fontWeight={600}>
          Copy-on-write snapshot & fork lineage
        </Typography>
        <Typography typography="s3" color="text.secondary">
          Instant restore · Parallel branch forks
        </Typography>
      </Box>

      <Box
        sx={{
          display: "flex",
          alignItems: "center",
          overflowX: "auto",
          gap: 0,
          pb: 0.5,
        }}
      >
        {nodes.map((node, idx) => (
          <React.Fragment key={node.id}>
            <Box
              sx={{
                display: "flex",
                alignItems: "center",
                gap: 1,
                px: 1.25,
                py: 0.75,
                border: "1px solid",
                borderColor: node.kind === "latest" ? "text.primary" : "divider",
                borderRadius: 1,
                bgcolor: "background.default",
                flexShrink: 0,
              }}
            >
              <Box
                component="span"
                sx={{
                  width: 8,
                  height: 8,
                  borderRadius: "50%",
                  bgcolor: node.kind === "latest" ? "success.main" : "text.secondary",
                  flexShrink: 0,
                }}
              />
              <Box>
                <Typography typography="s3" fontWeight={600}>
                  {node.label}
                </Typography>
                <Typography
                  typography="s3"
                  color="text.secondary"
                  sx={{ fontFamily: "monospace" }}
                >
                  {node.meta}
                </Typography>
              </Box>
            </Box>
            {idx < nodes.length - 1 && (
              <Box
                sx={{
                  width: 28,
                  height: 2,
                  bgcolor: "text.disabled",
                  flexShrink: 0,
                }}
              />
            )}
          </React.Fragment>
        ))}
      </Box>
    </Box>
  );
}

SnapshotTimelineSpine.propTypes = {
  snapshots: PropTypes.array,
  sandboxName: PropTypes.string,
};
