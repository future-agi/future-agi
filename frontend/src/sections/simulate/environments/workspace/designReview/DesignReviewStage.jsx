import PropTypes from "prop-types";
import { useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { enqueueSnackbar } from "notistack";
import {
  Alert,
  Box,
  Button,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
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
  useDiscardDesign,
  useUndoDesignEdit,
} from "src/api/simulate-environments/designReview";
import ViewerLock from "../../components/ViewerLock";
import ReviewSection from "./ReviewSection";
import ReviewLine, { SwapFade } from "./ReviewLine";
import ReviewBrief, { ReviewBanner } from "./ReviewBrief";
import ReviewSources from "./ReviewSources";
import { sourceAcceptanceErrorMessage } from "../sources/importSourceReview";
import ToolChip from "./ToolChip";
import RuleEditor from "./RuleEditor";
import UndoButton from "./UndoButton";
import RemoveImpactDialog from "./RemoveImpactDialog";
import useDesignReviewController from "./useDesignReviewController";
import {
  AGENT_TOOL_SOURCES,
  REVIEW_COPY,
  REVIEW_STATUS,
  sourceWords,
  undoActionSx as actionSx,
} from "./designReview.constants";
import {
  commonSource,
  kept,
  tableUsage,
  plannedScenarios,
  removedItems,
  sourceLabel,
} from "./designReview.utils";

const showError = (error) =>
  enqueueSnackbar(errorMessage(error), { variant: "error" });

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
          startIcon={<Iconify icon="solar:check-circle-linear" width={13} />}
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

/**
 * @typedef {object} DesignReviewStageProps
 * @property {string} envId
 * @property {import("../shell/workspaceShell.types").ReviewedSources | null} [sources]
 * @property {ReturnType<typeof useDesignReviewController> | null} [controller]
 */

/** @param {DesignReviewStageProps} props */
export default function DesignReviewStage({
  envId,
  sources = null,
  controller = null,
}) {
  const localController = useDesignReviewController({
    envId,
    sources,
    enabled: !controller,
  });
  const {
    canEdit,
    review,
    isLoading,
    isError,
    refetch,
    sourceReview,
    acceptable,
    onAcceptable,
    applying,
    onApplying,
    onSourcesBusy,
    editingRule,
    setEditingRule,
    addingRule,
    setAddingRule,
    editingOpen,
    continuedAt,
    onContinue,
    parked,
    state,
  } = controller || localController;
  const addEdit = useAddDesignEdit(envId);
  const undoEdit = useUndoDesignEdit(envId);
  const approve = useApproveDesign(envId);
  const discard = useDiscardDesign(envId);
  const navigate = useNavigate();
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
        applying={applying}
        onApplying={onApplying}
        onBusyChange={onSourcesBusy}
        onAcceptable={onAcceptable}
      />
    );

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

  const { waiting, retryAccept, addingSources, emptyWorld, sourceSummary } =
    state;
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
  const allUnsupported = review.unsupported || [];
  const untestableRules = kept(review.untestable_rules);
  const removed = removedItems(review);
  const unsupportedNames = new Set(
    (review.unsupported || []).map((one) => one.tool),
  );
  // Every item, removed ones too: a removed item keeps its place and its Undo.
  const allTables = review.tables || [];
  const allMapTools = (review.tools || []).filter(
    (tool) => !unsupportedNames.has(tool.name),
  );
  const allRules = review.rules || [];
  const allUseCases = review.use_cases || [];
  const mapTools = kept(allMapTools);
  const scenarioTotal = plannedScenarios(useCases);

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

  const commitRemove = ({ kind, item }) =>
    addEdit.mutate({ op: "remove", kind, id: item.id }, { onError: showError });

  const mentionsAny = (text, names) => {
    const haystack = String(text || "");
    return names.some((name) => {
      const aliases = [name, name.replace(/_/g, " ")].filter(Boolean);
      return aliases.some((alias) => {
        const escaped = alias.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
        return new RegExp(`\\b${escaped}\\b`, "i").test(haystack);
      });
    });
  };

  const remove = async (kind, item, { skipAgentWarning = false } = {}) => {
    if (kind !== "tool" && kind !== "table") {
      commitRemove({ kind, item });
      return;
    }
    setChecking(true);
    try {
      const impact = await getDesignImpact(envId, kind, item.id);
      const affectedNames = [
        item.name || item.id,
        ...(impact.tools || []).map((tool) => tool.name),
      ].filter(Boolean);
      const matchedUseCases = Array.isArray(impact.use_cases)
        ? impact.use_cases
        : useCases
            .filter((useCase) => mentionsAny(useCase.text, affectedNames))
            .map((useCase) => ({ id: useCase.id, text: useCase.text }));
      const agentCalled =
        kind === "tool" &&
        !skipAgentWarning &&
        AGENT_TOOL_SOURCES.has(item.source);
      const fullImpact = {
        ...impact,
        use_cases: matchedUseCases,
        agentCalled,
      };
      if (
        fullImpact.tools.length ||
        fullImpact.rules.length ||
        fullImpact.use_cases.length ||
        fullImpact.agentCalled
      ) {
        setConfirmRemove({ kind, item, impact: fullImpact });
      } else {
        commitRemove({ kind, item });
      }
    } catch (error) {
      showError(error);
    } finally {
      setChecking(false);
    }
  };

  const undoChange = (editId) =>
    undoEdit.mutate(editId, { onError: showError });

  const removalOf = (kind, item) =>
    removed.find((one) => one.kind === kind && one.id === item.id);
  // Removing a tool the agent's own code or settings call makes those calls fail.
  const costOf = (kind, item) =>
    kind === "tool" && AGENT_TOOL_SOURCES.has(item.source)
      ? REVIEW_COPY.agentStillCalls
      : null;
  // Undo for a removed item, while the design can still change.
  const undoOf = (kind, item) => {
    const removal = removalOf(kind, item);
    return editable && removal ? () => undoChange(removal.editId) : undefined;
  };

  // A removed item on its own row: greyed, marked Removed, with its own Undo.
  const removedLine = (kind, item, label, { key, aria, wrap = false } = {}) => {
    const onUndo = undoOf(kind, item);
    const note = costOf(kind, item);
    return (
      <ReviewLine
        key={key ?? item.id}
        removed
        wrap={wrap || Boolean(note)}
        source={REVIEW_COPY.removed}
        action={
          onUndo ? (
            <UndoButton label={aria ?? label} busy={busy} onClick={onUndo} />
          ) : null
        }
      >
        {label}
        {note && (
          <Box
            component="span"
            sx={{
              display: "block",
              typography: "s3",
              color: "status.warning.fg",
            }}
          >
            {note}
          </Box>
        )}
      </ReviewLine>
    );
  };

  const saveRule = (rule, text) => {
    addEdit.mutate(
      { op: "edit", kind: "rule", id: rule.id, text },
      { onSuccess: () => setEditingRule(null), onError: showError },
    );
  };

  const addNewRule = (text) => {
    addEdit.mutate(
      { op: "add", kind: "rule", text },
      { onSuccess: () => setAddingRule(false), onError: showError },
    );
  };

  const removeTool = (tool, options) => remove("tool", tool, options);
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
          tip={state.approveTip}
          disabled={state.approveDisabled || busy}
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
      removed={Boolean(tool.removed)}
      onUndo={busy ? undefined : undoOf("tool", tool)}
      note={tool.removed ? costOf("tool", tool) : null}
    />
  );

  const leftOutLine = (one) => {
    const tool = (review.tools || []).find((item) => item.name === one.tool);
    return tool ? (
      removedLine("tool", tool, REVIEW_COPY.leftOut(one.tool), {
        key: one.tool,
        aria: one.tool,
      })
    ) : (
      <ReviewLine key={one.tool} removed>
        {REVIEW_COPY.leftOut(one.tool)}
      </ReviewLine>
    );
  };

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

  // Removed tools keep their chips where they were; a removed table keeps its row.
  const recordsAndTools = () => {
    const { byTable, none } = tableUsage(tables, allMapTools);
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
            {allTables.map((table) => {
              const gone = Boolean(table.removed);
              const onUndo = gone && undoOf("table", table);
              const { changes, reads } = gone
                ? { changes: [], reads: [] }
                : byTable.get(table.name);
              return (
                <SwapFade key={table.id} removed={gone}>
                  <TableRow
                    hover
                    sx={{
                      height: ROW_HEIGHT.default,
                      "& td": { verticalAlign: "top", py: 1 },
                    }}
                  >
                    <TableCell>
                      <Typography
                        sx={{
                          typography: "s1",
                          fontWeight: 500,
                          color: gone ? "text.secondary" : "text.primary",
                        }}
                      >
                        {table.name}
                      </Typography>
                      {!gone && tableSource(table) !== tableCommon && (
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
                    {gone ? (
                      <TableCell colSpan={2}>
                        <Stack
                          direction="row"
                          alignItems="center"
                          justifyContent="flex-end"
                          spacing={1}
                        >
                          <Typography
                            sx={{ typography: "s3", color: "text.tertiary" }}
                          >
                            {REVIEW_COPY.removed}
                          </Typography>
                          {onUndo && (
                            <UndoButton
                              label={table.name}
                              busy={busy}
                              onClick={onUndo}
                            />
                          )}
                        </Stack>
                      </TableCell>
                    ) : (
                      <>
                        <TableCell>{chipList(changes)}</TableCell>
                        <TableCell>{chipList(reads)}</TableCell>
                      </>
                    )}
                  </TableRow>
                </SwapFade>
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
                      sx={{
                        typography: "s3",
                        color:
                          tool.removed && costOf("tool", tool)
                            ? "status.warning.fg"
                            : "text.tertiary",
                      }}
                    >
                      {(tool.removed && costOf("tool", tool)) ||
                        REVIEW_COPY.noTableWhy[tool.status] ||
                        REVIEW_COPY.noTableWhy.unknown}
                    </Typography>
                  </Stack>
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </ReviewSection>
    );
  };

  const separateRecordsAndTools = (
    <>
      {allTables.length > 0 && (
        <ReviewSection
          label={REVIEW_COPY.records}
          count={tables.length}
          source={tableCommon ? sourceWords(tableCommon) : null}
        >
          {allTables.map((table) =>
            table.removed ? (
              removedLine("table", table, table.name)
            ) : (
              <ReviewLine key={table.id}>
                <Box component="span" sx={{ fontWeight: 500 }}>
                  {table.name}
                </Box>
                <Box
                  component="span"
                  sx={{ color: "text.secondary", ml: 0.75 }}
                >
                  {REVIEW_COPY.columns(table.columns)}
                </Box>
              </ReviewLine>
            ),
          )}
        </ReviewSection>
      )}
      {allMapTools.length > 0 && (
        <ReviewSection
          label={REVIEW_COPY.tools}
          count={mapTools.length}
          source={toolCommon ? sourceWords(toolCommon) : null}
        >
          {allMapTools.map((tool) =>
            tool.removed ? (
              removedLine("tool", tool, tool.name)
            ) : (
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
            ),
          )}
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
          <Typography
            sx={{ typography: "s1", color: "text.tertiary", mt: 0.25 }}
          >
            {waiting || retryAccept
              ? REVIEW_COPY.summary({
                  tables: tables.length,
                  tools: tools.length,
                  rules: rules.length,
                  useCases: useCases.length,
                  sourceSummary,
                })
              : review.status === REVIEW_STATUS.DISCARDED
                ? REVIEW_COPY.discarded
                : addingSources
                  ? REVIEW_COPY.approvedAddingSources
                  : REVIEW_COPY.approved}
          </Typography>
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

      {sourceReview?.acceptance_error && (waiting || retryAccept) && (
        <Alert severity="error" sx={{ mt: 2 }}>
          {sourceAcceptanceErrorMessage(sourceReview.acceptance_error)}
        </Alert>
      )}

      <ReviewBrief
        brief={review.brief}
        sourceCount={sources?.items?.length || 0}
      />

      {sourcesSection(waiting, canEdit && (waiting || retryAccept))}

      {allUnsupported.length > 0 && (
        <Box sx={{ mt: 3 }}>
          <ReviewSection label={REVIEW_COPY.unsupported} count={pending.length}>
            {allUnsupported.map((one) => {
              if (one.removed) return leftOutLine(one);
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
                      onClick={() =>
                        removeTool(tool, { skipAgentWarning: true })
                      }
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

      {untestableRules.length > 0 && (
        <Box
          role="alert"
          sx={{
            mt: 3,
            border: "1px solid",
            borderColor: "status.warning.border",
            borderRadius: 1,
            bgcolor: "status.warning.bg",
            px: 1.5,
            py: 1.25,
          }}
        >
          <Stack
            direction="row"
            alignItems="center"
            spacing={1}
            sx={{ mb: 0.75 }}
          >
            <Iconify
              icon="solar:danger-triangle-linear"
              width={14}
              sx={{ color: "status.warning.fg", flexShrink: 0 }}
            />
            <Typography sx={{ typography: "m3", fontWeight: 500 }}>
              {REVIEW_COPY.untestableRulesNotice(untestableRules.length)}
            </Typography>
          </Stack>
          <Stack spacing={0.5} sx={{ pl: 3 }}>
            {untestableRules.map((one, idx) => (
              <Box key={one.id || `${one.text}-${idx}`}>
                <Typography
                  component="span"
                  sx={{ typography: "s1", fontWeight: 500 }}
                >
                  {one.text}
                </Typography>
                <Typography
                  component="span"
                  sx={{ typography: "s1", color: "text.secondary", ml: 0.75 }}
                >
                  {one.reason || REVIEW_COPY.untestableReasonFallback}
                </Typography>
              </Box>
            ))}
          </Stack>
        </Box>
      )}

      <Box sx={{ mt: 2 }}>
        {allTables.length && allMapTools.length
          ? recordsAndTools()
          : separateRecordsAndTools}

        {(allRules.length > 0 || editable) && (
          <ReviewSection
            label={REVIEW_COPY.rules}
            count={rules.length}
            source={
              [
                ruleCommon ? sourceWords(ruleCommon) : null,
                sourceSummary?.hasPolicy && sourceSummary.state === "applying"
                  ? REVIEW_COPY.rulesApplyingNote
                  : sourceSummary?.hasPolicy &&
                      sourceSummary.state === "reading"
                    ? REVIEW_COPY.rulesPendingNote
                    : sourceSummary?.hasPolicy &&
                        sourceSummary.state === "choices"
                      ? REVIEW_COPY.rulesChoicesNote
                      : sourceSummary?.hasPolicy &&
                          sourceSummary.state === "failed"
                        ? REVIEW_COPY.rulesFailedNote
                        : sourceSummary?.hasPolicy &&
                            sourceSummary.state === "unavailable"
                          ? REVIEW_COPY.rulesUnavailableNote
                          : null,
              ]
                .filter(Boolean)
                .join(" · ") || null
            }
            onCollapse={() => {
              setEditingRule(null);
              setAddingRule(false);
            }}
          >
            {allRules.map((rule, at) =>
              rule.removed ? (
                removedLine("rule", rule, rule.text, {
                  aria: REVIEW_COPY.ruleN(at + 1),
                  wrap: true,
                })
              ) : editingOpen && editingRule === rule.id ? (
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
                  wrap
                  source={rule.edited ? sourceLabel("your_change") : null}
                  onEdit={
                    editable
                      ? () => {
                          setAddingRule(false);
                          setEditingRule(rule.id);
                        }
                      : undefined
                  }
                  editLabel={REVIEW_COPY.editNamed(REVIEW_COPY.ruleN(at + 1))}
                  onRemove={editable ? () => remove("rule", rule) : undefined}
                  removeLabel={REVIEW_COPY.removeNamed(
                    REVIEW_COPY.ruleN(at + 1),
                  )}
                  disabled={busy}
                >
                  {rule.text}
                </ReviewLine>
              ),
            )}
            {editable && addingRule && (
              <RuleEditor
                key="rule-add"
                rule={{ text: "" }}
                isNew
                busy={busy}
                saveLabel={REVIEW_COPY.addRuleSave}
                ariaLabel={REVIEW_COPY.addRuleLabel}
                placeholder={REVIEW_COPY.addRulePlaceholder}
                onCancel={() => setAddingRule(false)}
                onSave={addNewRule}
              />
            )}
            {editable && !addingRule && (
              <Box sx={{ px: 1.5, pt: 0.75 }}>
                <Button
                  size="small"
                  variant="text"
                  disabled={busy}
                  startIcon={
                    <Iconify icon="solar:add-circle-linear" width={14} />
                  }
                  onClick={() => {
                    setEditingRule(null);
                    setAddingRule(true);
                  }}
                  sx={{ color: "text.secondary" }}
                >
                  {REVIEW_COPY.addRule}
                </Button>
              </Box>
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

        {allUseCases.length > 0 && (
          <ReviewSection
            label={REVIEW_COPY.useCases}
            count={useCases.length}
            source={useCaseCommon ? sourceWords(useCaseCommon) : null}
          >
            {emptyWorld && (
              <ReviewLine empty>{REVIEW_COPY.noScenarios}</ReviewLine>
            )}
            {allUseCases.map((useCase) =>
              useCase.removed ? (
                removedLine("use_case", useCase, useCase.text)
              ) : (
                <ReviewLine
                  key={useCase.id}
                  onRemove={
                    editable ? () => remove("use_case", useCase) : undefined
                  }
                  removeBlocked={
                    useCases.length > 1 ? null : REVIEW_COPY.keepOneUseCase
                  }
                  disabled={busy}
                >
                  {useCase.text}
                </ReviewLine>
              ),
            )}
          </ReviewSection>
        )}
      </Box>

      <RemoveImpactDialog
        pending={
          confirmRemove
            ? { ...confirmRemove, name: confirmRemove.item.name }
            : null
        }
        busy={addEdit.isPending}
        onClose={() => setConfirmRemove(null)}
        onConfirm={(pendingRemove) => {
          setConfirmRemove(null);
          commitRemove(pendingRemove);
        }}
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
        purpose: PropTypes.string,
        name: PropTypes.string.isRequired,
      }),
    ).isRequired,
  }),
  controller: PropTypes.object,
};
