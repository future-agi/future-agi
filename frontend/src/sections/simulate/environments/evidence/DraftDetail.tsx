import { useState, type ReactNode } from "react";
import {
  Alert,
  Box,
  Button,
  Link,
  Stack,
  Table,
  TableBody,
  TableCell,
  TableRow,
  TextField,
  Tooltip,
  Typography,
} from "@mui/material";
import LoadingButton from "@mui/lab/LoadingButton";
import ContentSkeleton from "src/components/content-skeleton";
import Iconify from "src/components/iconify";
import ErrorState from "src/components/error-state";
import Section from "src/components/section";
import StatusBadge from "src/components/status-badge";
import { paths } from "src/routes/paths";
import {
  useEvidenceCase,
  useRejectCases,
  useUnrejectCases,
  type EvidenceCaseDetail,
  type EvidenceReview,
  type ReviewCase,
} from "src/api/simulate-environments/evidenceReview";
import { reproBadgeOf, shortSourceId } from "./draftGroups";
import { OBSERVE_KINDS, errorText, observeHref } from "./evidence.constants";
import { REVIEW_COPY, reasonText } from "./reviewCopy";

interface DraftDetailProps {
  envId: string;
  review: EvidenceReview;
  row: ReviewCase;
  canEdit: boolean;
  onRejected?: (row: ReviewCase) => void;
  onRestored?: () => void;
}

type Held = "present" | "partial" | "missing";
const heldOf = (status?: EvidenceCaseDetail["tool_inputs"]["status"]): Held =>
  status === "present"
    ? "present"
    : status === "partial" || status === "truncated"
      ? "partial"
      : "missing";
// The worse of two parts: inputs and outputs read as one row.
const worse = (a: Held, b: Held): Held =>
  a === "missing" || b === "missing"
    ? "missing"
    : a === "partial" || b === "partial"
      ? "partial"
      : "present";

const BODY = { typography: "s1", color: "text.secondary" };

function Block({ title, children }: { title: string; children: ReactNode }) {
  return (
    <Box sx={{ mt: 2.5 }}>
      <Section title={title}>
        <Stack spacing={0.75}>{children}</Stack>
      </Section>
    </Box>
  );
}

