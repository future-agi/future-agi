import { useEffect, useState } from 'react';
import PropTypes from 'prop-types';
import { Link as RouterLink } from 'react-router-dom';
import { Alert, Button, Link, Stack, TextField, Typography } from '@mui/material';
import { enqueueSnackbar } from 'notistack';
import ModalWrapper from 'src/components/ModalWrapper/ModalWrapper';
import ContentSkeleton from 'src/components/content-skeleton';
import ErrorState from 'src/components/error-state';
import StatusBadge from 'src/components/status-badge';
import { paths } from 'src/routes/paths';
import { getSkillErrorCode, isDefiniteRejection } from 'src/api/skills/operation-errors';
import { useReviewOptions } from 'src/api/skills/review-authoring';
import { useCheckRollbackOutcome, useLabelRollbackPreview, useRollbackLabel, useRollbackSubmission } from 'src/api/skills/rollback';
import IdentityChip from '../components/IdentityChip';
import OperationFeedback from '../components/OperationFeedback';
import PeoplePicker from '../components/PeoplePicker';
import { recipientsOf } from '../utils/conclusions';
import {
  ROLLBACK_AFTER, ROLLBACK_AGAIN, ROLLBACK_CHANGED, ROLLBACK_CHANGED_CHECK_FIRST, ROLLBACK_CHECK_FAILED, ROLLBACK_CHECK_STATUS,
  ROLLBACK_LOADING, ROLLBACK_NOTE_LABEL, ROLLBACK_NOT_APPLIED, ROLLBACK_NOW, ROLLBACK_OPEN_REQUEST, ROLLBACK_PREVIEW_ERROR,
  ROLLBACK_RELOAD, ROLLBACK_REQUEST_NOT_FOUND, ROLLBACK_REVIEWER_LABEL, ROLLBACK_REVIEW_AGAIN, ROLLBACK_SEND_AGAIN, ROLLBACK_STALE,
  ROLLBACK_TITLE, VERDICT_TEXT, consequenceText, requestRollbackTo, rollBackTo, rollbackProtectedNote, rollbackReason,
  rollbackRequested, rollbackSummary, rolledBack, verdictText,
} from './runtimeCopy';

// Codes that mean the label, its release policy or the reviewed packet changed
// since the preview loaded. The dialog asks for an explicit reload; it never
// swaps the reviewed preview silently.
const STALE = new Set(['rollback_stale', 'label_conflict', 'release_conflict', 'review_stale', 'candidate_changed', 'release_request_required']);

// Everything the operator reviewed and the send depends on. If any of it
// changes on a refetch, sending waits for an explicit review of the new state.
const reviewIdentity = (preview) =>
  preview
    ? JSON.stringify([
        preview.eventId, preview.label, preview.path, preview.canRollback,
        preview.from?.version, preview.from?.digest, preview.to?.version, preview.to?.digest,
        preview.expectedVersion, preview.releaseRevision, preview.release?.fingerprint ?? null,
      ])
    : null;

// A send whose result never arrived (timeout, lost response, server error) may
// have been applied. Only a read can tell; it is never answered by sending again.
function outcomeUnknown(error) {
  if (!error) return false;
  const code = getSkillErrorCode(error);
  if (error.uncertain === true || ['uncertain_outcome', 'outcome_unknown'].includes(code)) return true;
  if (code === 'retryable_transport' || error.requestSent === false) return false;
  return !isDefiniteRejection(error);
}

function VersionLine({ title, side }) {
  return (
    <Stack direction="row" spacing={1} alignItems="center" useFlexGap sx={{ flexWrap: 'wrap' }}>
      <Typography variant="s1">{`${title}: v${side.version}`}</Typography>
      <IdentityChip value={side.digest} label={`v${side.version} digest`} inline />
    </Stack>
  );
}
VersionLine.propTypes = { title: PropTypes.string.isRequired, side: PropTypes.shape({ version: PropTypes.number, digest: PropTypes.string }).isRequired };

