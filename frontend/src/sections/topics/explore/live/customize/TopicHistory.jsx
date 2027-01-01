import React from "react";
import PropTypes from "prop-types";
import { Box, Chip, Skeleton, Stack, Typography } from "@mui/material";
import ErrorState from "src/components/error-state";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { formatWhen } from "src/sections/projects/Insights/insightsFormat";
import CustomizeDrawer from "./CustomizeDrawer";
import { useEditHistory } from "./customizeApi";
import { historyVersions } from "./editModel";

// Topic list history: each version of a grouping's topic list, newest
// first, with who made it, when, and what changed. A person's renames,
// merges and splits stay through the nightly run.

// "Dec 3, 10:12 AM · You": when a version was made and by whom.
function metaLine(v) {
  const when = v.at ? formatWhen(v.at) : null;
  return [when, v.who.join(", ")].filter(Boolean).join(" · ");
}

export default function TopicHistory({ projectId, lens, onClose }) {
  const history = useEditHistory(projectId, lens.id);
  const { user } = useSafeAuthContext();
  const versions = historyVersions(history.data, user?.id ?? null);
  let body;
  if (history.isLoading)
    body = (
      <Stack gap={1.5} aria-label="Loading history">
        {[0, 1, 2].map((i) => (
          <Skeleton key={i} variant="rounded" height={48} />
        ))}
      </Stack>
    );
  else if (history.isError)
    body = (
      <ErrorState
        title="Could not read the history"
        onRetry={() => history.refetch()}
      />
    );
  else if (!versions.length)
    body = (
      <Typography variant="s1" color="text.secondary">
        No changes yet. Topics made this list, and nobody has edited it.
      </Typography>
    );
  else
    body = (
      <Stack component="ol" gap={2} sx={{ m: 0, p: 0, listStyle: "none" }}>
        {versions.map((v, i) => (
          <Stack
            component="li"
            // A version number can come back after Topics is set up again.
            key={`${v.version}-${i}`}
            direction="row"
            gap={1.5}
            aria-label={`Version ${v.version}`}
          >
            <Box
              aria-hidden="true"
              sx={{
                mt: 0.75,
                width: 8,
                height: 8,
                flexShrink: 0,
                borderRadius: "50%",
                bgcolor: v.current ? "primary.main" : "divider",
              }}
            />
            <Box sx={{ flex: 1, minWidth: 0 }}>
              <Stack direction="row" alignItems="center" gap={1}>
                <Typography variant="s1" sx={{ fontWeight: 500 }}>
                  Version {v.version}
                </Typography>
                {v.current && <Chip size="small" label="Current" />}
                <Box sx={{ flex: 1 }} />
                <Typography variant="s3" color="text.tertiary">
                  {metaLine(v)}
                </Typography>
              </Stack>
              <Box component="ul" sx={{ m: 0, mt: 0.5, pl: 2.25 }}>
                {v.changes.map((line, i) => (
                  <Typography component="li" variant="s1" key={i}>
                    {line}
                  </Typography>
                ))}
              </Box>
            </Box>
          </Stack>
        ))}
      </Stack>
    );
  return (
    <CustomizeDrawer
      title={`Topic list history · ${lens.name}`}
      width={480}
      onClose={onClose}
      footer={
        <Typography variant="s3" color="text.secondary">
          Your renames, merges and splits are never undone by the nightly run.
        </Typography>
      }
    >
      {body}
    </CustomizeDrawer>
  );
}

TopicHistory.propTypes = {
  projectId: PropTypes.string.isRequired,
  lens: PropTypes.shape({
    id: PropTypes.string.isRequired,
    name: PropTypes.string,
  }).isRequired,
  onClose: PropTypes.func.isRequired,
};
