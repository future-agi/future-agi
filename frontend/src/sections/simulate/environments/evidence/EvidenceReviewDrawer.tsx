import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Link,
  Stack,
  Tooltip,
  Typography,
} from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";
import { useQueryClient } from "@tanstack/react-query";
import { useSnackbar, type OptionsObject, type SnackbarKey } from "notistack";
import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import { ConfirmDialog } from "src/components/custom-dialog";
import ErrorState from "src/components/error-state";
import SelectionBar from "src/components/selection-bar";
import { CAPABILITY, useFeatureAllowed } from "src/hooks/useCapabilities";
import { fToNow } from "src/utils/format-time";
import { useAddEvidenceCases } from "src/api/simulate-environments/evidenceImports";
import {
  draftingLeft,
  evidenceReviewKey,
  runnableCases,
  useEvidenceReview,
  useMergeCases,
  useUnrejectCases,
  type EvidenceReview,
  type ReviewCase,
} from "src/api/simulate-environments/evidenceReview";
import { useDrafts } from "src/api/simulate-environments/versions";
import SideDrawer from "../components/SideDrawer";
import useSimulationAccess from "../hooks/useSimulationAccess";
import { WORKSPACE_COPY } from "../workspace/workspace.constants";
import DraftDetail from "./DraftDetail";
import DraftList from "./DraftList";
import { PAGE_ROWS, baselineHref, mergeSets } from "./draftGroups";
import EpochStatus from "./EpochStatus";
import RunEpochConfirm from "./RunEpochConfirm";
import { EVIDENCE_COPY, errorText } from "./evidence.constants";
import { REVIEW_COPY } from "./reviewCopy";
import WaitingToDraft from "./WaitingToDraft";

interface EvidenceReviewDrawerProps {
  envId: string;
  importId?: string | null;
  open?: boolean;
  onClose?: () => void;
}

// A drafted case is open first; else a blocked one, whose reason is the news.
const firstOpen = (cases: ReviewCase[]) =>
  (cases.find((one) => one.status === "drafted") ?? cases[0])?.id ?? null;

// The notice for evidence that is not plainly production: a Simulator's
// calls, or transcripts and rows nobody marked as production.
function Provenance({ review }: { review: EvidenceReview }) {
  const kind = review.source_kind;
  let text: string | null = null;
  if (review.simulated) text = EVIDENCE_COPY.simulatedNotice(kind);
  else if (kind === "transcript")
    text = EVIDENCE_COPY.transcriptNotice(Boolean(review.production));
  else if (kind === "dataset")
    text = EVIDENCE_COPY.datasetNotice(Boolean(review.production));
  if (!text) return null;
  return (
    <Alert
      severity="info"
      sx={{ mx: 2.5, mt: 1.5 }}
      data-testid="evidence-provenance"
    >
      {text}
    </Alert>
  );
}

// Top, not the provider's bottom-right: there toasts cover this drawer's
// footer CTAs ("Add N to the suite" / "Add & run Epoch"), and hovering them
// to click pauses their auto-hide.
const REVIEW_TOAST_ANCHOR = {
  vertical: "top",
  horizontal: "center",
} as const;

