import React from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Typography from "@mui/material/Typography";

import { shortDigest } from "../../lib/format";

const mono = { fontFamily: "monospace", fontSize: 11 };

export default function RevisionDiffPanel({ diff }) {
  if (!diff) return null;
  const deltaText =
    diff.fileDelta === 0
      ? `${diff.targetFiles} files`
      : `${diff.targetFiles} files (${diff.fileDelta > 0 ? `+${diff.fileDelta}` : diff.fileDelta})`;

  return (
    <Box
      data-testid="revision-diff-panel"
      sx={{
        display: "flex",
        flexDirection: "column",
        gap: 0.75,
        p: 1.5,
        border: "1px solid",
        borderColor: "divider",
        borderRadius: 1,
        bgcolor: "background.subtle",
      }}
    >
      <Typography
        typography="s2"
        fontWeight="fontWeightMedium"
        color="text.primary"
      >
        Changes from live revision {diff.fromRevision} to revision{" "}
        {diff.toRevision}
      </Typography>
      {!diff.hasChanges ? (
        <Typography typography="s2" color="text.secondary">
          The same project files, variable names and secrets. The values of
          variables are not shown here and can differ.
        </Typography>
      ) : (
        <>
          <Typography typography="s2" color="text.secondary">
            Bundle:{" "}
            {diff.bundleChanged ? (
              <>
                <Box component="span" sx={mono}>
                  {shortDigest(diff.liveDigest)}
                </Box>{" "}
                -&gt;{" "}
                <Box component="span" sx={mono}>
                  {shortDigest(diff.targetDigest)}
                </Box>{" "}
                · {deltaText}
              </>
            ) : (
              <>unchanged ({deltaText})</>
            )}
          </Typography>
          {(diff.envAdded.length > 0 ||
            diff.envRemoved.length > 0 ||
            diff.envChanged.length > 0) && (
            <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1 }}>
              {diff.envAdded.map((key) => (
                <Typography
                  key={`add-${key}`}
                  typography="s2"
                  sx={{ ...mono, color: "success.main" }}
                >
                  +{key}
                </Typography>
              ))}
              {diff.envChanged.map((key) => (
                <Typography
                  key={`chg-${key}`}
                  typography="s2"
                  sx={{ ...mono, color: "warning.main" }}
                >
                  ~{key}
                </Typography>
              ))}
              {diff.envRemoved.map((key) => (
                <Typography
                  key={`rem-${key}`}
                  typography="s2"
                  sx={{ ...mono, color: "error.main" }}
                >
                  -{key}
                </Typography>
              ))}
            </Box>
          )}
          {(diff.secretsAdded.length > 0 || diff.secretsRemoved.length > 0) && (
            <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1 }}>
              {diff.secretsAdded.map((name) => (
                <Typography
                  key={`sadd-${name}`}
                  typography="s2"
                  sx={{ ...mono, color: "success.main" }}
                >
                  +secret:{name}
                </Typography>
              ))}
              {diff.secretsRemoved.map((name) => (
                <Typography
                  key={`srem-${name}`}
                  typography="s2"
                  sx={{ ...mono, color: "error.main" }}
                >
                  -secret:{name}
                </Typography>
              ))}
            </Box>
          )}
        </>
      )}
    </Box>
  );
}

RevisionDiffPanel.propTypes = {
  diff: PropTypes.object,
};
