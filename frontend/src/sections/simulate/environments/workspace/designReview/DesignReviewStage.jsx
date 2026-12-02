import PropTypes from "prop-types";
import { useCallback, useEffect, useId, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import {
  Box,
  Button,
  ButtonBase,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import { paths } from "src/routes/paths";
import { ROW_HEIGHT, TABLE_HEADER_HEIGHT } from "src/theme/sizes";
import Iconify from "src/components/iconify";
import { ConfirmDialog } from "src/components/custom-dialog";
import ContentSkeleton from "src/components/content-skeleton";
import ErrorState from "src/components/error-state";
import { errorMessage } from "src/pages/dashboard/harness/harnessShared";
import {
  getDesignImpact,
  isDesignClosed,
  useAddDesignEdit,
  useApproveDesign,
  useDesignReview,
  useDiscardDesign,
  useUndoDesignEdit,
} from "src/api/simulate-environments/designReview";
import { useEnvironmentSourceReview } from "src/api/simulate-environments/sourceImports";
import ViewerLock from "../../components/ViewerLock";
import useSimulationAccess from "../../hooks/useSimulationAccess";
import ReviewSection from "./ReviewSection";
import ReviewLine from "./ReviewLine";
import ReviewBrief, { ReviewBanner } from "./ReviewBrief";
import ReviewSources from "./ReviewSources";
import { ReadingSections, ReadingSubtitle } from "./ReadingParts";
import ToolChip from "./ToolChip";
import {
  AGENT_TOOL_SOURCES,
  MAX_RULE_LENGTH,
  PARK_AFTER_MS,
  REVIEW_COPY,
  REVIEW_STATUS,
  RULE_COUNTER_FROM,
  sourceWords,
} from "./designReview.constants";
import {
  approveBlockedBy,
  commonSource,
  isParked,
  kept,
  tableUsage,
  plannedScenarios,
  removedItems,
  sourcesStep,
  sourceLabel,
} from "./designReview.utils";

const showError = (error) =>
  enqueueSnackbar(errorMessage(error), { variant: "error" });

const actionSx = {
  height: 24,
  px: 1,
  minWidth: 0,
  typography: "s3",
  color: "text.primary",
  borderColor: "divider",
  flexShrink: 0,
};

const linkSx = {
  typography: "s2",
  fontWeight: 600,
  textDecoration: "underline",
  color: "text.secondary",
};

function useMinuteClock() {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 30 * 1000);
    return () => clearInterval(timer);
  }, []);
  return now;
}

function RuleEditor({ rule, busy, onSave, onCancel }) {
  const [text, setText] = useState(rule.text);
  const hintId = useId();
  const trimmed = text.trim();
  const tooLong = trimmed.length > MAX_RULE_LENGTH;
  const invalid = !trimmed || tooLong;
  let hint = "";
  if (!trimmed) hint = REVIEW_COPY.ruleEmpty;
  else if (tooLong) hint = REVIEW_COPY.ruleTooLong;
  else if (trimmed.length >= RULE_COUNTER_FROM)
    hint = REVIEW_COPY.ruleLength(trimmed.length);
  const save = () => {
    if (!busy && !invalid && trimmed !== rule.text) onSave(trimmed);
  };
  return (
    <Box sx={{ px: 1.5, py: 0.75 }}>
      <Stack direction="row" alignItems="center" spacing={1}>
        <TextField
          size="small"
          fullWidth
          autoFocus
          value={text}
          error={invalid}
          onChange={(event) => setText(event.target.value)}
          onKeyDown={(event) => {
            if (event.key === "Enter") save();
            if (event.key === "Escape") onCancel();
          }}
          inputProps={{
            "aria-label": REVIEW_COPY.ruleLabel,
            "aria-describedby": hint ? hintId : undefined,
          }}
          sx={{ "& .MuiInputBase-input": { typography: "s2", py: 0.5 } }}
        />
        <Button
          size="small"
          variant="outlined"
          disabled={invalid || trimmed === rule.text || busy}
          onClick={save}
          sx={{ color: "text.primary", borderColor: "divider", flexShrink: 0 }}
        >
          {REVIEW_COPY.save}
        </Button>
        <ButtonBase onClick={onCancel} sx={{ ...linkSx, flexShrink: 0 }}>
          {REVIEW_COPY.cancel}
        </ButtonBase>
      </Stack>
      {hint && (
        <Typography
          id={hintId}
          role={invalid ? "alert" : undefined}
          sx={{
            typography: "s3",
            mt: 0.5,
            color: invalid ? "error.main" : "text.secondary",
          }}
        >
          {hint}
        </Typography>
      )}
    </Box>
  );
}