// A reopened dialog that finds an unresolved send from an earlier opening has
// no mutation error of its own; it reports the same unknown outcome.
const RESUMED_UNKNOWN = Object.freeze({ uncertain: true, code: 'outcome_unknown' });
// Check results that settle what became of the last send.
const SETTLED_CHECKS = new Set(['applied', 'requested', 'not_applied', 'not_found']);

function RollbackForm({ onClose, skillId, move }) {
  const label = move.label || 'production';
  const preview = useLabelRollbackPreview(skillId, { label, eventId: move.eventId });
  // A send whose outcome is still unknown outlives this dialog. Reopening the
  // same move resumes it, with its original key, instead of starting fresh.
  const submission = useRollbackSubmission(skillId, { label, eventId: move.eventId });
  const [resumed] = useState(() => submission.read());
  // A failed refetch keeps the last data beside the error. That preview no
  // longer describes the label, so it is neither shown nor sent.
  const live = preview.isError ? undefined : preview.data;
  // The preview the operator reviewed. A refetch (on focus, or after another
  // send) never replaces it: a change blocks sending until it is reviewed.
  const [reviewed, setReviewed] = useState(() => resumed?.preview ?? null);
  useEffect(() => {
    if (!reviewed && live) setReviewed(live);
  }, [reviewed, live]);
  const data = preview.isError ? undefined : reviewed ?? live;
  const changed = Boolean(reviewed && live && reviewIdentity(live) !== reviewIdentity(reviewed));
  const review = data?.path === 'release_request';
  const options = useReviewOptions('skill', skillId, review && data.canRollback ? data.to.versionId : undefined);
  const reviewers = recipientsOf(options.data);
  const rollback = useRollbackLabel(skillId);
  const check = useCheckRollbackOutcome(skillId);
  const [note, setNote] = useState(() => resumed?.note ?? '');
  const [reviewer, setReviewer] = useState(() => resumed?.recipientIds?.[0] ?? '');
  const [sent, setSent] = useState(null);
  // One key per reviewed preview, changed only when the operator reviews a
  // new one. Every send of that preview, retries included, reuses it.
  const [idempotencyKey, setIdempotencyKey] = useState(() => resumed?.idempotencyKey ?? crypto.randomUUID());
  // The exact last send (body inputs and key), kept until its outcome is known.
  const [submitted, setSubmitted] = useState(() => resumed);
  // True until this dialog sends again: the resumed send's outcome is unknown.
  const [carried, setCarried] = useState(() => Boolean(resumed));
  // What the last status check found, or 'failed' when the check itself failed.
  const [checked, setChecked] = useState(null);

  const sendError = rollback.error ?? (carried ? RESUMED_UNKNOWN : null);
  const code = getSkillErrorCode(rollback.error);
  const stale = Boolean(rollback.error) && STALE.has(code);
  const checkState = checked === 'failed' ? null : checked?.state;
  const checkFailed = checked === 'failed';
  const unknown = Boolean(submitted) && !stale && outcomeUnknown(sendError);
  // The last send may still be committing, or may have committed: its key
  // and body must be kept, and nothing may start a fresh send.
  const unresolved = rollback.isPending || (unknown && !SETTLED_CHECKS.has(checkState));
  // The one guard for every button that writes: the reviewed preview must
  // still be the live one, this caller must be allowed to send it, and no
  // other send of it may be in flight.
  const writable = Boolean(data?.canRollback && !preview.isError && !changed && !stale && !sent && !rollback.isPending);
  // While the last send may have been applied, the main action stays off:
  // "Check status" reads, and only an explicit "send again" writes.
  const ready = writable && !unknown && (!review || Boolean(reviewer));
  // A second send of the exact same body and key.
  const canResend = writable && Boolean(submitted);

  const startReview = (next) => {
    // An in-flight or unresolved send keeps its key until its outcome is read.
    if (unresolved) return;
    rollback.reset();
    check.reset();
    setChecked(null);
    setSubmitted(null);
    setCarried(false);
    submission.clear();
    setReviewed(next ?? null);
    setIdempotencyKey(crypto.randomUUID());
  };
  const reload = async () => {
    if (unresolved) return;
    const result = await preview.refetch();
    startReview(result?.isError ? null : result?.data);
  };
  const finish = (result, input, recipientIds = input.recipientIds) => {
    submission.clear();
    setCarried(false);
    if (result.path === 'release_request') {
      setSent({ ...result.request, reviewerId: recipientIds?.[0] });
      return;
    }
    enqueueSnackbar(rolledBack({ label, version: input.preview.to.version }), { variant: 'success' });
    onClose();
  };
  const send = async (input) => {
    if (rollback.isPending) return;
    setSubmitted(input);
    setCarried(false);
    // Remembered before the request leaves, so closing the dialog mid-flight
    // still resumes this key on reopening.
    submission.keep(input);
    check.reset();
    setChecked(null);
    try {
      finish(await rollback.mutateAsync(input), input);
    } catch (error) {
      // The mutation keeps the error; it is shown below with its recovery
      // action. Only a send that may have committed stays remembered.
      if (!outcomeUnknown(error) || STALE.has(getSkillErrorCode(error))) submission.clear();
    }
  };
  const submit = () => {
    if (!ready) return;
    send({ preview: data, note: review ? '' : note, recipientIds: review ? [reviewer] : [], idempotencyKey });
  };
  const resend = () => {
    if (canResend) send(submitted);
  };
  // Read-only: what became of the last send. It never sends anything.
  const checkStatus = async () => {
    if (!submitted || check.isPending) return;
    try {
      const outcome = await check.mutateAsync(submitted);
      setChecked(outcome);
      if (outcome.state === 'applied') finish({ path: 'label_move' }, submitted);
      // The receipt names the request this key created and its reviewers.
      else if (outcome.state === 'requested') finish({ path: 'release_request', request: outcome.request }, submitted, outcome.recipientIds ?? submitted.recipientIds);
    } catch {
      // Shown below with another "Check status".
      setChecked('failed');
    }
  };

  const worse = move.verdict === 'worse' || move.verdict === 'worse_so_far';
  const recorded = consequenceText(data?.consequence ?? move.consequence);
  const target = data?.to?.version ?? move.fromVersion;
  const reviewerName = reviewers.find((person) => person.id === (sent?.reviewerId ?? reviewer))?.name;
  const previewCode = getSkillErrorCode(preview.error);
  const resendable = unknown && ['not_applied', 'not_found'].includes(checkState);

  return (
    <ModalWrapper
      open
      title={ROLLBACK_TITLE}
      modalWidth="560px"
      paperSx={{ maxWidth: 'sm' }}
      onClose={onClose}
      onSubmit={submit}
      isLoading={rollback.isPending}
      isValid={ready}
      cancelBtnTitle={sent ? 'Close' : 'Cancel'}
      actionBtnTitle={review ? requestRollbackTo(target) : rollBackTo(target)}
    >
      <Stack spacing={2} sx={{ minWidth: 0, overflowY: 'auto' }}>
        {preview.isPending && preview.fetchStatus !== 'idle' && <ContentSkeleton variant="rows" rows={3} label={ROLLBACK_LOADING} />}
        {preview.isError && (
          <ErrorState title={ROLLBACK_PREVIEW_ERROR} detail={STALE.has(previewCode) ? ROLLBACK_STALE : undefined} onRetry={() => preview.refetch()} />
        )}
        {data && (
          <>
            <Typography variant="s1">{rollbackSummary({ label, fromVersion: data.from.version, toVersion: data.to.version })}</Typography>
            <Stack spacing={0.5} data-section="rollback-versions">
              <VersionLine title={ROLLBACK_NOW} side={data.from} />
              <VersionLine title={ROLLBACK_AFTER} side={data.to} />
            </Stack>
            {move.verdict && (
              <Stack direction="row" spacing={1} alignItems="center" useFlexGap sx={{ flexWrap: 'wrap' }}>
                <StatusBadge status={move.verdict} role={worse ? 'warning' : move.verdict === 'better' ? 'success' : 'neutral'} variant="badge" label={verdictText(move.verdict, move) || VERDICT_TEXT.watching} />
                {recorded && <Typography variant="s3" color="text.secondary" data-line="consequence">{recorded}</Typography>}
              </Stack>
            )}
            {!data.canRollback && <Alert severity="info">{rollbackReason(data.reason)}</Alert>}
            {review && data.canRollback && <Alert severity="info">{rollbackProtectedNote(label)}</Alert>}
            {review && data.canRollback && !sent && (
              <PeoplePicker
                label={ROLLBACK_REVIEWER_LABEL}
                people={reviewers}
                value={reviewer}
                onChange={setReviewer}
                loading={options.isLoading}
                error={options.error}
                onRetry={options.refetch}
                disabled={rollback.isPending || unknown}
              />
            )}
            {/* A release request has no note, so only a direct move offers one. */}
            {!review && data.canRollback && !sent && (
              <TextField
                id="rollback-note"
                label={ROLLBACK_NOTE_LABEL}
                size="small"
                multiline
                minRows={2}
                value={note}
                onChange={(event) => setNote(event.target.value)}
                inputProps={{ maxLength: 500 }}
                disabled={rollback.isPending || unknown}
              />
            )}
          </>
        )}
        {changed && !sent && (
          <Alert
            severity="warning"
            data-line="review-changed"
            action={unresolved ? undefined : <Button color="inherit" size="small" onClick={() => startReview(live)}>{ROLLBACK_REVIEW_AGAIN}</Button>}
          >
            {unresolved ? ROLLBACK_CHANGED_CHECK_FIRST : ROLLBACK_CHANGED}
          </Alert>
        )}
        {(stale || checkState === 'changed') && (
          <Alert severity="warning" action={unresolved ? undefined : <Button color="inherit" size="small" onClick={reload}>{ROLLBACK_RELOAD}</Button>}>
            {ROLLBACK_STALE}
          </Alert>
        )}
        {sendError && !stale && !checkState && !checkFailed && (
          <OperationFeedback
            error={sendError}
            action="roll back this label"
            onRefresh={unresolved ? undefined : reload}
            onRetry={canResend ? resend : undefined}
            onReconcile={checkStatus}
          />
        )}
        {checkFailed && (
          <Alert
            severity="error"
            role="alert"
            action={<Button color="inherit" size="small" onClick={checkStatus} disabled={check.isPending}>{ROLLBACK_CHECK_STATUS}</Button>}
          >
            {ROLLBACK_CHECK_FAILED}
          </Alert>
        )}
        {resendable && (
          <Alert
            severity="info"
            data-line="check-result"
            action={<Button color="inherit" size="small" onClick={resend} disabled={!canResend}>{checkState === 'not_found' ? ROLLBACK_SEND_AGAIN : ROLLBACK_AGAIN}</Button>}
          >
            {checkState === 'not_found' ? ROLLBACK_REQUEST_NOT_FOUND : ROLLBACK_NOT_APPLIED}
          </Alert>
        )}
        {sent && (
          <OperationFeedback success={rollbackRequested(reviewerName)}>
            <Link component={RouterLink} to={`${paths.dashboard.skills.reviews}?request=${encodeURIComponent(sent.id)}`} variant="s3">
              {ROLLBACK_OPEN_REQUEST}
            </Link>
          </OperationFeedback>
        )}
      </Stack>
    </ModalWrapper>
  );
}

const movePropType = PropTypes.shape({
  eventId: PropTypes.string.isRequired,
  label: PropTypes.string,
  fromVersion: PropTypes.number,
  toVersion: PropTypes.number,
  verdict: PropTypes.string,
  consequence: PropTypes.object,
});
RollbackForm.propTypes = { onClose: PropTypes.func.isRequired, skillId: PropTypes.string.isRequired, move: movePropType.isRequired };

/**
 * Previews and sends a rollback of one label move. An unprotected label moves
 * back at once; a protected label becomes a release request for a reviewer.
 */
export default function RollbackDialog({ open, ...props }) {
  return open ? <RollbackForm {...props} /> : null;
}
RollbackDialog.propTypes = { open: PropTypes.bool.isRequired, onClose: PropTypes.func.isRequired, skillId: PropTypes.string.isRequired, move: movePropType.isRequired };
