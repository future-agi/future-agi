import { useState } from "react";
import PropTypes from "prop-types";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  Alert,
  Button,
  DialogActions,
  DialogContent,
  DialogTitle,
  IconButton,
  ListItemIcon,
  Menu,
  MenuItem,
  Stack,
  Switch,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Typography,
} from "@mui/material";
import { enqueueSnackbar } from "notistack";
import axios, { endpoints } from "src/utils/axios";
import {
  extractErrorMessage,
  invalidateAutomationRuleDestination,
  useAnnotationQueuesList,
} from "src/api/annotation-queues/annotation-queues";
import {
  rememberRuleRun,
  ruleRunProblem,
  useRuleRunProblem,
} from "src/api/annotation-queues/rule-run-problem";
import { ClosableDialog, ConfirmDialog } from "src/components/custom-dialog";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import { RuleFilterSection } from "src/sections/annotations/queues/view/create-rule-dialog";
import RuleDestinationFields, {
  defaultDestination,
  destinationFromRule,
  destinationPayload,
  destinationReady,
} from "src/sections/annotations/queues/view/rule-destination-fields";
import {
  buildConditionsForRule,
  defaultFiltersForSource,
  getSubmittableFilters,
  ruleConditionsToFilters,
} from "src/sections/annotations/queues/utils/automation-rule-utils";
import {
  TRIGGER_FREQUENCY_OPTIONS,
  isPairwiseQueue,
} from "src/sections/annotations/queues/constants";
import { fDateTime } from "src/utils/format-time";

// AutomationRule.destination (model_hub/models/annotation_queues.py).
const DESTINATION_LABELS = {
  queue: "Annotation queue",
  dataset: "Dataset",
  webhook: "Webhook",
  add_tags: "Tags on traces",
};

const cadenceLabel = (rule) =>
  TRIGGER_FREQUENCY_OPTIONS.find(
    (option) => option.value === (rule.trigger_frequency || "manual"),
  )?.label ?? rule.trigger_frequency;

const paths = {
  list: (projectId) => endpoints.project.automationRules(projectId),
  detail: (projectId, id) => endpoints.project.automationRule(projectId, id),
  run: (projectId, id) => endpoints.project.automationRuleRun(projectId, id),
};

