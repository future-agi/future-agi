import { useMemo } from 'react';
import axios from 'src/utils/axios';
import { labelRollbackAvailable, labelRollbackEndpoint, labelRollbackReceiptEndpoint } from './endpoints';
import { skillsKeys } from './keys';
import { mapConsequence, mapLabel } from './mappers';
import { getSkillErrorCode, operationStatus } from './operation-errors';
import { idempotencyHeaders, skillV11Result, useSkillV11Mutation, useSkillV11Query, useSkillV11Scope } from './testing';

// Roll one label move back. The server decides the path: an unprotected label
// moves through the ordinary label move; a protected label becomes a release
// request for another reviewer, and does not move until it is approved and run.

const mapSide = (value) => (value ? { version: value.version, versionId: value.version_id, digest: value.digest } : null);

export function mapRollbackPreview(value) {
  return {
    eventId: value.event_id,
    label: value.label,
    isProtected: Boolean(value.is_protected),
    path: value.path,
    from: mapSide(value.from),
    to: mapSide(value.to),
    expectedVersion: value.expected_version,
    releaseRevision: value.release_revision,
    consequence: mapConsequence(value.consequence),
    canRollback: value.can_rollback === true,
    reason: value.reason ?? null,
    // The packet goes back to the server exactly as received: its fingerprint
    // covers the wire form, so it is never camel-cased or rebuilt here.
    release: value.release ? { packet: value.release.packet, fingerprint: value.release.fingerprint } : null,
  };
}

export const mapRollbackResult = (value) => ({
  path: value.path,
  label: value.label ? mapLabel(value.label) : null,
  eventId: value.event_id ?? null,
  request: value.request ? { id: value.request.id, revision: value.request.revision, status: value.request.status } : null,
});

/**
 * The request body for one previewed rollback. A note is kept on a direct
 * label move only: a protected rollback is a release request, which has no
 * note, so none is sent (the server rejects one).
 */
export function rollbackInput(preview, { note = '', recipientIds = [] } = {}) {
  const review = preview.path === 'release_request';
  const cleaned = review ? '' : note.trim();
  return {
    event_id: preview.eventId,
    expected_version: preview.expectedVersion,
    expected_release_revision: preview.releaseRevision,
    expected_digest: preview.to.digest,
    ...(cleaned ? { note: cleaned } : {}),
    ...(review
      ? { packet: preview.release.packet, expected_fingerprint: preview.release.fingerprint, recipient_ids: recipientIds }
      : {}),
  };
}

/**
 * Read-only: find out what became of one sent rollback whose response was
 * lost. It never sends the rollback again.
 *
 * Every send carries an operation key, and the server records a receipt under
 * that key in the same transaction as the move or the release request. The
 * check reads that receipt only, so another person's move between the same
 * versions, or an earlier request with the same packet, is never taken for
 * this send.
 *
 * `submitted` is the exact send: `{ preview, idempotencyKey, ... }`.
 * Resolves to one of:
 *   { state: 'applied', eventId }                   this send moved the label back
 *   { state: 'requested', request, recipientIds }   this send created the request
 *   { state: 'not_applied' }                        this direct send was not recorded
 *   { state: 'not_found' }                          this request was not recorded
 * Any other failure rejects, and the caller shows it as an inconclusive check.
 */
export async function checkRollbackOutcome(skillId, submitted, config = {}) {
  const { preview, idempotencyKey } = submitted;
  const review = preview.path === 'release_request';
  // Throws a typed error until the generated contract lists the route.
  const url = labelRollbackReceiptEndpoint(skillId, preview.label, idempotencyKey);
  let receipt;
  try {
    receipt = skillV11Result(await axios.get(url, config));
  } catch (error) {
    // No receipt under this key: the send was never recorded.
    if (operationStatus(error) === 404 && getSkillErrorCode(error) === 'rollback_receipt_not_found') {
      return { state: review ? 'not_found' : 'not_applied' };
    }
    throw error;
  }
  if (receipt.path === 'release_request' && receipt.request) {
    return {
      state: 'requested',
      request: { id: receipt.request.id, revision: receipt.request.revision, status: receipt.request.status },
      recipientIds: receipt.recipient_ids ?? [],
    };
  }
  if (receipt.path === 'label_move' && receipt.event_id) return { state: 'applied', eventId: receipt.event_id };
  const error = new Error('The rollback receipt was not understood.');
  error.code = 'rollback_receipt_invalid';
  throw error;
}

