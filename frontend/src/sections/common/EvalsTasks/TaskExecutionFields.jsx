import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import {
  Alert,
  Autocomplete,
  Box,
  ButtonBase,
  Collapse,
  createFilterOptions,
  InputAdornment,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { useController, useWatch } from "react-hook-form";
import axios, { endpoints } from "src/utils/axios";
import { useDebounce } from "src/hooks/use-debounce";
import Iconify from "src/components/iconify";
import FormTextFieldV2 from "src/components/FormTextField/FormTextFieldV2";
import { hasRuleValue, hasText } from "./task_execution";

export { executionPayload } from "./task_execution";

// What the weekly spend limit does to a task now, from the task's detail read.
// Null while it holds nothing back.
// eslint-disable-next-line react-refresh/only-export-components
export const spendNoticeText = (task) => {
  const reached = Boolean(task?.spend_limit_reached);
  const held = Boolean(task?.spend_limit_holds_rows);
  if (!reached && !held) return null;
  const why =
    task.spend_limit_reason === "spend_unknown"
      ? "This week's spend could not be confirmed, so new evaluations are on hold."
      : reached
        ? "Weekly spend limit reached: new evaluations are on hold."
        : "The weekly spend limit held rows back.";
  // An unknown charge holds rows back whatever the amount is, so only no limit
  // or a new week lets them go on.
  const remedy =
    task.spend_limit_reason === "spend_unknown" ? "Remove" : "Raise";
  // A continuous task goes on by itself; a finished pass over past rows does
  // not, so it is paused until someone resumes it.
  if (task.run_type === "continuous")
    return reached
      ? `${why} They go on after Monday 00:00 UTC, or once you ${remedy.toLowerCase()} the limit.`
      : null;
  if (!held) return `${why} The limit resets Monday 00:00 UTC.`;
  const status = String(task.status || "").toLowerCase();
  if (status === "pending" || status === "running")
    return reached
      ? `${why} The task pauses when the other rows are done.`
      : null;
  const next = status === "paused" ? "resume" : "re-run";
  return reached
    ? `${why} ${remedy} the limit, or wait until Monday 00:00 UTC, then ${next} the task for the remaining rows.`
    : `${why} There is room again: ${next} the task for the remaining rows.`;
};

export function SpendNotice({ task, sx }) {
  const text = spendNoticeText(task);
  if (!text) return null;
  return (
    <Alert severity="warning" role="status" sx={sx}>
      {text}
    </Alert>
  );
}
SpendNotice.propTypes = { task: PropTypes.object, sx: PropTypes.object };

// Digits and one decimal point, up to the six places the server keeps.
const LIMIT_TEXT = /^\d*\.?\d{0,6}$/;

const OPERATORS = [
  { value: "gt", label: "above" },
  { value: "lt", label: "below" },
  { value: "eq", label: "equal to" },
  { value: "fail", label: "a fail" },
];
const OPERATOR_OPTIONS = (
  <>
    <option value="">choose…</option>
    {OPERATORS.map(({ value, label }) => (
      <option key={value} value={value}>
        {label}
      </option>
    ))}
  </>
);

const conditionSummary = (taskName, evaluationName, operator, value) => {
  const comparison = OPERATORS.find((option) => option.value === operator);
  if (!taskName || !evaluationName || !comparison)
    return "Choose a task, its evaluation, and a condition to decide when this task runs.";
  const lead = `Only run when ${taskName}'s ${evaluationName} is ${comparison.label}`;
  if (operator === "fail") return `${lead}.`;
  if (!hasText(value))
    return "Enter a value to finish setting this run condition.";
  return `${lead} ${String(value).trim()}.`;
};

// Loads picker data once the block is open. A failed or unexpected answer
// leaves an empty list; the saved ID is kept either way.
function useLoaded(load, args) {
  const key = args ? JSON.stringify(args) : "";
  const [state, setState] = useState({ key: null });
  useEffect(() => {
    if (!key) return undefined;
    let current = true;
    setState({ key, loading: true });
    load(...JSON.parse(key)).then(
      (data) => current && setState({ key, data }),
      () => current && setState({ key, failed: true }),
    );
    return () => {
      current = false;
    };
    // `load` is a module-level function; `key` holds its arguments.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  return state.key === key ? state : { loading: Boolean(key) };
}

// A voice call is evaluated on its conversation span, so its result can decide
// for a span task and the other way round.
const rowsOf = (rowType) => (rowType === "voiceCalls" ? "spans" : rowType);

// The same page size the task list sends; typing a name searches the rest.
// Only tasks over the same kind of rows, and never the task itself: the server
// takes no other.
const loadProjectTasks = async (project, name, rowType, ownTaskId) => {
  const response = await axios.get(endpoints.project.getEvalTaskList(), {
    params: {
      project_id: project,
      page_number: 0,
      page_size: 25,
      ...(name ? { name } : {}),
    },
  });
  const table = response?.data?.result?.table;
  return (Array.isArray(table) ? table : [])
    .filter(
      (task) =>
        task &&
        typeof task.id === "string" &&
        task.id !== ownTaskId &&
        (!task.row_type || rowsOf(task.row_type) === rowsOf(rowType)),
    )
    .map((task) => ({ id: task.id, label: task.name || "Untitled task" }));
};

// One read gives the chosen task's own name and its evaluations.
const loadUpstreamTask = async (taskId) => {
  const response = await axios.get(
    endpoints.project.getEvalTaskDetails(taskId),
  );
  const result = response?.data?.result;
  if (!result || typeof result !== "object") throw new Error("No task");
  const evals = result.evals_applied;
  return {
    name: typeof result.name === "string" ? result.name : "",
    items: (Array.isArray(evals) ? evals : [])
      .filter((item) => item && typeof item.id === "string")
      .map((item) => ({
        id: item.id,
        label: item.name || "Untitled evaluation",
      })),
  };
};

const filterByName = createFilterOptions();

// A picker that stores an ID and shows names only.
function IdPicker({
  controller,
  label,
  placeholder,
  helperText,
  items,
  loading,
  savedLabel,
  noOptionsText,
  disabled,
  onPicked,
  onSearch,
}) {
  const { field, fieldState } = controller;
  const value = field.value || "";
  const listed = items.find((option) => option.id === value);
  // A saved ID outside the loaded list keeps its place under a plain label.
  const saved = value && !listed ? { id: value, label: savedLabel } : null;
  return (
    <Autocomplete
      fullWidth
      size="small"
      disabled={disabled}
      options={saved ? [saved, ...items] : items}
      filterOptions={(all, state) =>
        filterByName(
          all.filter((option) => option !== saved),
          state,
        )
      }
      value={listed || saved}
      loading={Boolean(loading)}
      isOptionEqualToValue={(option, current) => option.id === current.id}
      getOptionLabel={(option) => option.label}
      noOptionsText={noOptionsText}
      onBlur={field.onBlur}
      // Only typed text searches. A pick, blur or clear resets the list, so
      // a search left behind does not hide the other tasks next time.
      onInputChange={(_, text, reason) => {
        onSearch?.(reason === "input" ? text.trim() : "");
      }}
      onChange={(_, option) => {
        const next = option?.id || "";
        field.onChange(next);
        if (next !== value) onPicked?.();
      }}
      renderInput={(params) => (
        <TextField
          {...params}
          name={field.name}
          inputRef={field.ref}
          label={label}
          placeholder={placeholder}
          InputLabelProps={{ ...params.InputLabelProps, shrink: true }}
          error={Boolean(fieldState.error)}
          helperText={fieldState.error?.message || helperText}
        />
      )}
    />
  );
}
IdPicker.propTypes = {
  controller: PropTypes.object.isRequired,
  label: PropTypes.string.isRequired,
  placeholder: PropTypes.string.isRequired,
  helperText: PropTypes.string,
  items: PropTypes.array.isRequired,
  loading: PropTypes.bool,
  savedLabel: PropTypes.string.isRequired,
  noOptionsText: PropTypes.string.isRequired,
  disabled: PropTypes.bool,
  onPicked: PropTypes.func,
  onSearch: PropTypes.func,
};

function RunConditionFields({ control, rowType, disabled }) {
  const rule = useWatch({ control, name: "run_condition" });
  const project = useWatch({ control, name: "project" });
  // The task being edited, which cannot wait for itself.
  const ownTaskId = useWatch({ control, name: "samplingTaskId" }) || null;
  const runType = useWatch({ control, name: "runType" });
  const taskController = useController({
    control,
    name: "run_condition.task_id",
    defaultValue: "",
  });
  const evalController = useController({
    control,
    name: "run_condition.eval_config_id",
    defaultValue: "",
  });
  // Closed until the person opens it, unless the task already has a condition.
  const [userOpen, setUserOpen] = useState(null);
  const open = userOpen ?? Boolean(hasRuleValue(rule));
  const upstreamTaskId = taskController.field.value || "";
  const [taskSearch, setTaskSearch] = useState("");
  const debouncedTaskSearch = useDebounce(taskSearch, 300);
  const tasks = useLoaded(
    loadProjectTasks,
    open && project && typeof project === "string"
      ? [project, debouncedTaskSearch, rowType, ownTaskId]
      : null,
  );
  const upstream = useLoaded(
    loadUpstreamTask,
    open && upstreamTaskId ? [upstreamTaskId] : null,
  );
  const taskName =
    tasks.data?.find((option) => option.id === upstreamTaskId)?.label ||
    upstream.data?.name;
  const evaluationName = upstream.data?.items.find(
    (option) => option.id === evalController.field.value,
  )?.label;
  const summary = conditionSummary(
    taskName,
    evaluationName,
    rule?.operator,
    rule?.value,
  );
  const upstreamLabel = (fallback) =>
    upstream.loading ? "Loading…" : upstream.failed ? fallback : null;
  const field = (name, label, props = {}) => (
    <FormTextFieldV2
      fieldName={name}
      control={control}
      defaultValue=""
      label={label}
      size="small"
      fullWidth
      disabled={disabled}
      {...props}
    />
  );
  return (
    <>
      <ButtonBase
        onClick={() => setUserOpen(!open)}
        aria-expanded={open}
        aria-controls="run-only-when-fields"
        sx={{
          justifyContent: "flex-start",
          gap: 0.5,
          textAlign: "left",
          borderRadius: 0.5,
        }}
      >
        <Iconify
          icon={
            open
              ? "solar:alt-arrow-down-linear"
              : "solar:alt-arrow-right-linear"
          }
          width={14}
        />
        <Typography variant="m3">Run condition</Typography>
        <Typography variant="s3" color="text.secondary">
          (optional)
        </Typography>
      </ButtonBase>
      <Collapse in={open} id="run-only-when-fields">
        <Box role="group" aria-label="Only run when this condition holds">
          <Typography
            component="p"
            variant="s1"
            sx={{ mb: 1.5, overflowWrap: "anywhere" }}
          >
            {summary}
          </Typography>
          <Box
            data-stacks-below="sm"
            sx={{
              display: "flex",
              flexDirection: { xs: "column", sm: "row" },
              flexWrap: { sm: "wrap" },
              alignItems: { xs: "stretch", sm: "flex-start" },
              columnGap: 1,
              rowGap: 1.5,
              "& > .sentence-field": {
                flex: { sm: "1 1 130px" },
                minWidth: 0,
              },
              "& > .sentence-field.sentence-condition": {
                flex: { sm: "1 1 110px" },
              },
              "& > .sentence-field.sentence-value": {
                flex: { sm: "1 1 100px" },
              },
            }}
          >
            <Box className="sentence-field">
              <IdPicker
                controller={taskController}
                label="Task"
                placeholder="Pick a task"
                helperText="The task whose result decides whether this one runs."
                items={tasks.data || []}
                loading={Boolean(tasks.loading)}
                savedLabel={
                  upstreamLabel("Saved task (not found in this project)") ||
                  upstream.data?.name ||
                  "Untitled task"
                }
                onSearch={setTaskSearch}
                noOptionsText={
                  !project
                    ? "Choose a project first"
                    : tasks.failed
                      ? "Tasks could not be loaded. Close and open this section to try again."
                      : debouncedTaskSearch
                        ? "No tasks match that name"
                        : "No other tasks in this project"
                }
                disabled={disabled}
                // A different task has its own evaluations.
                onPicked={() => evalController.field.onChange("")}
              />
            </Box>
            <Box className="sentence-field">
              <IdPicker
                controller={evalController}
                label="Evaluation"
                placeholder={
                  upstreamTaskId ? "Pick an evaluation" : "Pick a task first"
                }
                helperText="The evaluation on that task to check."
                items={upstream.data?.items || []}
                loading={Boolean(upstream.loading)}
                savedLabel={
                  upstreamLabel("Saved evaluation") ||
                  "Saved evaluation (not found on that task)"
                }
                noOptionsText={
                  upstream.failed
                    ? "Evaluations could not be loaded. Close and open this section to try again."
                    : upstreamTaskId
                      ? "That task has no evaluations"
                      : "Choose a task first"
                }
                disabled={disabled}
              />
            </Box>
            <Box className="sentence-field sentence-condition">
              {field("run_condition.operator", "Condition", {
                select: true,
                SelectProps: { native: true },
                InputLabelProps: { shrink: true },
                helperText:
                  rule?.operator === "fail"
                    ? "Run when the evaluation returns false."
                    : "How to compare that result with the value below.",
                children: OPERATOR_OPTIONS,
              })}
            </Box>
            {rule?.operator !== "fail" && (
              <Box className="sentence-field sentence-value">
                {field("run_condition.value", "Value", {
                  placeholder: "e.g. 0.8",
                  helperText: "What the result is compared with.",
                  InputLabelProps: { shrink: true },
                  InputProps: {
                    endAdornment: (
                      <Tooltip title="A number, true or false, or text. To match a number as text, put it in quotes. For a Pass result, choose equal to with value true.">
                        <span style={{ display: "inline-flex" }}>
                          <Iconify
                            icon="solar:info-circle-linear"
                            width={14}
                            aria-label="More about this value"
                          />
                        </span>
                      </Tooltip>
                    ),
                  },
                })}
              </Box>
            )}
          </Box>
        </Box>
        <Typography
          variant="s2"
          color="text.secondary"
          sx={{ display: "block", pt: 1 }}
        >
          Leave Task empty to run on every row.
          {ownTaskId &&
            (runType === "continuous"
              ? " A change applies to rows that arrive from now on."
              : " Rows left out earlier are checked again on every run.")}
        </Typography>
      </Collapse>
    </>
  );
}
RunConditionFields.propTypes = {
  control: PropTypes.object.isRequired,
  rowType: PropTypes.string.isRequired,
  disabled: PropTypes.bool,
};

export default function TaskExecutionFields({ control, disabled = false }) {
  const rowType = useWatch({ control, name: "rowType" }) || "spans";
  const limit = useController({
    control,
    name: "weekly_spend_limit_usd",
    // Null is "never set", which a save leaves out; "" is a cleared limit.
    defaultValue: null,
  });
  return (
    <Box
      data-run-only-when
      sx={{ pt: 2, pb: 1, display: "flex", flexDirection: "column", gap: 2 }}
    >
      {rowType === "sessions" ? (
        <Typography variant="s2" color="text.secondary">
          A run condition can be set on tasks that evaluate spans, traces or
          voice calls, not on session tasks.
        </Typography>
      ) : (
        <RunConditionFields
          control={control}
          rowType={rowType}
          disabled={disabled}
        />
      )}
      {/* The form keeps the amount as typed: a number would lose the point of
          "12.5" while it is being typed and turn it into 125. */}
      <TextField
        name={limit.field.name}
        inputRef={limit.field.ref}
        value={limit.field.value ?? ""}
        onBlur={limit.field.onBlur}
        onChange={(event) => {
          const text = event.target.value.replace(/[\s,$]/g, "");
          if (LIMIT_TEXT.test(text)) limit.field.onChange(text);
        }}
        label="Weekly spend limit"
        size="small"
        fullWidth
        disabled={disabled}
        type="text"
        placeholder="No limit"
        inputProps={{ inputMode: "decimal", style: { textAlign: "left" } }}
        InputLabelProps={{ shrink: true }}
        InputProps={{
          startAdornment: <InputAdornment position="start">$</InputAdornment>,
          endAdornment: (
            <InputAdornment position="end">per week</InputAdornment>
          ),
        }}
        error={Boolean(limit.fieldState.error)}
        helperText={
          limit.fieldState.error?.message ||
          "New evaluation runs stop once recorded spend reaches this weekly limit. Runs already in progress finish and can take spend past it. Blank means no limit. Resets Monday 00:00 UTC."
        }
      />
    </Box>
  );
}
TaskExecutionFields.propTypes = {
  control: PropTypes.object.isRequired,
  disabled: PropTypes.bool,
};
