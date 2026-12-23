import PropTypes from "prop-types";
import { useRef, useState } from "react";
import {
  Box,
  Button,
  ButtonBase,
  IconButton,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import { useSnackbar } from "notistack";
import Iconify from "src/components/iconify";
import { ConfirmDialog } from "src/components/custom-dialog";
import SideDrawer from "../../components/SideDrawer";
import { normaliseSubTasks } from "./scenarioEditor.constants";
import { personaSubline } from "./personaLabels";
import { SCENARIO_SHAPE } from "./scenarios.shapes";
import { ACTORS_COPY } from "../actors/actors.constants";
import { LifecycleHeaderLine, LifecycleSection } from "./ScenarioLifecycle";
import ArchiveScenarioButton from "./ArchiveScenarioButton";
import SurfaceTaskChips from "./SurfaceTaskChips";
import ValidateScenariosButton from "./ValidateScenariosButton";
import ScenarioRowMenu from "./ScenarioRowMenu";
import StatusBadge from "src/components/status-badge/StatusBadge";
import MustPassButton from "./MustPassButton";
import ScenarioDrawerSummary from "./ScenarioDrawerSummary";
import ScenarioTagCell from "./ScenarioTagCell";
import TrialsByRunPanel from "./TrialsByRunPanel";
import BulkSuitePopover from "./BulkSuitePopover";
import SuiteChip from "./SuiteChip";
import { TagChip } from "src/components/tag-picker";
import { useNamedSuites } from "src/api/simulate-environments/namedSuites";
import {
  RECENT_RUN_OUTCOME,
  useScenarioRuns,
} from "src/api/simulate-environments/scenarioHistory";
import {
  DRAFT_CHANGE_KIND,
  VALIDATION_RESPONSE_STATE,
} from "src/api/simulate-environments/scenarios";
import {
  useAmendScenarios,
  useValidateScenarios,
} from "src/api/simulate-environments/scenariosHooks";
import { QUALITY_REVIEW_BADGE_MAP } from "src/api/simulate-environments/scenarioQualityReview";
import { LIFECYCLE_COPY, isArchived } from "./scenarios.constants";
import { isProvable } from "./lifecycleView";
import {
  TEST_CONDITIONS_COPY,
  testConditionRoute,
} from "./testConditions.constants";
import {
  getScenarioMaterialization,
  getScenarioMedia,
  isHeldOutTestSplit,
} from "./scenarioMaterialization";
import {
  HeldOutSplitBanner,
  ScenarioMaterializationCard,
  ScenarioMediaPreview,
} from "./ScenarioMediaPreview";

const VAL_SX = { typography: "s1", color: "text.primary", maxWidth: 760 };
const SECTION_HEAD = {
  typography: "s1",
  fontWeight: "fontWeightSemiBold",
  color: "text.secondary",
  mb: 1,
};
const SHEET_BOX_SX = {
  border: "1px solid",
  borderColor: "divider",
  borderRadius: "8px",
  "& > .sr + .sr": {
    borderTop: "1px solid",
    borderColor: "divider",
  },
};

function initialsOf(name) {
  const parts = String(name || "")
    .trim()
    .split(/\s+/)
    .filter(Boolean);
  if (!parts.length) return "?";
  if (parts.length === 1) return parts[0].slice(0, 2).toUpperCase();
  return `${parts[0][0]}${parts[1][0]}`.toUpperCase();
}

function ConnectedDrawerMoreMenu({
  isBenchmark = false,
  envId,
  row,
  onLifecycleChange,
  onRemove,
  onClose,
}) {
  const { enqueueSnackbar } = useSnackbar();
  const triggerRef = useRef(null);
  const [confirmRemove, setConfirmRemove] = useState(false);
  const validateMutation = useValidateScenarios(envId);
  const amendMutation = useAmendScenarios(envId);

  const handleValidateClick = async () => {
    if (!row.scenarioKey) return;
    try {
      const response = await validateMutation.mutateAsync({
        keys: [row.scenarioKey],
      });
      if (response?.state === VALIDATION_RESPONSE_STATE.READY) {
        enqueueSnackbar(LIFECYCLE_COPY.validate.nothing, { variant: "info" });
      } else if (response?.state === VALIDATION_RESPONSE_STATE.UNAVAILABLE) {
        enqueueSnackbar(LIFECYCLE_COPY.validate.unavailable, {
          variant: "warning",
        });
      } else {
        enqueueSnackbar(LIFECYCLE_COPY.validate.progress(1), {
          variant: "success",
        });
      }
    } catch {
      enqueueSnackbar(LIFECYCLE_COPY.validate.startFailed, {
        variant: "error",
      });
    }
  };

  const handleRemoveClick = () => {
    if (onRemove) {
      onRemove(row.id);
      return;
    }
    setConfirmRemove(true);
  };

  const handleConfirmRemove = async () => {
    if (!row.name || amendMutation.isPending) return;
    try {
      const data = await amendMutation.mutateAsync({
        rework: true,
        changes: [{ op: "drop", scenarios: [row.name] }],
      });
      const refused = (data?.receipts || []).find(
        (receipt) => receipt.outcome === "refused",
      );
      if (refused) {
        enqueueSnackbar(refused.why || "Couldn't delete. Try again", {
          variant: "error",
        });
        return;
      }
      setConfirmRemove(false);
      enqueueSnackbar("Deleted 1 scenario", { variant: "success" });
      onClose?.();
    } catch {
      enqueueSnackbar("Couldn't delete. Try again", { variant: "error" });
    }
  };

  // Benchmark tasks are graded by the benchmark, so they are never proved here.
  const canValidate = Boolean(
    !isBenchmark &&
      row.lifecycle &&
      row.scenarioKey &&
      isProvable(row.lifecycle),
  );

  return (
    <>
      <ArchiveScenarioButton
        envId={envId}
        row={row}
        onChanged={onLifecycleChange}
      >
        {({ canArchive, triggerArchiveOrRestore }) => (
          <Box
            component="span"
            ref={triggerRef}
            sx={{ display: "inline-flex" }}
          >
            <ScenarioRowMenu
              row={row}
              onArchive={
                canArchive
                  ? () => triggerArchiveOrRestore(triggerRef.current)
                  : undefined
              }
              onValidate={canValidate ? handleValidateClick : undefined}
              onRemove={row.name || onRemove ? handleRemoveClick : undefined}
            />
          </Box>
        )}
      </ArchiveScenarioButton>
      <ConfirmDialog
        open={confirmRemove}
        onClose={() => setConfirmRemove(false)}
        title="Delete scenario?"
        content="This scenario will be permanently removed. This can't be undone."
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            disabled={amendMutation.isPending}
            onClick={handleConfirmRemove}
          >
            Delete
          </Button>
        }
      />
    </>
  );
}
ConnectedDrawerMoreMenu.propTypes = {
  isBenchmark: PropTypes.bool,
  envId: PropTypes.string.isRequired,
  row: SCENARIO_SHAPE.isRequired,
  onLifecycleChange: PropTypes.func,
  onRemove: PropTypes.func,
  onClose: PropTypes.func,
};

