import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import { PERMISSIONS, RolePermission } from "src/utils/rolePermissionMapping";

// Deleting traces is open to the roles the API allows
// (futureagi/tracer/services/trace_delete.py can_delete_traces): an
// organization Owner, Admin or Member, or a Workspace Admin or Member.
// Viewers see the action disabled, with this notice.
export const TRACE_DELETE_NOTICE =
  "Viewers can't delete traces. A Member or Admin of this workspace, or an organization Owner or Admin, can.";

// The API refuses more than this many trace ids in one request.
export const MAX_TRACES_PER_DELETE = 1000;

export function canDeleteTraces(role) {
  return RolePermission.OBSERVABILITY[PERMISSIONS.DELETE_TRACES][role] === true;
}

export function useCanDeleteTraces() {
  const { role } = useSafeAuthContext();
  return canDeleteTraces(role);
}

const PROXY_CUT_STATUSES = [408, 502, 503, 504, 520, 522, 524];

/**
 * True when a delete request ended without the server's own answer: a proxy
 * gave up waiting, or the connection broke. The server finishes a delete it
 * has begun, so such an end is neither a failure nor a success. A refusal of
 * the API, its own 503 included, always names a `code`.
 */
export function deleteOutcomeUnknown(error) {
  const status = error?.statusCode ?? error?.response?.status;
  if (status === undefined) {
    return ["ERR_NETWORK", "ECONNABORTED", "ETIMEDOUT"].includes(
      error?.transportCode,
    );
  }
  const code = error?.code ?? error?.response?.data?.code;
  return PROXY_CUT_STATUSES.includes(status) && !code;
}

export function deleteOutcomeUnknownMessage(count) {
  const one = count === 1;
  return `The connection ended before the server answered. It may still be deleting ${one ? "this trace" : "these traces"}. If ${one ? "it is" : "some are"} still listed in a few minutes, delete ${one ? "it" : "them"} again.`;
}

export function deleteTracesLabel(count) {
  return `Delete ${count.toLocaleString()} ${count === 1 ? "trace" : "traces"}`;
}

/**
 * The trace list's bulk action. `count` is the number of trace ids the
 * delete would send. A select-all selection is refused: its grid state
 * lists the rows left out, not the rows to delete.
 */
export function deleteTracesAction({ count, canDelete, allSelected = false }) {
  let disabledReason = null;
  if (!canDelete) disabledReason = TRACE_DELETE_NOTICE;
  else if (allSelected)
    disabledReason =
      "Deselect 'all' and pick the traces to delete, up to 1,000 at a time.";
  else if (count > MAX_TRACES_PER_DELETE)
    disabledReason = "Delete at most 1,000 traces at a time.";
  return {
    id: "delete",
    label: deleteTracesLabel(count),
    icon: "solar:trash-bin-trash-linear",
    disabled: disabledReason !== null,
    disabledReason,
  };
}

/**
 * The trace list's Actions menu entry for a selection, as a list of zero or
 * one action. Delete takes the picked trace ids of one project, so the
 * cross-project user view (no project) offers none. A header select-all or
 * an "all matching" selection is counted but refused: its grid state lists
 * the rows left out, not the rows picked. Otherwise the count is the number
 * of picked ids, the same ids the delete sends.
 */
export function traceListDeleteActions({
  projectId,
  pickedIds,
  selectAll = false,
  selectAllCount = 0,
  canDelete,
}) {
  if (!projectId) return [];
  return [
    deleteTracesAction({
      count: selectAll ? selectAllCount : (pickedIds || []).length,
      canDelete,
      allSelected: selectAll,
    }),
  ];
}