// C2, the import review: drafts on the left, one draft on the right, and the
// add at the foot. Drafts join the list as each batch of 20 finishes. Every
// source link opens a new tab; Run Epoch keeps the review open.
export default function EvidenceReviewDrawer({
  envId,
  importId,
  open = false,
  onClose = () => {},
}: EvidenceReviewDrawerProps) {
  const { enqueueSnackbar, closeSnackbar } = useSnackbar();
  const statusToastKeyRef = useRef<SnackbarKey | null>(null);
  const showReviewToast = useCallback(
    (
      message: string,
      options: OptionsObject & { dismissOnClose?: boolean } = {},
    ) => {
      const { dismissOnClose = true, ...snackbarOptions } = options;
      if (statusToastKeyRef.current != null) {
        closeSnackbar(statusToastKeyRef.current);
        statusToastKeyRef.current = null;
      }
      const key = enqueueSnackbar(message, {
        ...snackbarOptions,
        anchorOrigin: REVIEW_TOAST_ANCHOR,
      });
      if (dismissOnClose) {
        statusToastKeyRef.current = key;
      }
    },
    [closeSnackbar, enqueueSnackbar],
  );
  useEffect(() => {
    if (!open && statusToastKeyRef.current != null) {
      closeSnackbar(statusToastKeyRef.current);
      statusToastKeyRef.current = null;
    }
  }, [open, closeSnackbar]);
  useEffect(
    () => () => {
      if (statusToastKeyRef.current != null) {
        closeSnackbar(statusToastKeyRef.current);
        statusToastKeyRef.current = null;
      }
    },
    [closeSnackbar],
  );
  const queryClient = useQueryClient();
  const { canEdit } = useSimulationAccess();
  const epochFeature = useFeatureAllowed(CAPABILITY.FIX_MY_AGENT);
  const review = useEvidenceReview(envId, importId, { enabled: open });
  const { data: drafts } = useDrafts(envId, { enabled: open });
  const add = useAddEvidenceCases(envId, importId);
  const merge = useMergeCases(envId, importId as string);
  const unreject = useUnrejectCases(envId, importId as string);
  const [openId, setOpenId] = useState<string | null>(null);
  // Every drawn draft is in the add until unticked, new ones included. One the
  // list does not draw joins only through "Select all N drafts".
  const [unticked, setUnticked] = useState<Set<string>>(new Set());
  const [shownRows, setShownRows] = useState(PAGE_ROWS);
  const [allPicked, setAllPicked] = useState(false);
  const [confirming, setConfirming] = useState(false);
  // The merge waiting for its confirm: it can't be undone.
  const [mergeAsk, setMergeAsk] = useState<ReviewCase[][] | null>(null);

  const data = review.data;
  const cases = useMemo(() => data?.cases ?? [], [data]);
  const drafted = useMemo(() => runnableCases(cases), [cases]);
  const tickable = useMemo(
    () => new Set(drafted.map((one) => one.id)),
    [drafted],
  );
  const shownIds = useMemo(
    () => new Set(cases.slice(0, shownRows).map((one) => one.id)),
    [cases, shownRows],
  );
  const hiddenDrafts = drafted.filter((one) => !shownIds.has(one.id)).length;
  const ticked = useMemo(
    () =>
      new Set(
        drafted
          .filter(
            (one) =>
              !unticked.has(one.id) && (allPicked || shownIds.has(one.id)),
          )
          .map((one) => one.id),
      ),
    [drafted, unticked, allPicked, shownIds],
  );
  const suggestions = useMemo(() => mergeSets(drafted), [drafted]);
  const running = draftingLeft(data) > 0;
  const k = ticked.size;
  const selectedFailingCount = useMemo(
    () =>
      drafted.filter(
        (one) =>
          ticked.has(one.id) &&
          one.shows !== "success" &&
          one.reproduction?.status !== "not_reproduced",
      ).length,
    [drafted, ticked],
  );
  const totalFailingDrafts = useMemo(
    () =>
      drafted.filter(
        (one) =>
          one.shows !== "success" &&
          one.reproduction?.status !== "not_reproduced",
      ).length,
    [drafted],
  );
  // Q5 / B4: hide "Add N and run Epoch" when fewer than 3 failing cases are
  // selected (unless a backend epoch_blocker is active or 3+ drafts exist and
  // the user simply hasn't ticked any yet).
  const showEpochButton =
    Boolean(data?.epoch_blocker) ||
    (k === 0 ? totalFailingDrafts >= 3 : selectedFailingCount >= 3);
  const missingForEpoch = Math.max(3 - selectedFailingCount, 0);
  const beside = Boolean((drafts as { any?: boolean } | undefined)?.any);
  const opened = cases.find((one) => one.id === openId) ?? null;

  useEffect(() => {
    if (!data) return;
    if (!openId || !cases.some((one) => one.id === openId))
      setOpenId(firstOpen(cases));
  }, [data, cases, openId]);

  const refresh = () =>
    queryClient.invalidateQueries({
      queryKey: evidenceReviewKey(envId, importId),
    });

  const toggle = (id: string) =>
    setUnticked((current) => {
      const next = new Set(current);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const onAdd = () => {
    const caseIds = [...ticked];
    add.mutate(
      { caseIds, drafts },
      {
        onSuccess: (answer: { saved?: boolean }) => {
          refresh();
          showReviewToast(
            answer?.saved
              ? EVIDENCE_COPY.added_(caseIds.length)
              : EVIDENCE_COPY.addedToDraft(caseIds.length),
            { variant: "success", dismissOnClose: false },
          );
        },
      },
    );
  };

  const merging = mergeAsk?.reduce((sum, set) => sum + set.length, 0) ?? 0;
  // A refused merge stays in the confirm, which shows merge.error.
  const onMerge = async () => {
    if (!mergeAsk) return;
    try {
      for (const set of mergeAsk)
        await merge.mutateAsync({
          case_ids: set.map((one) => one.id),
          keep: set[0].id,
        });
    } catch {
      return;
    }
    setMergeAsk(null);
    showReviewToast(REVIEW_COPY.merged(merging), { variant: "success" });
  };
  const askMerge = (sets: ReviewCase[][]) => {
    merge.reset();
    setMergeAsk(sets);
  };

  // The baseline's run has no page id at first: the Epoch block links it
  // once a later read carries it.
  const onStarted = (next: EvidenceReview) => {
    setConfirming(false);
    const href = baselineHref(envId, next);
    showReviewToast(REVIEW_COPY.epochStarted(k), {
      variant: "success",
      dismissOnClose: false,
      ...(href
        ? {
            action: (
              <Link
                color="inherit"
                href={href}
                target="_blank"
                rel="noopener noreferrer"
                underline="always"
                typography="s2"
                sx={{ display: "inline-flex", alignItems: "center", gap: 0.5 }}
              >
                {REVIEW_COPY.viewRun}
                <Iconify icon="solar:arrow-right-up-linear" width={14} />
              </Link>
            ),
          }
        : {}),
    });
  };

  // One reason per disabled button. The backend's refusal comes before
  // "tick one": after an Epoch nothing is left to tick, and its message says
  // what to do next.
  const viewer = canEdit ? null : WORKSPACE_COPY.viewer.scenarios;
  const tickOne = k === 0 ? REVIEW_COPY.tickOne : null;
  const addReason = viewer ?? tickOne;
  const epochReason =
    viewer ??
    (!epochFeature.allowed
      ? REVIEW_COPY.noEpoch
      : running
        ? REVIEW_COPY.waitDrafting
        : data?.epoch_blocker?.message || tickOne);

  const kind = data?.source_kind ?? "session";
  const addButtonVariant = showEpochButton ? "outlined" : "contained";
  return (
    <SideDrawer open={open} onClose={onClose} width={960}>
      <Stack sx={{ height: "100%" }} data-testid="evidence-review">
        <Box
          sx={{
            px: 2.5,
            py: 2,
            pr: 6,
            borderBottom: 1,
            borderColor: "divider",
          }}
        >
          <Typography sx={{ typography: "m2", fontWeight: 600 }}>
            {REVIEW_COPY.title}
          </Typography>
          {data ? (
            <Typography sx={{ typography: "s2", color: "text.tertiary" }}>
              {REVIEW_COPY.subtitle(
                data.progress.total,
                kind,
                fToNow(data.created_at),
                data.source_name,
              )}
            </Typography>
          ) : null}
        </Box>

        {review.isLoading ? (
          <ContentSkeleton
            variant="rows"
            rows={4}
            label={EVIDENCE_COPY.loading}
            sx={{ m: 2.5 }}
          />
        ) : null}
        {review.error ? (
          <ErrorState
            title={
              (review.error as { statusCode?: number })?.statusCode === 404
                ? EVIDENCE_COPY.notFound
                : EVIDENCE_COPY.loadError
            }
            onRetry={() => review.refetch()}
            sx={{ m: 2.5 }}
          />
        ) : null}

        {data ? (
          <>
            <Provenance review={data} />
            <EpochStatus envId={envId} review={data} />
            <WaitingToDraft
              envId={envId}
              importId={importId as string}
              review={data}
              refused={viewer}
            />
            {data.reproducing ? (
              <Alert
                severity="info"
                sx={{ mx: 2.5, mt: 1.5 }}
                data-testid="evidence-reproducing-banner"
              >
                {REVIEW_COPY.reproducingBanner(
                  data.reproduce_progress?.done ?? 0,
                  data.reproduce_progress?.total ?? drafted.length,
                  data.reproduce_trials ?? 1,
                )}
              </Alert>
            ) : null}
            {data.progress.blocked > 0 ? (
              <Alert
                severity="warning"
                sx={{ mx: 2.5, mt: 1.5 }}
                data-testid="blocked-callout"
              >
                {REVIEW_COPY.blockedCallout(data.progress.blocked)}
              </Alert>
            ) : null}
            {/* On a phone the drafts stand above the open one, not beside it. */}
            <Stack
              direction={{ xs: "column", md: "row" }}
              sx={{ flex: 1, minHeight: 0, mt: 1.5 }}
            >
              <Box
                sx={{
                  width: { xs: "100%", md: 360 },
                  maxHeight: { xs: "40%", md: "none" },
                  flexShrink: 0,
                  borderRight: { xs: 0, md: 1 },
                  borderTop: 1,
                  borderColor: "divider",
                  overflow: "auto",
                }}
              >
                {canEdit && k >= 2 ? (
                  <SelectionBar
                    count={k}
                    noun="draft"
                    actions={[
                      {
                        label: REVIEW_COPY.mergeTicked(k),
                        icon: "solar:layers-minimalistic-linear",
                        disabled: merge.isPending,
                        onClick: () =>
                          askMerge([
                            drafted.filter((one) => ticked.has(one.id)),
                          ]),
                      },
                    ]}
                    onCancel={() => {
                      setAllPicked(false);
                      setUnticked(new Set(drafted.map((one) => one.id)));
                    }}
                    sx={{ m: 1 }}
                  />
                ) : null}
                <DraftList
                  kind={kind}
                  cases={cases}
                  ticked={ticked}
                  tickable={tickable}
                  batchSize={data.progress.batch_size}
                  shownRows={shownRows}
                  onShowMore={() => setShownRows((n) => n + PAGE_ROWS)}
                  openId={openId}
                  drafting={running}
                  canEdit={canEdit}
                  suggestions={suggestions}
                  merging={merge.isPending}
                  onToggle={toggle}
                  onOpen={setOpenId}
                  onMergeSuggested={() => askMerge(suggestions)}
                />
              </Box>
              <Box
                sx={{
                  flex: 1,
                  minWidth: 0,
                  overflow: "auto",
                  borderTop: 1,
                  borderColor: "divider",
                }}
              >
                {opened ? (
                  <DraftDetail
                    key={opened.id}
                    envId={envId}
                    review={data}
                    row={opened}
                    canEdit={canEdit}
                    onRejected={(rejectedRow) =>
                      showReviewToast(REVIEW_COPY.rejected, {
                        variant: "info",
                        action: (snackbarKey) => (
                          <Button
                            color="inherit"
                            size="small"
                            disabled={unreject.isPending}
                            onClick={() => {
                              closeSnackbar(snackbarKey);
                              unreject.mutate(
                                { case_ids: [rejectedRow.id] },
                                {
                                  onSuccess: () =>
                                    showReviewToast(REVIEW_COPY.restored, {
                                      variant: "success",
                                    }),
                                  onError: (err) =>
                                    showReviewToast(errorText(err), {
                                      variant: "error",
                                    }),
                                },
                              );
                            }}
                          >
                            {REVIEW_COPY.undoRemove}
                          </Button>
                        ),
                      })
                    }
                    onRestored={() =>
                      showReviewToast(REVIEW_COPY.restored, {
                        variant: "success",
                      })
                    }
                  />
                ) : (
                  <Typography
                    sx={{ typography: "s1", color: "text.tertiary", p: 2.5 }}
                  >
                    {REVIEW_COPY.pickOne}
                  </Typography>
                )}
              </Box>
            </Stack>
            {add.error ? (
              <Alert severity="error" sx={{ mx: 2.5, mb: 1 }}>
                {errorText(add.error)}
              </Alert>
            ) : null}
            <Stack
              direction="row"
              alignItems="center"
              spacing={1}
              data-testid="evidence-review-footer"
              sx={{
                px: 2.5,
                py: 1.5,
                borderTop: 1,
                borderColor: "divider",
                flexShrink: 0,
              }}
            >
              <Box sx={{ flex: 1, minWidth: 0 }}>
                <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                  {REVIEW_COPY.selected(k, drafted.length)}
                  {!showEpochButton &&
                  !data.epoch &&
                  missingForEpoch > 0 &&
                  k > 0 &&
                  selectedFailingCount !== k
                    ? ` (${selectedFailingCount} failing)`
                    : ""}
                </Typography>
                {!showEpochButton && !data.epoch && missingForEpoch > 0 ? (
                  <Typography
                    sx={{ typography: "s3", color: "text.tertiary" }}
                    data-testid="epoch-min-hint"
                  >
                    {REVIEW_COPY.epochMinCases(missingForEpoch)}
                  </Typography>
                ) : null}
              </Box>
              {canEdit && hiddenDrafts > 0 ? (
                <Button
                  size="small"
                  variant="text"
                  onClick={() => setAllPicked((all) => !all)}
                >
                  {allPicked
                    ? REVIEW_COPY.selectShown
                    : REVIEW_COPY.selectAll(drafted.length)}
                </Button>
              ) : null}
              <Tooltip title={addReason ?? ""}>
                <span>
                  <LoadingButton
                    size="small"
                    variant={addButtonVariant}
                    color="primary"
                    disabled={Boolean(addReason)}
                    loading={add.isPending}
                    onClick={onAdd}
                  >
                    {beside
                      ? REVIEW_COPY.addBeside(k)
                      : REVIEW_COPY.addClean(k)}
                  </LoadingButton>
                </span>
              </Tooltip>
              {showEpochButton ? (
                <Tooltip title={epochReason ?? ""}>
                  <span>
                    <Button
                      size="small"
                      variant="contained"
                      color="primary"
                      disabled={Boolean(epochReason)}
                      onClick={() => setConfirming(true)}
                    >
                      {REVIEW_COPY.addAndRun(k)}
                    </Button>
                  </span>
                </Tooltip>
              ) : null}
            </Stack>
          </>
        ) : null}
      </Stack>
      {mergeAsk ? (
        <ConfirmDialog
          open
          onClose={() => setMergeAsk(null)}
          closeDisabled={merge.isPending}
          title={REVIEW_COPY.mergeConfirmTitle(merging)}
          content={
            <Stack spacing={1.5}>
              <Typography sx={{ typography: "s1", color: "text.secondary" }}>
                {REVIEW_COPY.mergeConfirmBody(mergeAsk.length)}
              </Typography>
              {merge.error ? (
                <Alert severity="error">{errorText(merge.error)}</Alert>
              ) : null}
            </Stack>
          }
          action={
            <LoadingButton
              variant="contained"
              color="primary"
              loading={merge.isPending}
              onClick={onMerge}
            >
              {REVIEW_COPY.mergeConfirm(merging)}
            </LoadingButton>
          }
        />
      ) : null}
      {confirming && data?.epoch_defaults && importId ? (
        <RunEpochConfirm
          envId={envId}
          importId={importId}
          caseIds={[...ticked]}
          defaults={data.epoch_defaults}
          onClose={() => setConfirming(false)}
          onStarted={onStarted}
        />
      ) : null}
    </SideDrawer>
  );
}