export default function ScenarioDrawer({
  envId,
  worldSurface = null,
  isBenchmark = false,
  row,
  onClose,
  onEdit,
  onRemove,
  onToggleMustPass,
  mustPassDisabled = false,
  locked = false,
  versioned = false,
  testConditions = false,
  onLifecycleChange,
}) {
  const qualityBadge =
    row?.qualityReview && QUALITY_REVIEW_BADGE_MAP[row.qualityReview.status]
      ? QUALITY_REVIEW_BADGE_MAP[row.qualityReview.status]
      : null;
  // Benchmark tasks carry no proof lifecycle of their own: the summary says
  // they are graded by the benchmark, so the header shows no proof state.
  const showLifecycle = Boolean(row?.lifecycle && !isBenchmark);
  const isTestSplit = isHeldOutTestSplit(row);
  const showHeaderRow2 = Boolean(
    row &&
      (showLifecycle ||
        (!locked && onToggleMustPass) ||
        qualityBadge ||
        isTestSplit),
  );

  return (
    <SideDrawer open={!!row} onClose={onClose} width={640} hideClose>
      {row && (
        <Stack sx={{ height: "100%" }}>
          <Box
            sx={{
              pt: 2,
              pb: 1.5,
              px: 2.5,
              borderBottom: "1px solid",
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            <Stack direction="row" alignItems="center" spacing={0.5}>
              <Typography
                noWrap
                title={row.name || row.title || ""}
                sx={{
                  typography: "m1",
                  fontWeight: "fontWeightSemiBold",
                  color: "text.primary",
                  flex: 1,
                  minWidth: 0,
                }}
              >
                {row.name || row.title}
              </Typography>
              {!locked && onEdit && (
                <Tooltip arrow title="Edit scenario">
                  <IconButton
                    size="small"
                    aria-label="Edit scenario"
                    onClick={() => onEdit(row)}
                    sx={{ color: "text.secondary" }}
                  >
                    <Iconify icon="solar:pen-new-square-linear" width={16} />
                  </IconButton>
                </Tooltip>
              )}
              {!locked && envId ? (
                <ConnectedDrawerMoreMenu
                  isBenchmark={isBenchmark}
                  envId={envId}
                  row={row}
                  onLifecycleChange={onLifecycleChange}
                  onRemove={onRemove}
                  onClose={onClose}
                />
              ) : (
                !locked &&
                onRemove && <ScenarioRowMenu row={row} onRemove={onRemove} />
              )}
              <IconButton
                size="small"
                aria-label="Close"
                onClick={onClose}
                sx={{ color: "text.secondary" }}
              >
                <Iconify icon="solar:close-linear" width={16} />
              </IconButton>
            </Stack>

            {showHeaderRow2 && (
              <Stack
                direction="row"
                alignItems="center"
                flexWrap="wrap"
                columnGap={1}
                rowGap={0.5}
                sx={{ mt: 1 }}
              >
                {showLifecycle && <LifecycleHeaderLine row={row} />}
                {!locked && onToggleMustPass && (
                  <MustPassButton
                    variant="pill"
                    active={Boolean(row.critical)}
                    failing={Boolean(
                      row.critical &&
                        row.recentRuns?.[0]?.outcome ===
                          RECENT_RUN_OUTCOME.FAILED,
                    )}
                    scenarioName={row.name || row.title}
                    disabled={isArchived(row) || mustPassDisabled}
                    onToggle={() => onToggleMustPass(row)}
                  />
                )}
                {qualityBadge && (
                  <StatusBadge
                    status={row.qualityReview.status}
                    role={qualityBadge.role}
                    label={qualityBadge.label}
                    size="sm"
                    dot={false}
                  />
                )}
                {isTestSplit && (
                  <StatusBadge
                    status="held_out"
                    role="warning"
                    label="Held out"
                    size="sm"
                    dot={false}
                  />
                )}
              </Stack>
            )}
          </Box>

          <Box sx={{ flex: 1, overflow: "auto" }}>
            <ScenarioSheet
              envId={envId}
              worldSurface={worldSurface}
              isBenchmark={isBenchmark}
              row={row}
              testConditions={testConditions}
              locked={locked}
              versioned={versioned}
            />
          </Box>
        </Stack>
      )}
    </SideDrawer>
  );
}

ScenarioDrawer.propTypes = {
  envId: PropTypes.string,
  worldSurface: PropTypes.object,
  isBenchmark: PropTypes.bool,
  row: SCENARIO_SHAPE,
  onClose: PropTypes.func.isRequired,
  onEdit: PropTypes.func,
  onRemove: PropTypes.func,
  locked: PropTypes.bool,
  versioned: PropTypes.bool,
  // Whether the server takes test conditions; without them a scenario that has none shows no row for them.
  testConditions: PropTypes.bool,
  onToggleMustPass: PropTypes.func,
  mustPassDisabled: PropTypes.bool,
  // Gets the scenario's new lifecycle after an archive or restore, so the open drawer shows it.
  onLifecycleChange: PropTypes.func,
};

function ConnectedTrialsByRun({ envId, scenarioKey }) {
  const runsQuery = useScenarioRuns(envId, scenarioKey, {
    enabled: Boolean(envId && scenarioKey),
  });
  const trialRuns = runsQuery.data?.runs ?? [];
  if (!runsQuery.isLoading && !runsQuery.isError && trialRuns.length === 0) {
    return null;
  }
  return (
    <TrialsByRunPanel
      runs={trialRuns}
      isLoading={runsQuery.isLoading}
      isError={runsQuery.isError}
      truncated={Boolean(runsQuery.data?.truncated)}
      onRetry={() => void runsQuery.refetch()}
    />
  );
}

function ConnectedScenarioSuiteAction({ envId, scenarioKey }) {
  const [anchorElement, setAnchorElement] = useState(null);
  const suitesQuery = useNamedSuites(envId, {
    enabled: Boolean(envId && anchorElement),
  });
  return (
    <>
      <ButtonBase
        type="button"
        aria-label="Add to suite"
        onClick={(event) => setAnchorElement(event.currentTarget)}
        sx={{
          alignSelf: "flex-start",
          minWidth: 240,
          height: 36,
          px: 1.5,
          borderRadius: "6px",
          border: "1px solid",
          borderColor: "border.default",
          bgcolor: "background.paper",
          justifyContent: "flex-start",
          typography: "s1",
          color: "text.tertiary",
          "&:hover": {
            borderColor: "border.strong",
            color: "text.secondary",
          },
          "&:focus-visible": {
            borderColor: "border.focus",
            outline: "none",
          },
        }}
      >
        Add to suite…
      </ButtonBase>
      <BulkSuitePopover
        envId={envId}
        anchorEl={anchorElement}
        suites={suitesQuery.data ?? []}
        loading={suitesQuery.isLoading}
        count={1}
        resolveKeys={async () => [scenarioKey]}
        onClose={() => setAnchorElement(null)}
      />
    </>
  );
}
ConnectedScenarioSuiteAction.propTypes = {
  envId: PropTypes.string.isRequired,
  scenarioKey: PropTypes.string.isRequired,
};
ConnectedTrialsByRun.propTypes = {
  envId: PropTypes.string.isRequired,
  scenarioKey: PropTypes.string.isRequired,
};

function SheetCard({ title, children }) {
  return (
    <Box>
      <Typography sx={SECTION_HEAD}>{title}</Typography>
      <Box sx={SHEET_BOX_SX}>{children}</Box>
    </Box>
  );
}
SheetCard.propTypes = {
  title: PropTypes.string.isRequired,
  children: PropTypes.node,
};

function ScenarioSheet({
  envId,
  worldSurface = null,
  isBenchmark = false,
  row,
  testConditions = false,
  locked = false,
  versioned = false,
}) {
  const persona = row.persona?.name ? row.persona : null;
  const goals = normaliseSubTasks(row.subTasks);
  const problem = row.doorProblem;
  const problemLine = (code) =>
    problem?.code === code && (
      <Typography className="sd-val" sx={{ color: "warning.main" }}>
        {problem.message}
      </Typography>
    );
  // The same fields the table's Situation and Ideal outcome cells read.
  const situation = row.situation || row.task;
  const idealOutcome = row.outcome || row.expected;
  const instructionRows = [
    (row.surfaceTask || worldSurface) && (
      <Row key="surface_task" label="Surface task">
        <SurfaceTaskChips
          surfaceTask={row.surfaceTask}
          worldSurface={worldSurface}
        />
      </Row>
    ),
    persona && (
      <Row key="caller" label="Caller">
        <Stack direction="row" alignItems="center" spacing={1}>
          <Box
            component="span"
            aria-hidden="true"
            sx={{
              width: 20,
              height: 20,
              borderRadius: "50%",
              flexShrink: 0,
              display: "inline-flex",
              alignItems: "center",
              justifyContent: "center",
              bgcolor: "action.hover",
              border: "1px solid",
              borderColor: "divider",
              typography: "s3",
              fontWeight: "fontWeightSemiBold",
              color: "text.secondary",
            }}
          >
            {initialsOf(persona.name)}
          </Box>
          <Typography className="sd-val">
            <Box
              component="span"
              sx={{ color: "text.primary", fontWeight: "fontWeightSemiBold" }}
            >
              {persona.name}
            </Box>
            {personaSubline(persona) ? (
              <Box component="span" sx={{ color: "text.secondary" }}>
                {` · ${personaSubline(persona)}`}
              </Box>
            ) : null}
          </Typography>
        </Stack>
      </Row>
    ),
    row.callActors?.length > 0 && (
      <Row key="actors" label="Actors">
        <Stack spacing={1.25} sx={{ maxWidth: 760 }}>
          {row.callActors.map((one) => (
            <Box key={one.id}>
              <Typography className="sd-val">
                <Box
                  component="span"
                  sx={{ color: "text.primary", fontWeight: 600 }}
                >
                  {one.name}
                </Box>
                {one.role ? ` · ${one.role}` : ""}
                {` · ${one.when_label}`}
              </Typography>
              {one.timeout_label && (
                <Typography className="sd-val" sx={{ color: "text.secondary" }}>
                  {one.timeout_label}
                </Typography>
              )}
              {one.instruction && (
                <Typography
                  className="sd-val"
                  sx={{ color: "text.secondary", whiteSpace: "pre-line" }}
                >
                  {one.instruction}
                </Typography>
              )}
              {(one.actions || []).map((step, index) => (
                <Typography
                  key={`${step.action}-${index}`}
                  className="sd-val"
                  sx={{ color: "text.secondary" }}
                >
                  {ACTORS_COPY.scenarioActions.takes(
                    step.action,
                    step.when_label,
                  )}
                </Typography>
              ))}
            </Box>
          ))}
          {problemLine("actor_no_door")}
        </Stack>
      </Row>
    ),
    situation && (
      <Row key="situation" label="Brief">
        <Typography className="sd-val" sx={{ whiteSpace: "pre-line" }}>
          {situation}
        </Typography>
      </Row>
    ),
  ].filter(Boolean);

  const showTestConditions = Boolean(testConditions || row.faults?.length > 0);

  const markedRows = [
    idealOutcome && (
      <Row key="outcome" label="Passes when">
        <Typography
          className="sd-val"
          sx={{ fontWeight: "fontWeightMedium", whiteSpace: "pre-line" }}
        >
          {idealOutcome}
        </Typography>
      </Row>
    ),
    goals.length > 0 && (
      <Row key="goals" label="Sub-goals">
        <Stack spacing={1} sx={{ maxWidth: 760 }}>
          {goals.map((goal, index) => (
            <Stack
              key={goal.id}
              direction="row"
              spacing={1}
              alignItems="flex-start"
            >
              <Typography
                sx={{
                  typography: "s1",
                  color: "text.disabled",
                  width: 14,
                  flexShrink: 0,
                  fontVariantNumeric: "tabular-nums",
                }}
              >
                {`${index + 1}.`}
              </Typography>
              <Typography className="sd-val" sx={{ flex: 1, minWidth: 0 }}>
                {goal.label}
              </Typography>
            </Stack>
          ))}
        </Stack>
      </Row>
    ),
    row.sourceCitations?.length > 0 && (
      <Row key="sources" label="Sources">
        <Stack>
          {row.sourceCitations.map(({ filename, page, row: sourceRow }) => (
            <Typography
              key={JSON.stringify([filename, page, sourceRow])}
              className="sd-val"
            >
              {[
                filename,
                page && `Page ${page}`,
                sourceRow && `Row ${sourceRow}`,
              ]
                .filter(Boolean)
                .join(" · ")}
            </Typography>
          ))}
        </Stack>
      </Row>
    ),
  ].filter(Boolean);

  const media = getScenarioMedia(row);
  const hasMedia = Boolean(media.url && media.kind);
  const isTestSplit = isHeldOutTestSplit(row);
  const materializationSpec = getScenarioMaterialization(row);

  const hasSheetContent =
    instructionRows.length > 0 || showTestConditions || markedRows.length > 0;

  const showSummary = Boolean(
    row.lifecycle ||
      goals.length > 0 ||
      row.tags?.length > 0 ||
      row.suite ||
      row.draftChange ||
      row.recentRuns?.length > 0,
  );
  const showTagsAndSuites = Boolean(
    (envId && row.scenarioKey) ||
      row.tags?.length > 0 ||
      row.namedSuites?.length > 0 ||
      row.suite,
  );
  const canValidateInBody = Boolean(
    !isBenchmark &&
      !locked &&
      envId &&
      row.scenarioKey &&
      row.lifecycle &&
      isProvable(row.lifecycle),
  );

  if (
    !hasSheetContent &&
    !row.lifecycle &&
    !showTagsAndSuites &&
    !hasMedia &&
    !isTestSplit &&
    !materializationSpec
  ) {
    return null;
  }

  return (
    <Stack spacing={2.5} sx={{ px: 2.5, py: 2.25, "& .sd-val": VAL_SX }}>
      {showSummary && <ScenarioDrawerSummary row={row} isBenchmark={isBenchmark} />}
      {isTestSplit && <HeldOutSplitBanner />}
      {hasMedia && (
        <ScenarioMediaPreview
          url={media.url}
          kind={media.kind}
          title={row.name || row.title}
        />
      )}
      {materializationSpec && (
        <ScenarioMaterializationCard
          materializationSpec={materializationSpec}
          heldOut={isTestSplit}
          split={row?.split}
        />
      )}
      {envId && row.scenarioKey && (
        <ConnectedTrialsByRun envId={envId} scenarioKey={row.scenarioKey} />
      )}

      {hasSheetContent && (
        <Stack spacing={2.5} data-testid="scenario-sheet">
          {instructionRows.length > 0 && (
            <SheetCard title="Hidden · the simulated customer's instruction">
              {instructionRows}
            </SheetCard>
          )}
          {showTestConditions && (
            <SheetCard title={TEST_CONDITIONS_COPY.heading}>
              <Row label="Tool behaviour">
                <Stack spacing={0.5} sx={{ maxWidth: 760 }}>
                  {row.faults?.length > 0 ? (
                    row.faults.map((fault, index) => (
                      <Box key={`${fault.action}-${index}`}>
                        <Typography className="sd-val">{fault.line}</Typography>
                        {testConditionRoute(fault) && (
                          <Typography
                            className="sd-val"
                            sx={{ typography: "s2", color: "text.subtitle" }}
                          >
                            {testConditionRoute(fault)}
                          </Typography>
                        )}
                      </Box>
                    ))
                  ) : (
                    <Typography className="sd-val">
                      {TEST_CONDITIONS_COPY.empty}
                    </Typography>
                  )}
                  {problemLine("fault_unreachable")}
                </Stack>
              </Row>
            </SheetCard>
          )}
          {markedRows.length > 0 && (
            <SheetCard title="Hidden · how it's marked">
              {markedRows}
            </SheetCard>
          )}
        </Stack>
      )}

      {showTagsAndSuites && (
        <Box data-testid="scenario-tags-and-suites">
          <Typography sx={SECTION_HEAD}>Tags and suites</Typography>
          <Box sx={SHEET_BOX_SX}>
            <Row label="Tags">
              {envId && row.scenarioKey ? (
                <ScenarioTagCell
                  envId={envId}
                  scenarioKey={row.scenarioKey}
                  tags={row.tags || []}
                  locked={locked}
                  emptyLabel="Add tag"
                />
              ) : row.tags?.length ? (
                <Stack direction="row" flexWrap="wrap" gap={0.5}>
                  {row.tags.map((tag) => (
                    <TagChip key={tag} tag={tag} />
                  ))}
                </Stack>
              ) : (
                <Typography className="sd-val">No tags</Typography>
              )}
            </Row>
            <Row label="Suites">
              <Stack spacing={0.75}>
                {row.namedSuites?.length > 0 ? (
                  <Stack direction="row" flexWrap="wrap" gap={0.5}>
                    {row.namedSuites.map((suite) => (
                      <SuiteChip
                        key={suite.id}
                        suite={suite}
                        showVersionTooltip
                      />
                    ))}
                  </Stack>
                ) : (
                  <Typography className="sd-val" sx={{ color: "text.secondary" }}>
                    {row.suite || "Not in a suite"}
                  </Typography>
                )}
                {versioned &&
                  !locked &&
                  envId &&
                  row.scenarioKey &&
                  row.draftChange !== DRAFT_CHANGE_KIND.ADDED && (
                    <ConnectedScenarioSuiteAction
                      envId={envId}
                      scenarioKey={row.scenarioKey}
                    />
                  )}
                <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                  Being in two suites is still one scenario, with one history.
                </Typography>
              </Stack>
            </Row>
          </Box>
        </Box>
      )}

      {canValidateInBody && (
        <Box data-testid="lifecycle-actions">
          <Typography sx={SECTION_HEAD}>Lifecycle</Typography>
          <Stack direction="row" flexWrap="wrap" gap={1}>
            <ValidateScenariosButton
              envId={envId}
              keys={[row.scenarioKey]}
              label={LIFECYCLE_COPY.validate.one}
              hideIcon
            />
          </Stack>
        </Box>
      )}

      {!isBenchmark && (
        <LifecycleSection
          envId={envId}
          lifecycle={row.lifecycle}
          Row={Row}
          sectionSx={SECTION_HEAD}
          locked={locked}
        />
      )}
    </Stack>
  );
}

ScenarioSheet.propTypes = {
  envId: PropTypes.string,
  worldSurface: PropTypes.object,
  isBenchmark: PropTypes.bool,
  row: SCENARIO_SHAPE,
  testConditions: PropTypes.bool,
  locked: PropTypes.bool,
  versioned: PropTypes.bool,
};

function Row({ label, children }) {
  return (
    <Box
      className="sr"
      sx={{
        display: "grid",
        gridTemplateColumns: { xs: "1fr", sm: "140px minmax(0, 1fr)" },
        columnGap: 2,
        rowGap: 0.25,
        px: 1.75,
        py: 1.125,
      }}
    >
      <Typography sx={{ typography: "s1", color: "text.subtitle" }}>
        {label}
      </Typography>
      <Box minWidth={0}>{children}</Box>
    </Box>
  );
}

Row.propTypes = { label: PropTypes.string, children: PropTypes.node };
