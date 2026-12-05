import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Button,
  Chip,
  CircularProgress,
  Radio,
  RadioGroup,
  Stack,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import StatusBadge from "src/components/status-badge";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  BENCHMARK_COPY,
  sourceModeLabelOf,
  splitsSummaryOf,
} from "./benchmarkCopy";

/**
 * Step 1 (Screen 2): Choose a public benchmark from the live catalog.
 * Private team benchmarks (`accessStatus === "needs_access"`) show
 * "Listed · Needs access" with an explanatory note and cannot be selected.
 */
export default function ChooseStep({
  benchmarks,
  isLoading,
  error,
  onRetry,
  selectedId,
  onSelect,
}) {
  if (isLoading) {
    return (
      <Stack alignItems="center" justifyContent="center" sx={{ py: 6 }}>
        <CircularProgress size={24} aria-label="Loading public benchmarks" />
      </Stack>
    );
  }

  if (error) {
    return (
      <Alert
        severity="error"
        variant="outlined"
        action={
          onRetry ? (
            <Button size="small" color="inherit" onClick={onRetry}>
              Retry
            </Button>
          ) : null
        }
      >
        {errorMessage(error)}
      </Alert>
    );
  }

  if (!benchmarks.length) {
    return (
      <Box
        sx={{
          border: "1px dashed",
          borderColor: "divider",
          borderRadius: "8px",
          p: 3,
          textAlign: "center",
        }}
      >
        <Typography sx={{ typography: "s1", color: "text.secondary" }}>
          No public benchmarks are available to import yet.
        </Typography>
      </Box>
    );
  }

  return (
    <Stack spacing={1.5}>
      <Typography sx={{ typography: "s2", color: "text.secondary" }}>
        Pick a benchmark to import with its own grader and pinned upstream
        revision.
      </Typography>

      <RadioGroup
        aria-label="Choose a public benchmark"
        value={selectedId || ""}
        onChange={(_, value) => {
          const picked = benchmarks.find((entry) => entry.id === value);
          if (picked && picked.accessStatus !== "needs_access") {
            onSelect(picked);
          }
        }}
      >
        <Stack spacing={1.5}>
          {benchmarks.map((entry) => {
            const needsAccess = entry.accessStatus === "needs_access";
            const selected = !needsAccess && entry.id === selectedId;
            const splitsLine = splitsSummaryOf(
              entry.defaultSplits,
              entry.testOnly,
            );
            const sourceLabel = sourceModeLabelOf(entry.sourceMode);
            const radioId = `benchmark-choice-${entry.id}`;

            return (
              <Box
                key={entry.id}
                component="label"
                htmlFor={radioId}
                sx={{
                  display: "block",
                  p: 2,
                  border: "1px solid",
                  borderColor: selected ? "primary.main" : "divider",
                  borderRadius: "8px",
                  bgcolor: needsAccess
                    ? "background.neutral"
                    : selected
                      ? "action.selected"
                      : "background.paper",
                  opacity: needsAccess ? 0.8 : 1,
                  cursor: needsAccess ? "not-allowed" : "pointer",
                  transition: "border-color 120ms ease",
                }}
              >
                <Stack direction="row" alignItems="flex-start" spacing={1.25}>
                  <Radio
                    id={radioId}
                    size="small"
                    value={entry.id}
                    disabled={needsAccess}
                    inputProps={{ "aria-label": `Select ${entry.name}` }}
                    sx={{ p: 0.25, mt: 0.125 }}
                  />
                  <Box sx={{ flex: 1, minWidth: 0 }}>
                    <Stack
                      direction="row"
                      alignItems="center"
                      justifyContent="space-between"
                      flexWrap="wrap"
                      gap={1}
                    >
                      <Stack
                        direction="row"
                        alignItems="center"
                        spacing={1}
                        flexWrap="wrap"
                        useFlexGap
                      >
                        <Typography sx={{ typography: "s1", fontWeight: 600 }}>
                          {entry.name}
                        </Typography>
                        {entry.testOnly && (
                          <Chip
                            size="small"
                            variant="outlined"
                            label={BENCHMARK_COPY.testOnlyLabel}
                          />
                        )}
                        {entry.domain && (
                          <Chip
                            size="small"
                            variant="outlined"
                            label={entry.domain}
                          />
                        )}
                      </Stack>

                      <StatusBadge
                        status={entry.accessLabel}
                        label={
                          entry.accessLabel ||
                          (needsAccess ? "Listed · Needs access" : "Public")
                        }
                        role={needsAccess ? "warning" : "success"}
                        variant="badge"
                        size="sm"
                        dot={false}
                        icon={
                          needsAccess ? (
                            <Iconify
                              icon="solar:lock-keyhole-linear"
                              width={12}
                            />
                          ) : (
                            <Iconify icon="solar:globe-linear" width={12} />
                          )
                        }
                      />
                    </Stack>

                    {entry.description && (
                      <Typography
                        sx={{
                          typography: "s2",
                          color: "text.secondary",
                          mt: 0.5,
                        }}
                      >
                        {entry.description}
                      </Typography>
                    )}

                    <Stack
                      direction="row"
                      flexWrap="wrap"
                      useFlexGap
                      spacing={2}
                      sx={{ mt: 1 }}
                    >
                      <Typography
                        sx={{ typography: "s3", color: "text.tertiary" }}
                      >
                        <Box
                          component="span"
                          sx={{ color: "text.secondary", fontWeight: 500 }}
                        >
                          Upstream:
                        </Box>{" "}
                        {entry.upstream}
                      </Typography>
                      <Typography
                        sx={{ typography: "s3", color: "text.tertiary" }}
                      >
                        <Box
                          component="span"
                          sx={{ color: "text.secondary", fontWeight: 500 }}
                        >
                          License:
                        </Box>{" "}
                        {entry.license}
                      </Typography>
                      <Typography
                        sx={{ typography: "s3", color: "text.tertiary" }}
                      >
                        <Box
                          component="span"
                          sx={{ color: "text.secondary", fontWeight: 500 }}
                        >
                          Grader:
                        </Box>{" "}
                        {entry.graderLabel}
                      </Typography>
                      <Typography
                        sx={{ typography: "s3", color: "text.tertiary" }}
                      >
                        <Box
                          component="span"
                          sx={{ color: "text.secondary", fontWeight: 500 }}
                        >
                          Splits:
                        </Box>{" "}
                        {splitsLine}
                      </Typography>
                      {sourceLabel && (
                        <Typography
                          sx={{ typography: "s3", color: "text.tertiary" }}
                        >
                          <Box
                            component="span"
                            sx={{ color: "text.secondary", fontWeight: 500 }}
                          >
                            Source:
                          </Box>{" "}
                          {sourceLabel}
                        </Typography>
                      )}
                    </Stack>

                    {needsAccess && entry.accessNote && (
                      <Stack
                        direction="row"
                        spacing={0.75}
                        alignItems="center"
                        sx={{ mt: 1 }}
                      >
                        <Iconify
                          icon="solar:info-circle-linear"
                          width={14}
                          sx={{ color: "text.secondary", flexShrink: 0 }}
                        />
                        <Typography
                          sx={{ typography: "s3", color: "text.secondary" }}
                        >
                          {entry.accessNote}
                        </Typography>
                      </Stack>
                    )}
                  </Box>
                </Stack>
              </Box>
            );
          })}
        </Stack>
      </RadioGroup>
    </Stack>
  );
}

ChooseStep.propTypes = {
  benchmarks: PropTypes.arrayOf(PropTypes.object).isRequired,
  isLoading: PropTypes.bool,
  error: PropTypes.any,
  onRetry: PropTypes.func,
  selectedId: PropTypes.string,
  onSelect: PropTypes.func.isRequired,
};