// Sends whose outcome is not known yet, kept outside any dialog so closing and
// reopening the same move resumes the original operation key instead of
// minting a new one. Keyed by organization, workspace, user, skill, label and
// move. Held in memory only: the reviewed packet is private and never cached.
const unresolvedSends = new Map();

const sendKey = (scope, skillId, label, eventId) =>
  JSON.stringify([scope.organizationId, scope.workspaceId, scope.userId, skillId, label, eventId]);

export function useRollbackSubmission(skillId, { label, eventId }) {
  const { scope } = useSkillV11Scope();
  const key = sendKey(scope, skillId, label, eventId);
  return useMemo(
    () => ({
      read: () => unresolvedSends.get(key) ?? null,
      keep: (submitted) => {
        unresolvedSends.set(key, submitted);
      },
      clear: () => {
        unresolvedSends.delete(key);
      },
    }),
    [key],
  );
}

/** For tests: forget every unresolved send. */
export function clearRollbackSubmissions() {
  unresolvedSends.clear();
}

export function useLabelRollbackPreview(skillId, { label, eventId, enabled = true } = {}) {
  return useSkillV11Query({
    parts: [skillId, 'labelRollback', label, eventId],
    url: () => labelRollbackEndpoint(skillId, label),
    params: { event_id: eventId },
    mapper: mapRollbackPreview,
    enabled: Boolean(skillId && label && eventId) && enabled && labelRollbackAvailable(),
  });
}

// The same resources a label move refreshes, plus the review lists a request lands in.
const STALE_CODES = [
  'rollback_stale',
  'review_stale',
  'label_conflict',
  'release_conflict',
  'candidate_changed',
  'release_request_required',
  'release_precondition_required',
  'protected_label_forbidden',
];
const legacyLabelKeys = (id) => [
  ['skills', 'list'],
  skillsKeys.detail(id),
  ['skills', id, 'versions'],
  ['skills', id, 'version'],
  skillsKeys.labels(id),
  ['skills', id, 'labelHistory'],
];

// What a finished rollback refreshes. A direct move also refreshes the runtime
// tab, whose latest move then becomes the rollback itself; a move pinned by a
// link keeps its own event id and is not replaced.
const refreshAfter = (skillId, path) => [
  [skillId, 'labelRollback'],
  [skillId, 'runtimeComparison'],
  [skillId, 'adoption'],
  [skillId, 'protection'],
  ...(path === 'label_move' ? [[skillId, 'runtime'], [skillId, 'runtimeSeries']] : []),
  ...(path === 'release_request' ? [['review-inbox'], ['release-request']] : []),
];

export function useRollbackLabel(skillId) {
  return useSkillV11Mutation({
    send: async ({ preview, note, recipientIds, idempotencyKey }, config) => {
      // Both paths carry the key. The caller keeps one key per reviewed
      // preview and sends the same body with it on a retry, so the server
      // returns the first move or request instead of making another, and
      // "check status" can read the receipt recorded under it.
      const headers = { ...config.headers, ...idempotencyHeaders(idempotencyKey) };
      const response = await axios.post(labelRollbackEndpoint(skillId, preview.label), rollbackInput(preview, { note, recipientIds }), { ...config, headers });
      return mapRollbackResult(skillV11Result(response));
    },
    invalidate: (result) => refreshAfter(skillId, result?.path),
    invalidateLegacy: () => legacyLabelKeys(skillId),
    refreshOnError: (error) =>
      STALE_CODES.includes(error?.response?.data?.code || error?.code)
        ? [[skillId, 'labelRollback'], [skillId, 'runtimeComparison'], ...legacyLabelKeys(skillId).map((key) => ['legacy', ...key.slice(1)])]
        : [],
  });
}

/**
 * "Check status" after an unconfirmed send. Only reads; when it finds the
 * rollback applied or requested it refreshes what a successful send would.
 */
export function useCheckRollbackOutcome(skillId) {
  return useSkillV11Mutation({
    send: (submitted, config) => checkRollbackOutcome(skillId, submitted, config),
    invalidate: (result) =>
      result?.state === 'applied'
        ? refreshAfter(skillId, 'label_move')
        : result?.state === 'requested'
          ? refreshAfter(skillId, 'release_request')
          : [],
    invalidateLegacy: (result) => (result?.state === 'applied' ? legacyLabelKeys(skillId) : []),
  });
}