RuleEditor.propTypes = {
  rule: PropTypes.shape({ text: PropTypes.string.isRequired }).isRequired,
  busy: PropTypes.bool,
  onSave: PropTypes.func.isRequired,
  onCancel: PropTypes.func.isRequired,
};

function ApproveButton({ disabled, tip, onClick }) {
  return (
    <Tooltip arrow title={tip}>
      <span>
        <Button
          size="small"
          variant="contained"
          color="primary"
          disabled={disabled}
          onClick={onClick}
          startIcon={<Iconify icon="solar:check-circle-linear" width={14} />}
        >
          {REVIEW_COPY.approve}
        </Button>
      </span>
    </Tooltip>
  );
}

ApproveButton.propTypes = {
  disabled: PropTypes.bool,
  tip: PropTypes.string,
  onClick: PropTypes.func,
};

export default function DesignReviewStage({
  envId,
  sources = null,
  designReading = false,
  readingBrief = null,
  readingSince = null,
  readingName = null,
}) {
  const { canEdit } = useSimulationAccess();
  const {
    data: review,
    isLoading,
    isError,
    refetch,
  } = useDesignReview(envId, { enabled: !designReading });
  const { data: sourceReview } = useEnvironmentSourceReview(sources?.reviewId);
  const [reported, setAcceptable] = useState(null);
  const onAcceptable = useCallback((next) => setAcceptable(next), []);
  const acceptable =
    reported?.body && reported.body.review_id !== sources?.reviewId
      ? null
      : reported;
  const addEdit = useAddDesignEdit(envId);
  const undoEdit = useUndoDesignEdit(envId);
  const approve = useApproveDesign(envId);
  const discard = useDiscardDesign(envId);
  const navigate = useNavigate();
  const now = useMinuteClock();
  const [editingRule, setEditingRule] = useState(null);
  const [undo, setUndo] = useState(null);
  const [continuedAt, setContinuedAt] = useState(null);
  const [checking, setChecking] = useState(false);
  const [confirmRemove, setConfirmRemove] = useState(null);
  const [confirmDiscard, setConfirmDiscard] = useState(false);
  const approving = useRef(false);

  const sourcesSection = (open, choosable) =>
    sources && (
      <ReviewSources
        envId={envId}
        reviewId={sources.reviewId}
        items={sources.items}
        canEdit={canEdit}
        waiting={open}
        choosable={choosable}
        onAcceptable={onAcceptable}
      />
    );

  const sourcesRead = sourcesStep(sources?.items, sourceReview);
  if (designReading || (sources && isLoading)) {
    const pendingBlock = approveBlockedBy({
      designReading,
      sourceReview,
      acceptable,
    });
    const filesReading = sourcesRead?.state === "now" ? sourcesRead.count : 0;
    return (
      <Box sx={{ height: "100%", overflow: "auto", px: 3, py: 2.5 }}>
        <Stack direction="row" alignItems="flex-start" spacing={2}>
          <Box flex={1} minWidth={0}>
            <Typography sx={{ typography: "m2", fontWeight: 600 }}>
              {REVIEW_COPY.title}
            </Typography>
            {designReading || filesReading > 0 ? (
              <ReadingSubtitle
                since={readingSince}
                agent={designReading}
                files={filesReading}
              />
            ) : (
              <Typography
                role="status"
                sx={{ typography: "s1", color: "text.tertiary", mt: 0.25 }}
              >
                {REVIEW_COPY.loadingSubtitle}
              </Typography>
            )}
          </Box>
          <Box sx={{ flexShrink: 0 }}>
            <ApproveButton
              disabled
              tip={REVIEW_COPY.approveBlocked[pendingBlock] || ""}
            />
          </Box>
        </Stack>
        <ReviewBrief
          reading
          brief={readingBrief}
          sources={sources?.items?.map((item) => item.name)}
        />
        {sourcesSection(true, canEdit)}
        <ReadingSections
          text={
            designReading
              ? REVIEW_COPY.readingSection(readingName)
              : REVIEW_COPY.loadingSection
          }
        />
      </Box>
    );
  }

  if (isLoading)
    return <ContentSkeleton variant="page" sx={{ px: 3, py: 2.5 }} />;
  if (isError || !review) {
    return (
      <ErrorState
        title={REVIEW_COPY.loadError}
        onRetry={() => refetch()}
        sx={{ px: 3, py: 2.5 }}
      />
    );
  }

  const waiting = review.status === REVIEW_STATUS.AWAITING;
  const retryAccept =
    Boolean(sources) &&
    review.status === REVIEW_STATUS.APPROVED &&
    sourceReview?.state === "ready" &&
    Boolean(sourceReview?.acceptance_error);
  const addingSources =
    Boolean(sources) &&
    review.status === REVIEW_STATUS.APPROVED &&
    sourceReview?.state !== "accepted";
  const sourcesBlock = sources
    ? approveBlockedBy({ designReading, sourceReview, acceptable })
    : null;
  const busy =
    addEdit.isPending ||
    undoEdit.isPending ||
    approve.isPending ||
    discard.isPending ||
    checking;
  const editable = canEdit && waiting;
  const tables = kept(review.tables);
  const tools = kept(review.tools);
  const rules = kept(review.rules);
  const useCases = kept(review.use_cases);
  const actors = review.actors || [];
  const pending = kept(review.unsupported);
  const leftOut = (review.unsupported || []).filter((one) => one.removed);
  const removed = removedItems(review);
  const pendingNames = new Set(pending.map((one) => one.tool));
  const mapTools = tools.filter((tool) => !pendingNames.has(tool.name));
  const scenarioTotal = plannedScenarios(useCases);
  const emptyWorld =
    !tables.length && !tools.length && !rules.length && !useCases.length;
  const parked =
    waiting && isParked(review.created_at, now, continuedAt, PARK_AFTER_MS);

  const toolSource = (tool) => sourceLabel(tool.source);
  const tableSource = (table) => sourceLabel(table.source);
  const toolCommon = commonSource(mapTools.map(toolSource));
  const tableCommon = commonSource(tables.map(tableSource));
  const useCaseCommon = commonSource(
    useCases.map((useCase) => sourceLabel(useCase.source)),
  );
  const ruleCommon = commonSource(
    rules
      .filter((rule) => !rule.edited)
      .map((rule) => sourceLabel(rule.source)),
  );

  const commitRemove = ({ kind, item, label, note }) => {
    setUndo(null);
    addEdit.mutate(
      { op: "remove", kind, id: item.id },
      {
        onSuccess: (next) =>
          setUndo({
            label,
            note,
            editId: next.edits[next.edits.length - 1].edit_id,
          }),
        onError: showError,
      },
    );
  };

  const remove = async (kind, item, label) => {
    const note =
      kind === "tool" && AGENT_TOOL_SOURCES.has(item.source)
        ? REVIEW_COPY.agentStillCalls
        : null;
    if (kind !== "tool") {
      commitRemove({ kind, item, label, note });
      return;
    }
    setChecking(true);
    try {
      const impact = await getDesignImpact(envId, kind, item.id);
      if (impact.tools.length || impact.rules.length)
        setConfirmRemove({ kind, item, label, note, impact });
      else commitRemove({ kind, item, label, note });
    } catch (error) {
      showError(error);
    } finally {
      setChecking(false);
    }
  };

  const lastRemoval =
    editable &&
    undo &&
    (review.edits || []).some((edit) => edit.edit_id === undo.editId)
      ? undo
      : null;

  const undoChange = (editId) =>
    undoEdit.mutate(editId, { onError: showError });

  const onUndo = () => {
    setUndo(null);
    undoChange(lastRemoval.editId);
  };

  const saveRule = (rule, text) => {
    setUndo(null);
    addEdit.mutate(
      { op: "edit", kind: "rule", id: rule.id, text },
      { onSuccess: () => setEditingRule(null), onError: showError },
    );
  };

  const removeTool = (tool) => remove("tool", tool, tool.name);
  const onApprove = () => {
    if (approving.current) return;
    approving.current = true;
    const approval = sources
      ? { revision: review.revision, sources: acceptable?.body }
      : review.revision;
    approve.mutate(approval, {
      onError: async (error) => {
        if (isDesignClosed(error)) {
          const { data } = await refetch();
          if (data?.status === REVIEW_STATUS.APPROVED) return;
        }
        showError(error);
      },
      onSettled: () => {
        approving.current = false;
      },
    });
  };
  const onContinue = () => setContinuedAt(Date.now());
  const onDiscard = () =>
    discard.mutate(undefined, {
      onSuccess: () => navigate(paths.dashboard.simulate.environments.root),
      onError: (error) => {
        setConfirmDiscard(false);
        showError(error);
      },
    });
  const discardCta = canEdit
    ? { cta: REVIEW_COPY.discard, onClick: () => setConfirmDiscard(true) }
    : {};

  const blocker = !waiting
    ? null
    : parked
      ? {
          text: REVIEW_COPY.parked(
            Math.max(Date.parse(review.created_at) || 0, continuedAt || 0),
          ),
          cta: REVIEW_COPY.continue,
          onClick: onContinue,
        }
      : review.agent_changed
        ? { text: REVIEW_COPY.agentChanged, ...discardCta }
        : emptyWorld
          ? { text: REVIEW_COPY.emptyWorld, ...discardCta }
          : null;

  const editingOpen = editable && editingRule !== null;
  const approveTip = review.agent_changed
    ? REVIEW_COPY.agentChanged
    : emptyWorld
      ? REVIEW_COPY.emptyWorldTip
      : editingOpen
        ? REVIEW_COPY.finishEditing
        : sourcesBlock
          ? REVIEW_COPY.approveBlocked[sourcesBlock]
          : "";

  const approveControl = parked ? (
    <Button
      size="small"
      variant="outlined"
      onClick={onContinue}
      sx={{ color: "text.primary", borderColor: "divider" }}
    >
      {REVIEW_COPY.continue}
    </Button>
  ) : (
    (waiting || retryAccept) && (
      <ViewerLock locked={!canEdit} title={REVIEW_COPY.viewerLocked}>
        <ApproveButton
          tip={approveTip}
          disabled={
            !canEdit ||
            busy ||
            editingOpen ||
            emptyWorld ||
            Boolean(review.agent_changed) ||
            Boolean(sourcesBlock)
          }
          onClick={onApprove}
        />
      </ViewerLock>
    )
  );

  const chip = (tool) => (
    <ToolChip
      key={tool.id}
      tool={tool}
      source={toolSource(tool) !== toolCommon ? toolSource(tool) : null}
      onRemove={editable && !busy ? () => removeTool(tool) : undefined}
    />
  );

  const leftOutLines = leftOut.map((one) => (
    <ReviewLine key={`left-${one.tool}`}>
      <Box component="span" sx={{ color: "text.secondary" }}>
        {REVIEW_COPY.leftOut(one.tool)}
      </Box>
    </ReviewLine>
  ));

  const chipList = (list) =>
    list.length ? (
      <Stack direction="row" flexWrap="wrap" sx={{ gap: 0.75 }}>
        {list.map(chip)}
      </Stack>
    ) : (
      <Typography sx={{ typography: "s1", color: "text.disabled" }}>
        {REVIEW_COPY.none}
      </Typography>
    );

  const recordsAndTools = () => {
    const { byTable, none } = tableUsage(tables, mapTools);
    return (
      <ReviewSection
        label={REVIEW_COPY.recordsAndTools}
        countText={REVIEW_COPY.recordsAndToolsCount(
          tables.length,
          mapTools.length,
        )}
        source={[
          tableCommon && `records ${sourceWords(tableCommon)}`,
          toolCommon && `tools ${sourceWords(toolCommon)}`,
        ]
          .filter(Boolean)
          .join(" · ")}
      >
        <Table size="small">
          <TableHead>
            <TableRow sx={{ height: TABLE_HEADER_HEIGHT.default }}>
              <TableCell sx={{ width: 200 }}>
                {REVIEW_COPY.tableHeader.table}
              </TableCell>
              <TableCell sx={{ width: 110 }}>
                {REVIEW_COPY.tableHeader.columns}
              </TableCell>
              <TableCell>{REVIEW_COPY.tableHeader.changedBy}</TableCell>
              <TableCell>{REVIEW_COPY.tableHeader.readBy}</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {tables.map((table) => {
              const { changes, reads } = byTable.get(table.name);
              return (
                <TableRow
                  key={table.id}
                  hover
                  sx={{
                    height: ROW_HEIGHT.default,
                    "& td": { verticalAlign: "top", py: 1 },
                  }}
                >
                  <TableCell>
                    <Typography sx={{ typography: "s1", fontWeight: 500 }}>
                      {table.name}
                    </Typography>
                    {tableSource(table) !== tableCommon && (
                      <Typography
                        sx={{ typography: "s3", color: "text.tertiary" }}
                      >
                        {tableSource(table)}
                      </Typography>
                    )}
                  </TableCell>
                  <TableCell>
                    <Tooltip arrow title={table.columns.join(", ")}>
                      <Typography
                        component="span"
                        sx={{ typography: "s1", color: "text.secondary" }}
                      >
                        {REVIEW_COPY.columns(table.columns)}
                      </Typography>
                    </Tooltip>
                  </TableCell>
                  <TableCell>{chipList(changes)}</TableCell>
                  <TableCell>{chipList(reads)}</TableCell>
                </TableRow>
              );
            })}
            {none.map((tool) => (
              <TableRow
                key={`no-table-${tool.id}`}
                hover
                sx={{
                  height: ROW_HEIGHT.default,
                  "& td": { verticalAlign: "top", py: 1 },
                }}
              >
                <TableCell>
                  <Typography
                    sx={{ typography: "s1", color: "text.secondary" }}
                  >
                    {REVIEW_COPY.noTable}
                  </Typography>
                </TableCell>
                <TableCell />
                <TableCell colSpan={2}>
                  <Stack direction="row" alignItems="center" spacing={1}>
                    {chip(tool)}
                    <Typography
                      sx={{ typography: "s3", color: "text.tertiary" }}
                    >
                      {REVIEW_COPY.noTableWhy[tool.status] ||
                        REVIEW_COPY.noTableWhy.unknown}
                    </Typography>
                  </Stack>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
        {leftOutLines}
      </ReviewSection>
    );
  };

  const separateRecordsAndTools = (
    <>
      {tables.length > 0 && (
        <ReviewSection
          label={REVIEW_COPY.records}
          count={tables.length}
          source={tableCommon ? sourceWords(tableCommon) : null}
        >
          {tables.map((table) => (
            <ReviewLine key={table.id}>
              <Box component="span" sx={{ fontWeight: 500 }}>
                {table.name}
              </Box>
              <Box component="span" sx={{ color: "text.secondary", ml: 0.75 }}>
                {REVIEW_COPY.columns(table.columns)}
              </Box>
            </ReviewLine>
          ))}
        </ReviewSection>
      )}
      {(mapTools.length > 0 || leftOut.length > 0) && (
        <ReviewSection
          label={REVIEW_COPY.tools}
          count={mapTools.length}
          source={toolCommon ? sourceWords(toolCommon) : null}
        >
          {mapTools.map((tool) => (
            <ReviewLine
              key={tool.id}
              onRemove={editable ? () => removeTool(tool) : undefined}
              removeLabel={REVIEW_COPY.removeNamed(tool.name)}
              disabled={busy}
            >
              <Box component="span" sx={{ fontWeight: 500 }}>
                {tool.name}
              </Box>
              {tool.description && (
                <Box
                  component="span"
                  sx={{ color: "text.secondary", ml: 0.75 }}
                >
                  {tool.description}
                </Box>
              )}
            </ReviewLine>
          ))}
          {leftOutLines}
        </ReviewSection>
      )}
    </>
  );

  return (
    <Box sx={{ height: "100%", overflow: "auto", px: 3, py: 2.5 }}>
      <Stack direction="row" alignItems="flex-start" spacing={2}>
        <Box flex={1} minWidth={0}>
          <Typography sx={{ typography: "m2", fontWeight: 600 }}>
            {REVIEW_COPY.title}
          </Typography>
          {waiting && sourcesRead?.state === "now" ? (
            <ReadingSubtitle
              since={review.created_at}
              agent={false}
              files={sourcesRead.count}
            />
          ) : (
            <Typography
              sx={{ typography: "s1", color: "text.tertiary", mt: 0.25 }}
            >
              {waiting
                ? REVIEW_COPY.summary({
                    tables: tables.length,
                    tools: tools.length,
                    rules: rules.length,
                    useCases: useCases.length,
                  })
                : review.status === REVIEW_STATUS.DISCARDED
                  ? REVIEW_COPY.discarded
                  : addingSources
                    ? REVIEW_COPY.approvedAddingSources
                    : REVIEW_COPY.approved}
            </Typography>
          )}
          {waiting && !emptyWorld && scenarioTotal > 0 && (
            <Typography
              sx={{ typography: "s1", color: "text.secondary", mt: 0.25 }}
            >
              {REVIEW_COPY.writtenAfterApproval(scenarioTotal, useCases.length)}
            </Typography>
          )}
        </Box>
        <Box sx={{ flexShrink: 0 }}>{approveControl}</Box>
      </Stack>

      {blocker && <ReviewBanner {...blocker} />}

      <ReviewBrief
        brief={review.brief}
        sources={sources?.items?.map((item) => item.name)}
      />

      {sourcesSection(waiting, canEdit && (waiting || retryAccept))}

      {pending.length > 0 && (
        <Box sx={{ mt: 3 }}>
          <ReviewSection label={REVIEW_COPY.unsupported} count={pending.length}>
            {pending.map((one) => {
              const tool = tools.find((item) => item.name === one.tool);
              return (
                <Stack
                  key={one.tool}
                  direction="row"
                  alignItems="center"
                  spacing={1}
                  sx={{
                    px: 1.5,
                    minHeight: ROW_HEIGHT.default,
                    "&:hover": { bgcolor: "action.hover" },
                  }}
                >
                  <Box sx={{ flex: 1, minWidth: 0 }}>
                    <Box component="span" sx={{ fontWeight: 500 }}>
                      {one.tool}
                    </Box>
                    <Box
                      component="span"
                      sx={{ color: "text.secondary", ml: 0.75 }}
                    >
                      {REVIEW_COPY.unsupportedWhy(one.reaches)}
                    </Box>
                  </Box>
                  {editable && tool && (
                    <Button
                      size="small"
                      variant="outlined"
                      disabled={busy}
                      onClick={() => removeTool(tool)}
                      sx={actionSx}
                    >
                      {REVIEW_COPY.leaveOut}
                    </Button>
                  )}
                </Stack>
              );
            })}
          </ReviewSection>
        </Box>
      )}

      <Box sx={{ mt: 2 }}>
        {tables.length && mapTools.length
          ? recordsAndTools()
          : separateRecordsAndTools}

        {rules.length > 0 && (
          <ReviewSection
            label={REVIEW_COPY.rules}
            count={rules.length}
            source={ruleCommon ? sourceWords(ruleCommon) : null}
          >
            {rules.map((rule) =>
              editingOpen && editingRule === rule.id ? (
                <RuleEditor
                  key={`${rule.id}-edit`}
                  rule={rule}
                  busy={busy}
                  onCancel={() => setEditingRule(null)}
                  onSave={(text) => saveRule(rule, text)}
                />
              ) : (
                <ReviewLine
                  key={rule.id}
                  source={rule.edited ? sourceLabel("your_change") : null}
                  onEdit={editable ? () => setEditingRule(rule.id) : undefined}
                  onRemove={
                    editable
                      ? () => remove("rule", rule, REVIEW_COPY.theRule)
                      : undefined
                  }
                  disabled={busy}
                >
                  {rule.text}
                </ReviewLine>
              ),
            )}
          </ReviewSection>
        )}

        <ReviewSection label={REVIEW_COPY.people} count={1 + actors.length}>
          <ReviewLine>
            {REVIEW_COPY.caller}
            <Box component="span" sx={{ color: "text.secondary", ml: 0.75 }}>
              {REVIEW_COPY.callerRole}
            </Box>
          </ReviewLine>
          {actors.map((actor) => (
            <ReviewLine
              key={actor.id}
              source={REVIEW_COPY.proposedForScenarios}
            >
              {actor.name}
              {actor.role && (
                <Box
                  component="span"
                  sx={{ color: "text.secondary", ml: 0.75 }}
                >
                  {actor.role}
                </Box>
              )}
            </ReviewLine>
          ))}
        </ReviewSection>

        {useCases.length > 0 && (
          <ReviewSection
            label={REVIEW_COPY.useCases}
            count={useCases.length}
            source={useCaseCommon ? sourceWords(useCaseCommon) : null}
          >
            {emptyWorld ? (
              <ReviewLine empty>{REVIEW_COPY.noScenarios}</ReviewLine>
            ) : (
              useCases.map((useCase) => (
                <ReviewLine
                  key={useCase.id}
                  onRemove={
                    editable
                      ? () =>
                          remove("use_case", useCase, REVIEW_COPY.theUseCase)
                      : undefined
                  }
                  removeBlocked={
                    useCases.length > 1 ? null : REVIEW_COPY.keepOneUseCase
                  }
                  disabled={busy}
                >
                  {useCase.text}
                </ReviewLine>
              ))
            )}
          </ReviewSection>
        )}

        {removed.length > 0 && (
          <ReviewSection label={REVIEW_COPY.removed} count={removed.length}>
            {removed.map((one) => (
              <ReviewLine
                key={one.editId}
                source={REVIEW_COPY.removedKind[one.kind]}
                action={
                  editable ? (
                    <Button
                      size="small"
                      variant="outlined"
                      disabled={busy}
                      onClick={() => undoChange(one.editId)}
                      aria-label={REVIEW_COPY.undoNamed(one.label)}
                      sx={actionSx}
                    >
                      {REVIEW_COPY.undo}
                    </Button>
                  ) : null
                }
              >
                <Box component="span" sx={{ color: "text.secondary" }}>
                  {one.label}
                </Box>
              </ReviewLine>
            ))}
          </ReviewSection>
        )}
      </Box>

      <ConfirmDialog
        open={Boolean(confirmRemove)}
        onClose={() => setConfirmRemove(null)}
        title={
          confirmRemove ? REVIEW_COPY.removeTitle(confirmRemove.item.name) : ""
        }
        content={
          confirmRemove ? REVIEW_COPY.removeContent(confirmRemove.impact) : ""
        }
        action={
          <Button
            variant="contained"
            color="error"
            disabled={addEdit.isPending}
            onClick={() => {
              const pendingRemove = confirmRemove;
              setConfirmRemove(null);
              commitRemove(pendingRemove);
            }}
          >
            {REVIEW_COPY.removeAnyway}
          </Button>
        }
      />

      <ConfirmDialog
        open={confirmDiscard}
        onClose={() => setConfirmDiscard(false)}
        title={REVIEW_COPY.discardTitle}
        content={REVIEW_COPY.discardContent}
        action={
          <Button
            variant="contained"
            color="error"
            disabled={discard.isPending}
            onClick={onDiscard}
          >
            {REVIEW_COPY.discardConfirm}
          </Button>
        }
      />

      {lastRemoval && (
        <Stack direction="row" alignItems="center" spacing={1} sx={{ mt: 1.5 }}>
          <Typography sx={{ typography: "s2", color: "text.secondary" }}>
            {REVIEW_COPY.removedFromPlan(lastRemoval.label)}
            {lastRemoval.note && (
              <Box component="span" sx={{ color: "status.warning.fg" }}>
                {` ${lastRemoval.note}`}
              </Box>
            )}
          </Typography>
          <Button
            size="small"
            variant="outlined"
            disabled={busy}
            onClick={onUndo}
            sx={actionSx}
          >
            {REVIEW_COPY.undo}
          </Button>
        </Stack>
      )}
    </Box>
  );
}

DesignReviewStage.propTypes = {
  envId: PropTypes.string.isRequired,
  sources: PropTypes.shape({
    reviewId: PropTypes.string,
    items: PropTypes.arrayOf(
      PropTypes.shape({
        key: PropTypes.string.isRequired,
        kind: PropTypes.string,
        name: PropTypes.string.isRequired,
      }),
    ).isRequired,
  }),
  designReading: PropTypes.bool,
  readingBrief: PropTypes.shape({
    channel: PropTypes.string,
    agent: PropTypes.shape({
      name: PropTypes.string,
      version: PropTypes.string,
    }),
  }),
  readingSince: PropTypes.string,
  readingName: PropTypes.string,
};
