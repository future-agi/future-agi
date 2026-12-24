import PropTypes from "prop-types";
import { useQuery } from "@tanstack/react-query";
import { Box, Button, Stack, Typography } from "@mui/material";

import ContentSkeleton from "src/components/content-skeleton";
import ErrorState from "src/components/error-state";
import Iconify from "src/components/iconify";
import {
  fetchCandidatePatch,
  patchFileName,
} from "src/api/simulate-environments/fixRuns";

import { downloadText } from "./downloadText";
import { winnerOf } from "./fixRunView";
import { parseDiff } from "./parseDiff";

function DiffLine({ line }) {
  const add = line.type === "add";
  const remove = line.type === "remove";
  return (
    <Stack
      direction="row"
      sx={{
        bgcolor: add
          ? "status.success.bg"
          : remove
            ? "status.danger.bg"
            : "transparent",
      }}
    >
      <Box
        sx={{
          typography: "code_md",
          width: 24,
          flexShrink: 0,
          textAlign: "center",
          color: "text.tertiary",
        }}
      >
        {add ? "+" : remove ? "−" : ""}
      </Box>
      <Typography
        component="span"
        sx={{
          typography: "code_md",
          whiteSpace: "pre-wrap",
          wordBreak: "break-word",
          color: remove ? "text.secondary" : "text.primary",
        }}
      >
        {line.text}
      </Typography>
    </Stack>
  );
}
DiffLine.propTypes = { line: PropTypes.object.isRequired };

// The design's Changes tab (WinnerChanges): the chosen trial's change against
// the version it started from, as a diff.
export default function FixChangesTab({ fix, candidateId }) {
  const trials = [...(fix.candidates || [])].sort(
    (a, b) => a.attempt - b.attempt,
  );
  // The trial "Review Trial N" asked for, else the winner.
  const picked = candidateId || winnerOf(fix)?.id || trials[0]?.id;
  const candidate = trials.find((c) => c.id === picked);
  const {
    data: patch,
    isLoading,
    isError,
    refetch,
  } = useQuery({
    queryKey: ["agent-fix-run-patch", fix.id, picked],
    queryFn: () => fetchCandidatePatch(fix.id, picked),
    enabled: !!picked,
    staleTime: Infinity,
  });
  if (!candidate) return null;
  const files = parseDiff(patch);
  return (
    <Box>
      <Stack direction="row" justifyContent="flex-end" sx={{ mb: 1.5 }}>
        {patch && (
          <Button variant="outlined"
            size="small"
            startIcon={<Iconify icon="solar:download-linear" width={14} />}
            onClick={() =>
              downloadText(patchFileName(fix.id, candidate.attempt), patch)
            }
          >
            Download patch
          </Button>
        )}
      </Stack>
      {isLoading && (
        <ContentSkeleton variant="panel" label="Loading the change" />
      )}
      {isError && (
        <ErrorState
          title="Could not load the change"
          detail="The candidate itself is unaffected."
          onRetry={() => refetch()}
        />
      )}
      <Stack spacing={1.5}>
        {files.map((f) => (
          <Box
            key={f.file}
            sx={{
              border: "1px solid",
              borderColor: "divider",
              borderRadius: "8px",
              overflow: "hidden",
            }}
          >
            <Typography
              sx={{
                typography: "code_md",
                px: 1.5,
                py: 0.75,
                fontWeight: 400,
                borderBottom: "1px solid",
                borderColor: "divider",
              }}
            >
              {f.file}
            </Typography>
            {f.lines.map((line, i) => (
              // eslint-disable-next-line react/no-array-index-key
              <DiffLine key={i} line={line} />
            ))}
          </Box>
        ))}
      </Stack>
    </Box>
  );
}

FixChangesTab.propTypes = {
  fix: PropTypes.object.isRequired,
  candidateId: PropTypes.string,
};