function RuleEditor({ projectId, rule, onCancel, onSaved }) {
  const [name, setName] = useState(rule?.name || "");
  const [sourceType, setSourceType] = useState(
    rule?.source_type || "observation_span",
  );
  const [cadence, setCadence] = useState(rule?.trigger_frequency || "hourly");
  const [scope, setScope] = useState({
    ...rule?.conditions?.scope,
    project_id: projectId,
  });
  const [filters, setFilters] = useState(
    rule
      ? ruleConditionsToFilters(rule)
      : defaultFiltersForSource("observation_span"),
  );
  const [destination, setDestination] = useState(
    rule
      ? destinationFromRule(rule)
      : { ...defaultDestination, destination: "dataset" },
  );
  const [queueId, setQueueId] = useState(rule?.queue || "");
  const [queueSearch, setQueueSearch] = useState("");
  const queues = useAnnotationQueuesList(
    { search: queueSearch, limit: 100 },
    { enabled: destination.destination === "queue" },
  );
  // A rule adds single items, which a pairwise queue does not take.
  const queueOptions = (queues.data?.results || []).filter(
    (queue) => !isPairwiseQueue(queue),
  );
  const sourceScope = { project: projectId, is_default: false };
  const noun = sourceType === "trace" ? "trace" : "span";
  const save = useMutation({
    meta: { errorHandled: true },
    mutationFn: () => {
      const toQueue = destination.destination === "queue";
      const payload = {
        name: name.trim(),
        ...destinationPayload(destination),
        // A rule made in a queue stays in that queue's list when it is edited
        // here; one that stops filling its queue leaves it.
        ...(toQueue
          ? { queue: queueId }
          : !rule || rule.destination === "queue"
            ? { queue: null }
            : {}),
        source_type: sourceType,
        trigger_frequency: cadence,
        conditions: buildConditionsForRule(
          sourceType,
          filters,
          scope,
          sourceScope,
        ),
      };
      return rule
        ? axios.patch(paths.detail(projectId, rule.id), payload)
        : axios.post(paths.list(projectId), payload);
    },
    onSuccess: onSaved,
  });
  return (
    <>
      <DialogContent>
        <Stack spacing={2} sx={{ pt: 1 }}>
          {save.isError && (
            <Alert severity="error">
              {extractErrorMessage(save.error, "Could not save rule")}
            </Alert>
          )}
          <TextField
            label="Rule name"
            size="small"
            value={name}
            onChange={(event) => setName(event.target.value)}
            required
            autoFocus
          />
          <TextField
            select
            label="Source type"
            size="small"
            value={sourceType}
            onChange={(event) => {
              setSourceType(event.target.value);
              setFilters(defaultFiltersForSource(event.target.value));
            }}
          >
            <MenuItem value="trace">Traces</MenuItem>
            <MenuItem value="observation_span">Spans</MenuItem>
          </TextField>
          <RuleDestinationFields
            value={destination}
            onChange={setDestination}
            sourceType={sourceType}
          />
          {destination.destination === "queue" && (
            <>
              <TextField
                size="small"
                label="Search queues"
                value={queueSearch}
                onChange={(event) => setQueueSearch(event.target.value)}
              />
              <TextField
                select
                label="Annotation queue"
                size="small"
                value={queueId}
                onChange={(event) => setQueueId(event.target.value)}
                required
              >
                {queueOptions.map((queue) => (
                  <MenuItem key={queue.id} value={queue.id}>
                    {queue.name}
                  </MenuItem>
                ))}
              </TextField>
              {queues.isError && (
                <Alert severity="error">
                  Could not load annotation queues.
                </Alert>
              )}
            </>
          )}
          <TextField
            select
            label="Trigger"
            size="small"
            value={cadence}
            helperText={
              cadence === "manual"
                ? "Runs only when you choose Run now."
                : `Runs ${cadence} by itself while the rule is on${rule ? "" : ", the first time within an hour of saving"}.`
            }
            onChange={(event) => setCadence(event.target.value)}
          >
            {TRIGGER_FREQUENCY_OPTIONS.map((option) => (
              <MenuItem key={option.value} value={option.value}>
                {option.label}
              </MenuItem>
            ))}
          </TextField>
          <Typography variant="m3">Conditions</Typography>
          <RuleFilterSection
            sourceType={sourceType}
            filters={filters}
            setFilters={setFilters}
            scope={scope}
            setScope={setScope}
            queue={sourceScope}
          />
          <Typography variant="s2" color="text.secondary">
            {getSubmittableFilters(filters).length === 0
              ? `Without a condition, every ${noun} of this project matches. `
              : ""}
            {`${noun[0].toUpperCase()}${noun.slice(1)}s already in the project count too. A run that finds more than 10,000 ${destination.destination === "queue" ? "" : "new "}matches adds nothing.`}
          </Typography>
        </Stack>
      </DialogContent>
      <DialogActions>
        <Button onClick={onCancel} disabled={save.isPending}>
          Cancel
        </Button>
        <Button
          variant="contained"
          onClick={() => save.mutate()}
          disabled={
            save.isPending ||
            !name.trim() ||
            !destinationReady(destination, sourceType) ||
            (destination.destination === "queue" && !queueId)
          }
        >
          {save.isPending ? "Saving…" : "Save rule"}
        </Button>
      </DialogActions>
    </>
  );
}
RuleEditor.propTypes = {
  projectId: PropTypes.string.isRequired,
  rule: PropTypes.object,
  onCancel: PropTypes.func.isRequired,
  onSaved: PropTypes.func.isRequired,
};

export default function ProjectAutomationRules({ projectId }) {
  const [open, setOpen] = useState(false);
  if (
    typeof endpoints.project?.automationRules !== "function" ||
    typeof endpoints.project?.automationRule !== "function" ||
    typeof endpoints.project?.automationRuleRun !== "function"
  ) {
    return null;
  }
  return (
    <>
      <Button
        size="small"
        color="inherit"
        onClick={() => setOpen(true)}
        sx={{ flexShrink: 0, whiteSpace: "nowrap" }}
      >
        Automation rules
      </Button>
      {open && (
        <ProjectAutomationDialog
          projectId={projectId}
          onClose={() => setOpen(false)}
        />
      )}
    </>
  );
}

