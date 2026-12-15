import PropTypes from "prop-types";
import { useEffect, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  CircularProgress,
  Collapse,
  Stack,
  TextField,
  Typography,
  useMediaQuery,
  useTheme,
} from "@mui/material";
import { visuallyHidden } from "@mui/utils";
import { enqueueSnackbar } from "notistack";
import ContentSkeleton from "src/components/content-skeleton";
import { ConfirmDialog } from "src/components/custom-dialog";
import EmptyState from "src/components/empty-state";
import ErrorState from "src/components/error-state";
import OverflowTooltip from "src/components/tooltip/OverflowTooltip";
import {
  useDecideChanges,
  useEnvironmentVersions,
} from "src/api/simulate-environments/versions";
import { focusBuilderChat } from "../../buildEnvironment/console/builderChatFocusBus";
import { named } from "../agents/agentVersionStatus";
import { refusalText } from "../evals/refusalText";
import SideDrawer from "../../components/SideDrawer";
import { DRAFTS_COPY, REVIEW_COPY as COPY } from "../workspace.constants";
import ChangeRow from "./ChangeRow";
import HeldButton from "./HeldButton";
import RecheckCard from "./RecheckCard";
import useDraftSaveFlow from "./useDraftSaveFlow";
import { SCENARIO_PARAM } from "../helpers/useWorkspaceTab";
import {
  NAME_LIMIT,
  changeTab,
  groupChanges,
  keptChanges,
  pieceOf,
  recheckedKeys,
  reviewCounts,
  saveLine,
  suggestedName,
} from "./reviewView";

const cardSx = {
  border: "1px solid",
  borderColor: "divider",
  borderRadius: "8px",
};

function decideErrorText(error) {
  const known = error?.error && DRAFTS_COPY.errors[error.error];
  if (known) return known;
  // Axios sets transportCode (ERR_BAD_REQUEST / ERR_BAD_RESPONSE) on HTTP responses too,
  // so absence of statusCode is what distinguishes an unreachable server from an API refusal.
  if (error?.statusCode == null) {
    return DRAFTS_COPY.decideNetworkError;
  }
  return refusalText(error, DRAFTS_COPY.decideError);
}

function GroupHeading({ children }) {
  return (
    <Typography
      component="h3"
      sx={{ typography: "m3", fontWeight: "fontWeightMedium", mb: 0.75 }}
    >
      {children}
    </Typography>
  );
}
GroupHeading.propTypes = { children: PropTypes.node };

/**
 * Every unsaved change, grouped by what it changes: where it came from, its before and after, and its Accept or
 * Reject. A rejected change stays listed, to restore until the save. Once every change is decided, Validate proves
 * the accepted ones in a sandbox; then they save as a named version.
 */