function Rows({ rows }: { rows: [ReactNode, ReactNode][] }) {
  return (
    <Table size="small">
      <TableBody>
        {rows.map(([left, right], index) => (
          <TableRow key={index}>
            <TableCell sx={{ width: 180, color: "text.secondary" }}>
              {left}
            </TableCell>
            <TableCell>{right}</TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  );
}

// Where the draft came from, with a way to open it: always a new tab, so the
// review stays.
function Origin({
  envId,
  review,
  row,
}: {
  envId: string;
  review: EvidenceReview;
  row: ReviewCase;
}) {
  const kind = review.source_kind;
  if (kind === "error_feed") {
    const unit = row.source_unit || "trace";
    const obsHref = observeHref(review.project_id, unit, {
      source_id: row.source_id,
    });
    const issueId = row.source_issue?.cluster_id;
    return (
      <>
        {issueId ? (
          <>
            {issueId}
            {" · "}
            <Link
              href={paths.dashboard.errorFeed.detail(issueId)}
              target="_blank"
              rel="noopener noreferrer"
              underline="always"
            >
              {REVIEW_COPY.openInErrorFeed}
            </Link>
            {" · "}
          </>
        ) : null}
        {REVIEW_COPY.source(unit, row.source_id)}
        {obsHref ? (
          <>
            {" · "}
            <Link
              href={obsHref}
              target="_blank"
              rel="noopener noreferrer"
              underline="always"
            >
              {REVIEW_COPY.openInObserve}
            </Link>
          </>
        ) : null}
      </>
    );
  }
  if (kind === "failing_case") {
    return (
      <>
        {[
          review.source_name || "Failing case",
          row.source_scenario_key || row.source_ref,
        ]
          .filter(Boolean)
          .join(" · ")}
        {" · "}
        <Link
          href={paths.dashboard.simulate.environments.workspaceTab(
            envId,
            "runs",
          )}
          target="_blank"
          rel="noopener noreferrer"
          underline="always"
        >
          {REVIEW_COPY.openInRun}
        </Link>
      </>
    );
  }
  if (OBSERVE_KINDS.has(kind)) {
    const href = observeHref(review.project_id, kind, {
      source_id: row.source_id,
    });
    return (
      <>
        {REVIEW_COPY.source(kind, row.source_id)}
        {href ? (
          <>
            {" · "}
            <Link
              href={href}
              target="_blank"
              rel="noopener noreferrer"
              underline="always"
            >
              {REVIEW_COPY.openInObserve}
            </Link>
          </>
        ) : null}
      </>
    );
  }
  if (kind === "dataset")
    return (
      <>
        {REVIEW_COPY.row(
          row.source_ref || row.source_id,
          review.source_name || "",
        )}
        {review.dataset_id ? (
          <>
            {" · "}
            <Link
              href={`${paths.dashboard.develop}/${review.dataset_id}?tab=data`}
              target="_blank"
              rel="noopener noreferrer"
              underline="hover"
            >
              {REVIEW_COPY.openInDataset}
            </Link>
          </>
        ) : null}
      </>
    );
  return <>{row.source_ref || row.name || shortSourceId(row.source_id)}</>;
}

function Sections({
  review,
  row,
  detail,
}: {
  review: EvidenceReview;
  row: ReviewCase;
  detail: EvidenceCaseDetail;
}) {
  const draft = detail.draft;
  const io = worse(
    heldOf(detail.tool_inputs?.status),
    heldOf(detail.tool_outputs?.status),
  );
  const evidence: [string, Held][] = [
    [REVIEW_COPY.evidenceRows.transcript, heldOf(detail.transcript?.status)],
    [REVIEW_COPY.evidenceRows.toolCalls, heldOf(detail.tool_calls?.status)],
    [REVIEW_COPY.evidenceRows.io, io],
    // No source records artifacts.
    [REVIEW_COPY.evidenceRows.artifacts, "missing"],
    [REVIEW_COPY.evidenceRows.state, heldOf(detail.starting_state?.status)],
  ];
  const actors = draft?.actors ?? [];
  // The seeded records, when the fixture is a record set; any other JSON names none.
  const fixture =
    draft?.fixture &&
    typeof draft.fixture === "object" &&
    !Array.isArray(draft.fixture)
      ? Object.keys(draft.fixture)
      : [];
  const checks = draft?.sub_goals ?? [];
  const repro = row.reproduction;
  const reproBadge = reproBadgeOf(row, review.source_kind);
  return (
    <>
      {repro && reproBadge ? (
        <Block title={REVIEW_COPY.reproductionHeading}>
          <Stack direction="row" spacing={1} alignItems="center">
            <StatusBadge
              role={reproBadge.role}
              label={reproBadge.label}
              size="sm"
            />
            {repro.trials > 0 &&
            repro.status !== "running" &&
            repro.status !== "pending" ? (
              <Typography sx={BODY}>
                {`${repro.failed} failed, ${repro.passed} passed${repro.errored ? `, ${repro.errored} errored` : ""} out of ${repro.trials} ${repro.trials === 1 ? "trial" : "trials"}.`}
              </Typography>
            ) : null}
          </Stack>
        </Block>
      ) : null}
      {row.shows ? (
        <Block title={REVIEW_COPY.recordShows}>
          {/* A value set before drafting, so a badge, not a control. */}
          <Tooltip title={REVIEW_COPY.showsTip}>
            <span data-testid="draft-shows">
              <StatusBadge
                role={
                  SHOWS_ROLE[row.shows as keyof typeof SHOWS_ROLE] ?? "neutral"
                }
                label={
                  REVIEW_COPY.shows[row.shows as keyof typeof SHOWS_ROLE] ??
                  row.shows
                }
                size="sm"
              />
            </span>
          </Tooltip>
        </Block>
      ) : null}

      <Block title={REVIEW_COPY.evidence}>
        <Rows
          rows={evidence.map(([label, held]) => [
            label,
            <Typography
              key={label}
              sx={{
                typography: "s1",
                color:
                  held === "missing" ? "status.warning.main" : "text.primary",
              }}
            >
              {REVIEW_COPY.partState[held]}
            </Typography>,
          ])}
        />
        <Typography sx={BODY}>
          {REVIEW_COPY.evidenceClassLine(
            REVIEW_COPY.evidenceClass[detail.evidence_class],
          )}
        </Typography>
      </Block>

      <Block title={REVIEW_COPY.startingData}>
        <Typography sx={BODY}>
          {detail.evidence_class === "observed"
            ? REVIEW_COPY.startingObserved
            : review.starting_data === "conversation" ||
                detail.evidence_class === "conversation"
              ? REVIEW_COPY.startingConversation
              : REVIEW_COPY.startingSynthetic}
        </Typography>
      </Block>

      {fixture.length || actors.length || detail.tools?.length ? (
        <Block title={REVIEW_COPY.records}>
          <Rows
            rows={[
              ...fixture.map((what): [ReactNode, ReactNode] => [
                REVIEW_COPY.record,
                REVIEW_COPY.seeded(what),
              ]),
              ...actors.map((actor): [ReactNode, ReactNode] => [
                REVIEW_COPY.person,
                REVIEW_COPY.actor(actor.id),
              ]),
              ...(detail.tools ?? []).map((tool): [ReactNode, ReactNode] => [
                REVIEW_COPY.tool,
                tool.in_world ? (
                  REVIEW_COPY.inWorld(tool.name)
                ) : (
                  <Typography
                    key={tool.name}
                    sx={{ typography: "s1", color: "status.warning.main" }}
                  >
                    {`${tool.name} · ${REVIEW_COPY.notInWorld}`}
                  </Typography>
                ),
              ]),
            ]}
          />
        </Block>
      ) : null}

      <Block title={REVIEW_COPY.personal}>
        {detail.redaction_counts?.length ? (
          <Rows
            rows={detail.redaction_counts.map((one): [ReactNode, ReactNode] => [
              `${REVIEW_COPY.entities[one.entity] ?? REVIEW_COPY.entities.other} · ${one.count}`,
              /^<[A-Z0-9_]+>$/.test(one.replacement)
                ? `${REVIEW_COPY.redacted} · ${one.replacement}`
                : `${REVIEW_COPY.fakeValue} · ${REVIEW_COPY.example(one.replacement)}`,
            ])}
          />
        ) : (
          <Typography sx={BODY}>{REVIEW_COPY.noPersonal}</Typography>
        )}
      </Block>

      {detail.notes?.happened ? (
        <Block title={REVIEW_COPY.happened}>
          <Typography sx={{ ...BODY, whiteSpace: "pre-wrap" }}>
            {detail.notes.happened}
          </Typography>
        </Block>
      ) : null}
      {draft?.tests ? (
        <Block title={REVIEW_COPY.shouldHappen}>
          <Typography sx={{ ...BODY, whiteSpace: "pre-wrap" }}>
            {draft.tests}
          </Typography>
        </Block>
      ) : null}

      {checks.length || review.suite ? (
        <Block title={REVIEW_COPY.checks}>
          {checks.map((check) => (
            <Stack
              key={check.name}
              direction="row"
              spacing={1}
              alignItems="center"
            >
              <Typography sx={{ typography: "s1", color: "text.primary" }}>
                {check.name}
              </Typography>
              <Typography sx={{ typography: "s3", color: "text.tertiary" }}>
                {check.critical ? REVIEW_COPY.critical : REVIEW_COPY.supporting}
              </Typography>
              {check.new ? (
                <StatusBadge
                  role="info"
                  label={REVIEW_COPY.newCheck}
                  size="sm"
                />
              ) : null}
            </Stack>
          ))}
          <Typography sx={BODY}>
            {review.suite
              ? REVIEW_COPY.suite(review.suite)
              : REVIEW_COPY.noSuite}
          </Typography>
        </Block>
      ) : null}

      {detail.notes?.assumptions?.length ? (
        <Block title={REVIEW_COPY.assumptions}>
          {detail.notes.assumptions.map((line, index) => (
            <Typography key={index} sx={BODY}>
              {line}
            </Typography>
          ))}
        </Block>
      ) : null}
    </>
  );
}

// C2's right pane: one draft, read when opened. Everything is read-only but
// "Remove", which rejects the draft with a reason kept in the import.
const SHOWS_ROLE = {
  failure: "danger",
  success: "success",
  partial: "warning",
} as const;

// Transient builder/model failures are retried by importing again, not by
// editing the environment's world.
const TRANSIENT_BLOCK_CODES: ReadonlySet<string> = new Set([
  "drafting_failed",
  "timed_out",
]);

export default function DraftDetail({
  envId,
  review,
  row,
  canEdit,
  onRejected,
  onRestored,
}: DraftDetailProps) {
  const detail = useEvidenceCase(envId, review.id, row.id);
  const reject = useRejectCases(envId, review.id);
  const unreject = useUnrejectCases(envId, review.id);
  const [rejecting, setRejecting] = useState(false);
  const [reason, setReason] = useState("");
  const removable =
    canEdit && (row.status === "drafted" || row.status === "blocked");
  const restorable = canEdit && row.status === "rejected";

  const onReject = () =>
    reject.mutate(
      { case_ids: [row.id], reason: reason.trim() },
      {
        onSuccess: () => {
          setRejecting(false);
          setReason("");
          onRejected?.(row);
        },
      },
    );

  const onRestore = () =>
    unreject.mutate(
      { case_ids: [row.id] },
      {
        onSuccess: () => onRestored?.(),
      },
    );

  return (
    <Box sx={{ p: 2.5 }} data-testid={`draft-detail-${row.id}`}>
      <Stack direction="row" alignItems="flex-start" spacing={1}>
        <Box sx={{ flex: 1, minWidth: 0 }}>
          <Typography sx={{ typography: "m3", fontWeight: "fontWeightMedium" }}>
            {row.scenario_name ||
              detail.data?.draft?.name ||
              row.name ||
              shortSourceId(row.source_id)}
          </Typography>
          <Typography
            component="div"
            sx={{ typography: "s3", color: "text.tertiary" }}
          >
            <Origin envId={envId} review={review} row={row} />
          </Typography>
        </Box>
        {removable && !rejecting ? (
          <Button variant="outlined"
            size="small"
            sx={{ color: "text.secondary" }}
            onClick={() => setRejecting(true)}
          >
            {REVIEW_COPY.remove}
          </Button>
        ) : null}
        {restorable ? (
          <LoadingButton
            size="small"
            variant="outlined"
            loading={unreject.isPending}
            onClick={onRestore}
          >
            {REVIEW_COPY.undoRemove}
          </LoadingButton>
        ) : null}
      </Stack>

      {rejecting ? (
        <Stack spacing={1} sx={{ mt: 1.5 }}>
          <TextField
            size="small"
            autoFocus
            value={reason}
            onChange={(event) => setReason(event.target.value)}
            placeholder={REVIEW_COPY.rejectPlaceholder}
            inputProps={{
              maxLength: 255,
              "aria-label": REVIEW_COPY.rejectPlaceholder,
            }}
          />
          <Stack direction="row" spacing={1} justifyContent="flex-end">
            <Button
              size="small"
              onClick={() => setRejecting(false)}
              sx={{ color: "text.secondary" }}
            >
              {REVIEW_COPY.cancel}
            </Button>
            <LoadingButton
              size="small"
              variant="outlined"
              disabled={!reason.trim()}
              loading={reject.isPending}
              onClick={onReject}
            >
              {REVIEW_COPY.rejectDraft}
            </LoadingButton>
          </Stack>
          {reject.error ? (
            <Alert severity="error">{errorText(reject.error)}</Alert>
          ) : null}
        </Stack>
      ) : null}

      {row.status === "blocked" ? (
        <Alert
          severity="warning"
          sx={{ mt: 1.5 }}
          action={
            !TRANSIENT_BLOCK_CODES.has(row.reason_code) ? (
              <Link
                color="inherit"
                href={paths.dashboard.simulate.environments.workspaceTab(
                  envId,
                  "world",
                )}
                target="_blank"
                rel="noopener noreferrer"
                underline="always"
                typography="s2"
                sx={{ display: "inline-flex", alignItems: "center", gap: 0.5 }}
              >
                {REVIEW_COPY.updateEnvironment}
                <Iconify icon="solar:arrow-right-up-linear" width={14} />
              </Link>
            ) : undefined
          }
        >
          {reasonText(row.reason_code)}
        </Alert>
      ) : null}
      {row.status === "rejected" && row.reason ? (
        <Alert severity="info" sx={{ mt: 1.5 }}>
          {row.reason}
        </Alert>
      ) : null}
      {unreject.error ? (
        <Alert severity="error" sx={{ mt: 1.5 }}>
          {errorText(unreject.error)}
        </Alert>
      ) : null}

      {detail.isLoading ? (
        <ContentSkeleton variant="rows" rows={6} sx={{ mt: 2 }} />
      ) : null}
      {detail.error ? (
        <ErrorState
          title={REVIEW_COPY.caseLoadError}
          onRetry={() => detail.refetch()}
          sx={{ mt: 2 }}
        />
      ) : null}
      {detail.data ? (
        <Sections review={review} row={row} detail={detail.data} />
      ) : null}
    </Box>
  );
}