function LastRunProblem({ ruleId }) {
  const problem = useRuleRunProblem(ruleId);
  if (!problem) return null;
  return (
    <Typography
      component="div"
      variant="s3"
      color={
        problem.variant === "warning" ? "status.warning.fg" : "text.secondary"
      }
    >
      {`Run now: ${problem.short}`}
    </Typography>
  );
}
LastRunProblem.propTypes = { ruleId: PropTypes.string.isRequired };

function ProjectAutomationDialog({ projectId, onClose }) {
  const [editing, setEditing] = useState(undefined);
  const [page, setPage] = useState(1);
  const [menu, setMenu] = useState(null);
  const [deleting, setDeleting] = useState(null);
  const client = useQueryClient();
  const key = ["project-automation", projectId];
  const rules = useQuery({
    queryKey: [...key, page],
    queryFn: async () =>
      (
        await axios.get(paths.list(projectId), {
          params: { page, limit: 25 },
        })
      ).data,
    meta: { errorHandled: true },
  });
  const refresh = () => client.invalidateQueries({ queryKey: key });
  const mutate = useMutation({
    meta: { errorHandled: true },
    mutationFn: ({ rule, action }) => {
      if (action === "delete")
        return axios.delete(paths.detail(projectId, rule.id));
      if (action === "run")
        return axios.post(paths.run(projectId, rule.id), {});
      return axios.patch(paths.detail(projectId, rule.id), {
        enabled: !rule.enabled,
      });
    },
    onSuccess: (response, variables) => {
      if (variables.action === "run") {
        invalidateAutomationRuleDestination(client, variables.rule);
        const added = response.data?.added ?? 0;
        const routed = `${added} ${added === 1 ? "item" : "items"} routed`;
        const problem = ruleRunProblem(response.data, variables.rule);
        rememberRuleRun(client, variables.rule.id, problem);
        if (problem)
          enqueueSnackbar(`${routed}. ${problem.message}`, {
            variant: problem.variant,
            autoHideDuration: 8000,
          });
        else enqueueSnackbar(routed, { variant: "success" });
      }
      // The last rule of a later page is gone, and that page with it.
      if (variables.action === "delete" && rows.length === 1 && page > 1)
        setPage(page - 1);
      setDeleting(null);
      refresh();
    },
    onError: (error) =>
      enqueueSnackbar(extractErrorMessage(error, "Could not update rule"), {
        variant: "error",
      }),
  });
  const rows = rules.data?.results || [];
  const close = onClose;
  const createButton = (
    <Button variant="contained" onClick={() => setEditing(null)}>
      Create rule
    </Button>
  );
  return (
    <>
      <ClosableDialog open onClose={close} fullWidth maxWidth="md">
        <DialogTitle>
          {editing !== undefined
            ? editing
              ? "Edit automation rule"
              : "Create automation rule"
            : "Automation rules"}
        </DialogTitle>
        {editing !== undefined ? (
          <RuleEditor
            projectId={projectId}
            rule={editing}
            onCancel={() => setEditing(undefined)}
            onSaved={() => {
              setEditing(undefined);
              refresh();
            }}
          />
        ) : (
          <>
            <DialogContent>
              <Typography variant="s1" color="text.secondary">
                Send matching traces or spans to a queue, dataset or webhook, or
                tag the traces. Nothing runs until you save a rule. Rules that
                are on run by themselves as often as listed; the server checks
                once an hour.
              </Typography>
              {rules.isLoading ? (
                <ContentSkeleton variant="panel" />
              ) : rules.isError ? (
                <ErrorState
                  detail="Could not load automation rules."
                  onRetry={rules.refetch}
                />
              ) : rows.length === 0 ? (
                <EmptyState
                  title="No automation rules"
                  description="Choose a filter, sample rate and destination to start routing items."
                  action={createButton}
                />
              ) : (
                <>
                  <Stack
                    direction="row"
                    justifyContent="flex-end"
                    sx={{ py: 1.5 }}
                  >
                    {createButton}
                  </Stack>
                  <Table size="small">
                    <TableHead>
                      <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
                        {[
                          "Name",
                          "Destination",
                          "Runs",
                          "Sampling",
                          "Items routed",
                          "Enabled",
                          "Actions",
                        ].map((label) => (
                          <TableCell key={label}>{label}</TableCell>
                        ))}
                      </TableRow>
                    </TableHead>
                    <TableBody>
                      {rows.map((rule) => (
                        <TableRow
                          key={rule.id}
                          hover
                          sx={{ height: ROW_HEIGHT.default }}
                        >
                          <TableCell>{rule.name}</TableCell>
                          <TableCell>
                            {DESTINATION_LABELS[rule.destination] ??
                              rule.destination}
                          </TableCell>
                          <TableCell>
                            {cadenceLabel(rule)}
                            <Typography
                              component="div"
                              variant="s3"
                              color="text.secondary"
                            >
                              {rule.last_triggered_at
                                ? `Last run ${fDateTime(rule.last_triggered_at)}`
                                : "No completed run yet"}
                            </Typography>
                            <LastRunProblem ruleId={rule.id} />
                          </TableCell>
                          <TableCell>{rule.sampling_rate ?? 100}%</TableCell>
                          <TableCell>{rule.routed_count ?? 0}</TableCell>
                          <TableCell>
                            <Switch
                              size="small"
                              checked={rule.enabled}
                              disabled={mutate.isPending}
                              inputProps={{
                                "aria-label": `Enable ${rule.name}`,
                              }}
                              onChange={() =>
                                mutate.mutate({ rule, action: "toggle" })
                              }
                            />
                          </TableCell>
                          <TableCell>
                            <IconButton
                              size="small"
                              aria-label={`Actions for ${rule.name}`}
                              onClick={(event) =>
                                setMenu({ anchor: event.currentTarget, rule })
                              }
                            >
                              <Iconify icon="solar:menu-dots-bold" width={14} />
                            </IconButton>
                          </TableCell>
                        </TableRow>
                      ))}
                    </TableBody>
                  </Table>
                </>
              )}
              {page > 1 || rules.data?.next ? (
                <Stack
                  direction="row"
                  spacing={1}
                  justifyContent="flex-end"
                  sx={{ pt: 1 }}
                >
                  <Button
                    disabled={page === 1}
                    onClick={() => setPage(page - 1)}
                  >
                    Previous
                  </Button>
                  <Button
                    disabled={!rules.data?.next}
                    onClick={() => setPage(page + 1)}
                  >
                    Next
                  </Button>
                </Stack>
              ) : null}
            </DialogContent>
            <DialogActions>
              <Button onClick={close}>Close</Button>
            </DialogActions>
          </>
        )}
      </ClosableDialog>
      <Menu
        anchorEl={menu?.anchor}
        open={Boolean(menu)}
        onClose={() => setMenu(null)}
      >
        <MenuItem
          onClick={() => {
            setEditing(menu.rule);
            setMenu(null);
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:pen-linear" width={14} />
          </ListItemIcon>
          Edit
        </MenuItem>
        <MenuItem
          disabled={mutate.isPending || !menu?.rule.enabled}
          onClick={() => {
            mutate.mutate({ rule: menu.rule, action: "run" });
            setMenu(null);
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:play-linear" width={14} />
          </ListItemIcon>
          Run now
        </MenuItem>
        <MenuItem
          onClick={() => {
            setDeleting(menu.rule);
            setMenu(null);
          }}
        >
          <ListItemIcon>
            <Iconify icon="solar:trash-bin-trash-linear" width={14} />
          </ListItemIcon>
          Delete
        </MenuItem>
      </Menu>
      <ConfirmDialog
        open={Boolean(deleting)}
        onClose={() => setDeleting(null)}
        title="Delete rule"
        content="Stop routing new items with this rule? Existing routed items are kept."
        action={
          <Button
            variant="contained"
            color="error"
            disabled={mutate.isPending}
            onClick={() => mutate.mutate({ rule: deleting, action: "delete" })}
          >
            Delete
          </Button>
        }
      />
    </>
  );
}
ProjectAutomationRules.propTypes = { projectId: PropTypes.string.isRequired };
ProjectAutomationDialog.propTypes = {
  projectId: PropTypes.string.isRequired,
  onClose: PropTypes.func.isRequired,
};