export default function ReviewChangesDrawer({
  open,
  env,
  canEdit = true,
  busy = false,
  rebuilding = false,
  onClose,
  onSaved,
  onOpenTab,
  children,
  sourceHold,
  addedSources = [],
}) {
  const flow = useDraftSaveFlow(env, { reviewEnabled: open });
  const reviewQuery = flow.reviewQuery;
  const review = flow.review;
  const { data: versions } = useEnvironmentVersions(env?.id, {
    enabled: open && Boolean(env?.versioning?.enabled),
  });
  const decide = useDecideChanges(env?.id);
  const resetDecide = decide.reset;
  // The name as the person typed it; until they do, the field follows the suggestion.
  const [typedName, setTypedName] = useState(null);
  const [discarding, setDiscarding] = useState(false);
  const [retrying, setRetrying] = useState(false);
  const [announced, setAnnounced] = useState("");
  const deciding = decide.isPending || retrying;
  const saveRef = useRef(null);
  const focusSave = useRef(false);

  const changes = review?.changes || [];
  const sourceFiles = addedSources.length
    ? changes.filter(
        (change) =>
          change.piece === "environment" &&
          change.kind === "file" &&
          [
            "reviewed-source.json",
            "sources/manifest.json",
            "sources/tested-agent.json",
          ].includes(change.key),
      )
    : [];
  const visibleChanges = changes.filter(
    (change) => !sourceFiles.includes(change),
  );
  const name =
    typedName ??
    (suggestedName(visibleChanges) ||
      (addedSources.length ? "Add source files" : ""));
  const kept = keptChanges(changes);
  const nameTooLong = name.trim().length > NAME_LIMIT;
  const names = recheckedKeys(changes);
  const line = saveLine(changes);
  // The hidden source files count as the one source change the drawer shows.
  const sourceUnit = sourceFiles.length > 0 && {
    decision: sourceFiles.every(
      (file) => file.decision === sourceFiles[0].decision,
    )
      ? sourceFiles[0].decision
      : undefined,
  };
  const counts = reviewCounts(
    sourceUnit ? [...visibleChanges, sourceUnit] : changes,
  );
  const piece = pieceOf(changes);
  const saved = versions?.defaults?.[piece];
  const savedLabel = saved?.label || "";
  const savedName = savedLabel && named(saved);
  // Where the server doesn't ask for Validate (checks can't run here), the reviewed changes save as they are.
  const direct = !flow.needsValidate;
  const ready = direct || Boolean(flow.canSaveValidated);

  // Accept all goes away once it's done; what's left to do is Validate or Save.
  useEffect(() => {
    if (!focusSave.current || counts.undecided) return;
    focusSave.current = false;
    saveRef.current?.focus();
  }, [counts.undecided]);
  // Saved or discarded, here or elsewhere: the next set of changes gets its own name.
  useEffect(() => {
    if (!flow.open) setTypedName(null);
  }, [flow.open]);
  // Clear a stale decision error once the drawer closes.
  useEffect(() => {
    if (!open) resetDecide?.();
  }, [open, resetDecide]);

  const sendDecisions = (decisions, targetReview = review) => {
    flow.clearRefusals();
    decide.reset?.();
    decide.mutate({
      expectedRevisions: Object.fromEntries(
        Object.entries(targetReview?.drafts ?? {}).map(([one, draft]) => [
          one,
          draft.revision,
        ]),
      ),
      decisions,
    });
  };

  const retryDecisions = async () => {
    const decisions = decide.variables?.decisions;
    if (retrying || !reviewQuery?.refetch) return;
    setRetrying(true);
    try {
      // Check what the server holds first: a write may have committed even if its reply was lost.
      const { data } = await reviewQuery.refetch();
      if (!data || !decisions) return;
      decide.reset?.();
      const undecided =
        data.counts?.undecided ?? reviewCounts(data.changes).undecided;
      if (!undecided && decisions.every((one) => one.remaining)) return;
      sendDecisions(decisions, data);
    } finally {
      setRetrying(false);
    }
  };

  const decideChange = (change, decision) => {
    const restored = change.decision === "rejected" && decision === "accepted";
    const said = restored ? COPY.announced.restored : COPY.announced[decision];
    setAnnounced(said(change.summary));
    sendDecisions([{ id: change.id, decision }]);
  };
  const acceptRemaining = () => {
    focusSave.current = Boolean(document.activeElement?.closest("button"));
    setAnnounced(COPY.allAccepted);
    sendDecisions([{ remaining: true, decision: "accepted" }]);
  };

  // The builder working or a rebuild running holds Validate, Save and Discard, as the bar does.
  const hold = busy
    ? DRAFTS_COPY.busy
    : rebuilding
      ? DRAFTS_COPY.errors.rebuild_running
      : null;
  let heldReason = null;
  if (hold) heldReason = hold;
  else if (sourceHold) heldReason = sourceHold;
  else if (counts.undecided) heldReason = COPY.saveWaiting(counts.undecided);
  else if (!counts.accepted) heldReason = COPY.saveAllRejected;
  else if (flow.stale) heldReason = flow.stale;
  else if (ready && flow.scenariosValidating)
    heldReason = COPY.scenariosValidating;
  else if (ready && nameTooLong) heldReason = COPY.nameTooLong(NAME_LIMIT);
  else if (ready && !direct && !name.trim()) heldReason = COPY.nameNeeded;

  // Before Validate, say what it proves; after, the state it reached.
  const note =
    !ready && !flow.validating && !heldReason && !flow.validationState
      ? COPY.validateFirst(names.length)
      : flow.validationNote;

  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const coversChat = useMediaQuery(useTheme().breakpoints.down("lg"));
  const openLink = (link, tab, change) => {
    if (link.kind !== "chat") {
      // A scenario edit opens that scenario, not just the tab you are already on.
      goTab(
        tab,
        change.kind === "scenario" && change.key
          ? { [SCENARIO_PARAM]: change.key }
          : undefined,
      );
      return;
    }
    if (coversChat) onClose?.();
    focusBuilderChat(link.messageId);
  };
  const goTab = (tab, extra) => {
    onClose?.();
    onOpenTab?.(tab, extra);
  };
  const save = () =>
    (direct ? flow.onSave : flow.onSaveValidated)(name, {
      onSuccess: (data) => {
        // The server lists every scenario not Active; one kept as written runs, and has no reason.
        const held = (data?.not_active ?? []).filter((one) => one.reason);
        const notActive = held.length;
        enqueueSnackbar(notActive ? COPY.notActive(notActive) : COPY.saved, {
          variant: notActive ? "warning" : "success",
        });
        setTypedName(null);
        onSaved?.({ name: name.trim() });
        onClose?.();
      },
    });
  const discard = () => {
    setDiscarding(false);
    flow.onDiscard({ onSuccess: () => onClose?.() });
  };

  let primary;
  if (flow.validating) {
    primary = (
      <Button
        size="small"
        variant="contained"
        disabled
        startIcon={<CircularProgress size={12} color="inherit" />}
      >
        {COPY.validating}
      </Button>
    );
  } else if (ready) {
    primary = (
      <HeldButton
        ref={saveRef}
        size="small"
        variant="contained"
        color="primary"
        reason={heldReason}
        disabled={flow.pending}
        onClick={save}
      >
        {COPY.save}
      </HeldButton>
    );
  } else {
    primary = (
      <HeldButton
        ref={saveRef}
        size="small"
        variant="contained"
        color="primary"
        reason={heldReason}
        disabled={flow.pending}
        onClick={flow.onValidate}
      >
        {COPY.validate}
      </HeldButton>
    );
  }

  const body = () => {
    if (reviewQuery?.isLoading) return <ContentSkeleton variant="rows" />;
    if (reviewQuery?.isError && !review) {
      return (
        <ErrorState
          title={COPY.loadError}
          detail={COPY.loadErrorBody}
          onRetry={() => reviewQuery.refetch()}
        />
      );
    }
    if (!changes.length && !addedSources.length) {
      return (
        <EmptyState
          variant="no-results"
          title={COPY.emptyTitle}
          description={COPY.emptyBody}
        />
      );
    }
    return (
      <Stack spacing={2}>
        {addedSources.length > 0 && (
          <Box component="section" aria-label="Sources added">
            <GroupHeading>Sources added</GroupHeading>
            <Box sx={cardSx}>
              {addedSources.map((source) => (
                <Box
                  key={source.source_id}
                  sx={{
                    px: 1.5,
                    py: 1,
                    "& + &": { borderTop: 1, borderColor: "divider" },
                  }}
                >
                  <Typography variant="body2">
                    {source.filename || "Source file"} added
                  </Typography>
                </Box>
              ))}
              {canEdit && sourceFiles.length > 0 && (
                <Stack direction="row" spacing={1} sx={{ px: 1.5, pb: 1 }}>
                  {["accepted", "rejected"].map((decision) => (
                    <Button
                      key={decision}
                      size="small"
                      disabled={
                        flow.validating ||
                        deciding ||
                        sourceFiles.every((file) => file.decision === decision)
                      }
                      onClick={() =>
                        sendDecisions(
                          sourceFiles.map(({ id }) => ({ id, decision })),
                        )
                      }
                    >
                      {decision === "accepted"
                        ? "Accept source changes"
                        : "Reject source changes"}
                    </Button>
                  ))}
                </Stack>
              )}
            </Box>
          </Box>
        )}
        {groupChanges(visibleChanges).map((group) => (
          <Box key={group.id} component="section" aria-label={group.label}>
            <GroupHeading>
              {COPY.groupTitle(group.label, group.changes.length)}
            </GroupHeading>
            <Box sx={cardSx}>
              {group.changes.map((change) => (
                <ChangeRow
                  key={change.id}
                  change={change}
                  changes={changes}
                  canEdit={canEdit && !flow.validating}
                  disabled={deciding}
                  onDecide={(decision) => decideChange(change, decision)}
                  onOpen={(link) =>
                    openLink(
                      link,
                      changeTab(change, group.tab, Boolean(env?.actorsTab)),
                      change,
                    )
                  }
                />
              ))}
            </Box>
          </Box>
        ))}
        {names.length > 0 && <RecheckCard names={names} />}
      </Stack>
    );
  };

  const showFooter = canEdit && changes.length > 0;
  const showDecideError = Boolean(decide.isError);
  const showRefreshError =
    !showDecideError && Boolean(reviewQuery?.isError && review);
  const inlineAlert = (showDecideError || showRefreshError) && (
    <Stack direction="row" alignItems="center" spacing={1} flexWrap="wrap">
      <Typography
        role="alert"
        sx={{ typography: "s3", color: "status.danger.fg", flex: 1 }}
      >
        {showDecideError ? decideErrorText(decide.error) : COPY.refreshError}
      </Typography>
      <Button
        size="small"
        color="inherit"
        disabled={deciding}
        onClick={
          showDecideError ? retryDecisions : () => reviewQuery?.refetch()
        }
        sx={{ color: "text.secondary", flexShrink: 0 }}
      >
        {COPY.retry}
      </Button>
    </Stack>
  );

  return (
    <SideDrawer open={open} onClose={onClose} width={640} beside>
      <Stack
        role="dialog"
        aria-label={COPY.title}
        sx={{ height: "100%", minHeight: 0 }}
      >
        <Box
          sx={{
            px: 2,
            py: 1.5,
            pr: 6,
            borderBottom: "1px solid",
            borderColor: "divider",
            flexShrink: 0,
          }}
        >
          <Typography
            component="h2"
            sx={{ typography: "m1", fontWeight: "fontWeightSemiBold" }}
          >
            {COPY.title}
          </Typography>
          {changes.length > 0 && (
            <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
              {COPY.subtitle(
                kept.length,
                counts.rejected,
                piece,
                savedName,
                savedLabel,
              )}
            </Typography>
          )}
        </Box>

        <Box role="status" sx={visuallyHidden}>
          {announced}
        </Box>
        <Box sx={{ flex: 1, minHeight: 0, overflow: "auto", px: 2, py: 2 }}>
          {children}
          {!showFooter && inlineAlert && (
            <Box sx={{ mb: 1.5 }}>{inlineAlert}</Box>
          )}
          {sourceHold && (
            <Typography role="status" variant="body2" sx={{ mb: 2 }}>
              {sourceHold}
            </Typography>
          )}
          {body()}
        </Box>

        {showFooter && (
          <Stack
            spacing={1}
            sx={{
              px: 2,
              py: 1.25,
              borderTop: "1px solid",
              borderColor: "divider",
              flexShrink: 0,
            }}
          >
            <Box>
              <Collapse
                in={ready}
                timeout={reduceMotion ? 0 : undefined}
                unmountOnExit
              >
                <Box sx={{ pb: 1 }}>
                  <TextField
                    size="small"
                    fullWidth
                    label={COPY.nameLabel(direct)}
                    placeholder={COPY.namePlaceholder}
                    value={name}
                    onChange={(event) => setTypedName(event.target.value)}
                    error={nameTooLong}
                    helperText={
                      nameTooLong ? COPY.nameTooLong(NAME_LIMIT) : undefined
                    }
                    inputProps={{ maxLength: NAME_LIMIT + 1 }}
                  />
                </Box>
              </Collapse>
              <Stack direction="row" alignItems="center" spacing={1}>
                <Typography
                  sx={{
                    typography: "s3",
                    color: counts.undecided
                      ? "text.secondary"
                      : "text.tertiary",
                    fontVariantNumeric: "tabular-nums",
                  }}
                >
                  {COPY.progress(counts)}
                </Typography>
                {counts.undecided > 0 && canEdit && (
                  <Button
                    size="small"
                    color="inherit"
                    disabled={deciding}
                    aria-busy={deciding || undefined}
                    startIcon={
                      deciding ? (
                        <CircularProgress size={12} color="inherit" />
                      ) : undefined
                    }
                    onClick={acceptRemaining}
                    sx={{ color: "text.secondary" }}
                  >
                    {deciding
                      ? COPY.accepting
                      : counts.undecided === counts.total
                        ? COPY.acceptAll
                        : COPY.acceptRemaining}
                  </Button>
                )}
              </Stack>
              {inlineAlert && <Box sx={{ mt: 0.75 }}>{inlineAlert}</Box>}
            </Box>
            {(flow.droppedScenarios?.length > 0 ||
              flow.keptAsWrittenScenarios?.length > 0) && (
              <Alert
                severity="warning"
                data-testid="validation-warnings"
                sx={{ py: 0.75, px: 1.25 }}
              >
                <Stack spacing={0.5}>
                  {flow.droppedScenarios?.length > 0 && (
                    <Typography
                      sx={{ typography: "s3", color: "text.primary" }}
                    >
                      {`Dropped during validation: ${flow.droppedScenarios.join(", ")}`}
                    </Typography>
                  )}
                  {flow.keptAsWrittenScenarios?.map((item) => (
                    <Typography
                      key={item.key}
                      sx={{ typography: "s3", color: "text.primary" }}
                    >
                      {`${item.key}: ${item.warningText}`}
                    </Typography>
                  ))}
                </Stack>
              </Alert>
            )}
            {(note || flow.error) && (
              <Typography
                role={flow.error ? "alert" : "status"}
                sx={{
                  typography: "s3",
                  color: flow.error ? "status.danger.fg" : "text.secondary",
                }}
              >
                {flow.error || note}
                {flow.failedScenarios?.length > 0 &&
                  `: ${flow.failedScenarios.join(", ")}`}
              </Typography>
            )}
            <Stack direction="row" alignItems="center" spacing={1.5}>
              <Button
                size="small"
                color="inherit"
                disabled={flow.pending || Boolean(hold)}
                onClick={() => setDiscarding(true)}
              >
                {COPY.discardAll}
              </Button>
              <OverflowTooltip title={COPY.saveLine(line)}>
                <Typography
                  noWrap
                  sx={{
                    typography: "s3",
                    color: "text.tertiary",
                    flex: 1,
                    minWidth: 0,
                  }}
                >
                  {kept.length > 0 && COPY.saveLine(line)}
                </Typography>
              </OverflowTooltip>
              {primary}
            </Stack>
          </Stack>
        )}
      </Stack>
      <ConfirmDialog
        open={discarding}
        onClose={() => setDiscarding(false)}
        title={COPY.discardTitle(changes.length)}
        content={COPY.discardBody(piece, savedName)}
        action={
          <Button
            size="small"
            variant="contained"
            color="error"
            onClick={discard}
          >
            {COPY.discard}
          </Button>
        }
      />
    </SideDrawer>
  );
}

ReviewChangesDrawer.propTypes = {
  sourceHold: PropTypes.string,
  addedSources: PropTypes.array,
  children: PropTypes.node,
  open: PropTypes.bool,
  env: PropTypes.shape({
    id: PropTypes.string,
    versioning: PropTypes.shape({ enabled: PropTypes.bool }),
    actorsTab: PropTypes.oneOf(["edit", "list"]),
  }),
  canEdit: PropTypes.bool,
  // The builder is working or still saving its last turn; holds Validate, Save and Discard.
  busy: PropTypes.bool,
  // A queued or running rebuild holds them too.
  rebuilding: PropTypes.bool,
  onClose: PropTypes.func,
  // ({ name }): the accepted changes were saved as a version.
  onSaved: PropTypes.func,
  // (tab id): show the tab that holds a change.
  onOpenTab: PropTypes.func,
};
