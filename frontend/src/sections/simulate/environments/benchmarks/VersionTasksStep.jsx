import PropTypes from "prop-types";
import {
  Alert,
  Box,
  Checkbox,
  Chip,
  FormControl,
  FormControlLabel,
  InputLabel,
  MenuItem,
  Radio,
  RadioGroup,
  Select,
  Stack,
  TextField,
  Typography,
} from "@mui/material";
import Iconify from "src/components/iconify";
import {
  BENCHMARK_COPY,
  metricLabelForRepeats,
  sourceModeLabelOf,
  splitCountsOf,
  subsetNoticeOf,
} from "./benchmarkCopy";
import { ImportScopeSummary } from "./ImportExplainer";

/**
 * Step 2 (Screen 3): Configure pinned upstream revision, repeats, and task scope
 * (All tasks or Subset). Whenever Subset is chosen, displays an explicit subset
 * warning that scores apply only to the subset, not the full benchmark.
 */
export default function VersionTasksStep({
  benchmark,
  revision,
  repeats,
  taskSelectionMode,
  subsetSizeInput,
  selectedTaskIds,
  isUpstreamUpdate = false,
  onChange,
  error,
}) {
  const revisions = benchmark.availableRevisions || [];
  const presets = benchmark.subsetPresets || [];
  const sampleTasks = benchmark.sampleTasks || [];
  const totalTasks = benchmark.upstreamTotalTasks ?? 0;
  const taskUnit = totalTasks === 1 ? "task" : "tasks";
  const maxSubset = Math.max(1, (totalTasks || 2) - 1);
  const sourceLabel = sourceModeLabelOf(benchmark.sourceMode);
  const defaultSplitsLine = benchmark.defaultSplits
    ? splitCountsOf(benchmark.defaultSplits)
    : null;

  const repeatChoices = Array.from(
    new Set([1, 3, 5, benchmark.defaultRepeats || 1, repeats || 1]),
  ).sort((a, b) => a - b);

  const parsedSubsetSize = Number.parseInt(subsetSizeInput, 10);
  const effectiveSubsetCount =
    selectedTaskIds.length > 0
      ? selectedTaskIds.length
      : Number.isFinite(parsedSubsetSize)
        ? Math.min(maxSubset, Math.max(1, parsedSubsetSize))
        : presets[0]?.size || Math.min(20, maxSubset);

  const activePreset = presets.find(
    (preset) =>
      selectedTaskIds.length === 0 && preset.size === effectiveSubsetCount,
  );
  const subsetNotice = subsetNoticeOf({
    isSubset: taskSelectionMode === "subset",
    subsetLabel:
      activePreset?.label ||
      `Subset · ${effectiveSubsetCount} of ${benchmark.upstreamTotalTasks} tasks`,
    count: effectiveSubsetCount,
    total: benchmark.upstreamTotalTasks,
  });

  const toggleTask = (taskId) => {
    const exists = selectedTaskIds.includes(taskId);
    const next = exists
      ? selectedTaskIds.filter((id) => id !== taskId)
      : [...selectedTaskIds, taskId];
    onChange({
      selectedTaskIds: next,
      ...(next.length > 0 ? { subsetSizeInput: String(next.length) } : {}),
    });
  };

  return (
    <Stack spacing={2.5}>
      <Box
        sx={{
          p: 1.5,
          border: "1px solid",
          borderColor: "divider",
          borderRadius: "8px",
          bgcolor: "background.neutral",
        }}
      >
        <Stack
          direction="row"
          alignItems="center"
          justifyContent="space-between"
          spacing={1}
        >
          <Typography sx={{ typography: "s1", fontWeight: 600 }}>
            {benchmark.name}
          </Typography>
          <Chip size="small" variant="outlined" label={benchmark.license} />
        </Stack>
        <Typography
          sx={{ typography: "s3", color: "text.secondary", mt: 0.25 }}
        >
          {`${benchmark.upstream} · ${benchmark.graderLabel}`}
        </Typography>
        {(defaultSplitsLine || sourceLabel) && (
          <Stack
            direction="row"
            flexWrap="wrap"
            useFlexGap
            spacing={2}
            sx={{ mt: 0.75 }}
          >
            {defaultSplitsLine && (
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                <Box
                  component="span"
                  sx={{ color: "text.secondary", fontWeight: 500 }}
                >
                  Splits:
                </Box>{" "}
                {defaultSplitsLine}
              </Typography>
            )}
            {sourceLabel && (
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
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
        )}
      </Box>

      {isUpstreamUpdate && (
        <Alert
          severity="info"
          variant="outlined"
          icon={<Iconify icon="solar:info-circle-linear" width={16} />}
        >
          Importing a new upstream revision requires a fresh score parity check.
          Scores on the previous locked release stay unchanged.
        </Alert>
      )}

      {error && (
        <Alert severity="error" variant="outlined">
          {error}
        </Alert>
      )}

      <Stack direction={{ xs: "column", sm: "row" }} spacing={2}>
        <FormControl fullWidth size="small">
          <InputLabel id="benchmark-revision-label">
            Pinned upstream revision
          </InputLabel>
          <Select
            labelId="benchmark-revision-label"
            label="Pinned upstream revision"
            value={revision}
            onChange={(event) => onChange({ revision: event.target.value })}
          >
            {revisions.map((item) => (
              <MenuItem key={item.revision} value={item.revision}>
                <Stack
                  direction="row"
                  alignItems="center"
                  justifyContent="space-between"
                  spacing={1}
                  sx={{ width: 1 }}
                >
                  <span>{item.label || item.revision}</span>
                  <Typography
                    component="span"
                    sx={{ typography: "s3", color: "text.tertiary" }}
                  >
                    {item.revision}
                  </Typography>
                </Stack>
              </MenuItem>
            ))}
          </Select>
        </FormControl>

        <FormControl sx={{ minWidth: 160 }} size="small">
          <InputLabel id="benchmark-repeats-label">Repeats</InputLabel>
          <Select
            labelId="benchmark-repeats-label"
            label="Repeats"
            value={repeats}
            onChange={(event) =>
              onChange({ repeats: Number(event.target.value) })
            }
          >
            {repeatChoices.map((count) => (
              <MenuItem key={count} value={count}>
                {`${count} (${metricLabelForRepeats(count)})`}
              </MenuItem>
            ))}
          </Select>
        </FormControl>
      </Stack>

      <Box>
        <Typography sx={{ typography: "s2", fontWeight: 600, mb: 0.75 }}>
          Task scope
        </Typography>
        <RadioGroup
          value={taskSelectionMode}
          onChange={(event) =>
            onChange({ taskSelectionMode: event.target.value })
          }
        >
          <FormControlLabel
            value="all"
            control={<Radio size="small" />}
            label={
              <Typography sx={{ typography: "s2" }}>
                {`All tasks (${totalTasks} ${taskUnit})`}
              </Typography>
            }
          />
          <FormControlLabel
            value="subset"
            control={<Radio size="small" />}
            label={
              <Typography sx={{ typography: "s2" }}>Subset of tasks</Typography>
            }
          />
        </RadioGroup>

        {taskSelectionMode === "subset" && (
          <Stack spacing={1.5} sx={{ mt: 1.25, pl: 3.5 }}>
            {presets.length > 0 && (
              <Stack direction="row" flexWrap="wrap" useFlexGap spacing={1}>
                {presets.map((preset) => {
                  const active =
                    selectedTaskIds.length === 0 &&
                    effectiveSubsetCount === preset.size;
                  return (
                    <Chip
                      key={preset.id}
                      size="small"
                      clickable
                      color={active ? "primary" : "default"}
                      variant={active ? "filled" : "outlined"}
                      label={preset.label}
                      onClick={() =>
                        onChange({
                          subsetSizeInput: String(preset.size),
                          selectedTaskIds: [],
                        })
                      }
                    />
                  );
                })}
              </Stack>
            )}

            <TextField
              size="small"
              type="number"
              label="Subset task count"
              value={
                selectedTaskIds.length > 0
                  ? String(selectedTaskIds.length)
                  : subsetSizeInput
              }
              disabled={selectedTaskIds.length > 0}
              inputProps={{
                min: 1,
                max: maxSubset,
              }}
              onChange={(event) =>
                onChange({ subsetSizeInput: event.target.value })
              }
              onBlur={() => {
                const parsed = Number.parseInt(subsetSizeInput, 10);
                const clamped = Number.isFinite(parsed)
                  ? Math.min(maxSubset, Math.max(1, parsed))
                  : presets[0]?.size || Math.min(20, maxSubset);
                onChange({ subsetSizeInput: String(clamped) });
              }}
              helperText={`Between 1 and ${maxSubset} tasks`}
              sx={{ maxWidth: 220 }}
            />

            {sampleTasks.length > 0 && (
              <Box>
                <Typography
                  sx={{ typography: "s3", color: "text.tertiary", mb: 0.5 }}
                >
                  Or pick specific tasks (optional)
                </Typography>
                <Stack
                  spacing={0.25}
                  sx={{
                    maxHeight: 140,
                    overflow: "auto",
                    border: "1px solid",
                    borderColor: "divider",
                    borderRadius: "6px",
                    p: 0.75,
                  }}
                >
                  {sampleTasks.map((task) => {
                    const taskId = typeof task === "string" ? task : task.id;
                    const taskLabel =
                      typeof task === "string" ? task : task.label || task.id;
                    return (
                      <FormControlLabel
                        key={taskId}
                        control={
                          <Checkbox
                            size="small"
                            checked={selectedTaskIds.includes(taskId)}
                            onChange={() => toggleTask(taskId)}
                          />
                        }
                        label={
                          <Typography
                            sx={{
                              typography: "s3",
                              fontFamily: "ui-monospace, Menlo, monospace",
                            }}
                          >
                            {taskLabel}
                          </Typography>
                        }
                        sx={{ m: 0 }}
                      />
                    );
                  })}
                </Stack>
              </Box>
            )}

            {subsetNotice && (
              <Alert
                severity="warning"
                variant="outlined"
                icon={
                  <Iconify icon="solar:danger-triangle-linear" width={16} />
                }
              >
                {subsetNotice}
              </Alert>
            )}
          </Stack>
        )}
      </Box>

      <ImportScopeSummary
        benchmark={benchmark}
        revision={revision}
        taskSelectionMode={taskSelectionMode}
        subsetCount={effectiveSubsetCount}
        subsetLabel={activePreset?.label}
      />

      {benchmark.testOnly && (
        <Stack direction="row" spacing={1} alignItems="center">
          <Chip
            size="small"
            variant="outlined"
            label={BENCHMARK_COPY.testOnlyLabel}
          />
          <Typography sx={{ typography: "s3", color: "text.secondary" }}>
            {benchmark.rlMessage || BENCHMARK_COPY.testOnlyMessage}
          </Typography>
        </Stack>
      )}
    </Stack>
  );
}

VersionTasksStep.propTypes = {
  benchmark: PropTypes.object.isRequired,
  revision: PropTypes.string.isRequired,
  repeats: PropTypes.number.isRequired,
  taskSelectionMode: PropTypes.oneOf(["all", "subset"]).isRequired,
  subsetSizeInput: PropTypes.string.isRequired,
  selectedTaskIds: PropTypes.arrayOf(PropTypes.string).isRequired,
  isUpstreamUpdate: PropTypes.bool,
  onChange: PropTypes.func.isRequired,
  error: PropTypes.string,
};
