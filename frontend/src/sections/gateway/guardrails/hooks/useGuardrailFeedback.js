import {
  useQuery,
  useMutation,
  useQueryClient,
  keepPreviousData,
} from "@tanstack/react-query";
import { useSafeAuthContext } from "src/auth/hooks/use-auth-context";
import axios, { endpoints } from "src/utils/axios";

const GF_KEY = "agentcc-guardrail-feedback";

const normId = (value) =>
  value === undefined || value === null || value === "" ? null : String(value);

const normEmail = (value) =>
  typeof value === "string" && value.includes("@")
    ? value.trim().toLowerCase()
    : null;

/**
 * Returns true only when `row` is definitively authored by `currentUser`
 * (matching user id or email). Never treats a colleague's or unattributed
 * review as belonging to the signed-in user.
 */
export function isOwnFeedbackRow(row, currentUser) {
  if (!row || !currentUser) return false;
  const userIds = new Set(
    [currentUser.id, currentUser.user_id, currentUser.pk]
      .map(normId)
      .filter(Boolean),
  );
  const userEmails = new Set(
    [currentUser.email, currentUser.username]
      .map(normEmail)
      .filter(Boolean),
  );
  if (userIds.size === 0 && userEmails.size === 0) return false;

  const author = row.created_by;
  const rowIds = [
    typeof author === "object" && author !== null
      ? author.id ?? author.user_id ?? author.pk
      : author,
    row.created_by_id,
    row.user_id,
    typeof row.user === "object" && row.user !== null ? row.user.id : row.user,
  ]
    .map(normId)
    .filter(Boolean);

  const rowEmails = [
    typeof author === "object" && author !== null ? author.email : author,
    row.created_by_email,
    typeof row.user === "object" && row.user !== null ? row.user.email : null,
  ]
    .map(normEmail)
    .filter(Boolean);

  if (rowIds.length === 0 && rowEmails.length === 0) return false;
  return (
    rowIds.some((id) => userIds.has(id)) ||
    rowEmails.some((email) => userEmails.has(email))
  );
}

const byLatest = (a, b) =>
  String(b?.updated_at || b?.created_at || "").localeCompare(
    String(a?.updated_at || a?.created_at || ""),
  );

export function useGuardrailFeedback(params = {}, options = {}) {
  return useQuery({
    queryKey: [GF_KEY, params],
    queryFn: async () => {
      const { data } = await axios.get(
        endpoints.gateway.guardrailFeedback.list,
        { params },
      );
      return data.result || [];
    },
    staleTime: 30000,
    placeholderData: keepPreviousData,
    ...options,
  });
}

// The signed-in reviewer's own answer on one check of one request. Even if the
// backend ignores `mine=true` and returns other workspace members' rows, only a
// row whose author matches the signed-in user is returned as `answer`; other
// members' rows are exposed separately as read-only `otherReviews`.
export function useMyGuardrailFeedback(requestLogId, checkName) {
  const { user } = useSafeAuthContext();
  const query = useGuardrailFeedback(
    { request_log_id: requestLogId, check_name: checkName, mine: "true" },
    {
      enabled: Boolean(requestLogId && checkName),
      placeholderData: undefined,
    },
  );
  const rows = Array.isArray(query.data) ? query.data : [];
  const ownRows = rows.filter((row) => isOwnFeedbackRow(row, user));
  const otherReviews = rows
    .filter((row) => !isOwnFeedbackRow(row, user))
    .sort(byLatest);
  const latest = ownRows.reduce(
    (best, row) =>
      !best ||
      String(row.updated_at || row.created_at || "") >
        String(best.updated_at || best.created_at || "")
        ? row
        : best,
    null,
  );
  return { ...query, answer: latest, otherReviews };
}

export function useGuardrailFeedbackSummary(params = {}) {
  return useQuery({
    queryKey: [GF_KEY, "summary", params],
    queryFn: async () => {
      const { data } = await axios.get(
        endpoints.gateway.guardrailFeedback.summary,
        { params },
      );
      return data.result || [];
    },
    staleTime: 60000,
  });
}

// Changes a saved answer (its feedback and comment) in place.
export function useUpdateGuardrailFeedback() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async ({ id, feedback, comment }) => {
      const { data } = await axios.patch(
        endpoints.gateway.guardrailFeedback.detail(id),
        { feedback, comment },
      );
      return data.result;
    },
    onSuccess: () => qc.invalidateQueries({ queryKey: [GF_KEY] }),
  });
}

export function useCreateGuardrailFeedback() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (payload) => {
      const { data } = await axios.post(
        endpoints.gateway.guardrailFeedback.create,
        payload,
      );
      return data.result;
    },
    onSuccess: () => qc.invalidateQueries({ queryKey: [GF_KEY] }),
  });
}
