import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  useCreateSharedLink,
  useGetSharedLinks,
  useUpdateSharedLink,
} from "src/api/shared-links";
import { useGenerationReset } from "./useDialogGeneration";
import {
  createGuardKey,
  markCreatePending,
  markCreateSettled,
  nextSequence,
  noteReadSucceeded,
  useUncertainCreate,
} from "./createGuard";
import {
  describeLinkError,
  isActiveLinkConflict,
  isIssuanceSuperseded,
  isLinkActive,
  isPermissionError,
  NEEDS_EDIT_ACCESS,
  readToken,
  readTokenRevision,
} from "./shareLinkHelpers";
import { useAuthContext } from "src/auth/hooks";
import { READ_ONLY_ROLES } from "src/utils/rolePermissionMapping";

// The share link for one resource: reads the server on every open, creates a
// restricted link only after a fresh empty read, and offers Retry/Recheck.
export default function useShareLink({
  open,
  resourceType,
  resourceId,
  projectId,
  generation,
}) {
  // The server refuses a Viewer every new link, so none is asked for; a link
  // they made earlier still shows.
  const { role } = useAuthContext();
  const canCreate = !READ_ONLY_ROLES.includes(role);
  // Reopen/resource switch rereads the server before enabling actions.
  const [verifying, setVerifying] = useState(false);
  const [retryBusy, setRetryBusy] = useState(false);
  const [retryNonce, setRetryNonce] = useState(0);
  // Result of the server read that completed in a generation. Auto-create is
  // only allowed once the current generation has its own fresh, empty read:
  // a cached empty list from an earlier open is not discovery.
  const [discovery, setDiscovery] = useState({ gen: -1, empty: false });
  // When the link created in this session was first observed; a newer
  // successful server read that lacks it supersedes the mutation result.
  const [createdSeenAt, setCreatedSeenAt] = useState(null);
  const autoCreated = useRef(false);
  const loadingSeenGen = useRef(-1);
  const verifiedGen = useRef(-1);
  const scopedProjectId = resourceType === "trace" ? projectId : undefined;
  const contextKey = createGuardKey(resourceType, resourceId, scopedProjectId);
  // Bearers live only in this mounted dialog, never in browser storage.
  const [issued, setIssued] = useState(null);
  const [revokedIds, setRevokedIds] = useState(() => new Map());
  const noAutoCreate = useRef(new Set());
  const [freshCreated, setFreshCreated] = useState(null);
  const [pendingOperations, setPendingOperations] = useState(() => new Map());
  const [lifecycleError, setLifecycleError] = useState(null);
  // Pending writes belong to resources, not dialog generations. Keep them
  // through close/reopen and allow independent resources to settle separately.
  const operationRef = useRef(new Map());
  const lifecycleBusy = pendingOperations.has(contextKey);
  // Creates whose outcome no dialog observed, per resource: the POST may have
  // committed even though its response was lost, landed in another
  // generation or reached an unmounted dialog. `settledSeq` is null while the
  // write is in flight. The record lives outside this component, so it
  // survives close/reopen and unmount/remount, and clears only after a list
  // read that started after the write settled succeeds; until then neither
  // an explicit nor an automatic create is sent.
  const recheckedFor = useRef(new Map());
  const createState = useUncertainCreate(contextKey);
  const createSettledSeq = createState?.settledSeq ?? null;
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);
  const lifecycleMutation = useUpdateSharedLink();

  // Only the caller's own links: a member can't change a colleague's link, so
  // the dialog uses (or creates) the caller's own.
  const {
    data: links,
    isLoading: linksLoading,
    isError: linksError,
    error: linksErrorDetail,
    dataUpdatedAt: linksUpdatedAt,
    isFetching: linksFetching,
    refetch: refetchLinks,
  } = useGetSharedLinks(open ? resourceType : null, open ? resourceId : null, {
    mine: true,
    projectId: scopedProjectId,
  });
  const createMutation = useCreateSharedLink();
  // Explicit creation uses the lifecycle ticket below, not the auto-create
  // observer's data: a late response must never expose a bearer on reopen.
  const freshCreateMutation = useCreateSharedLink();

  const activeLink = useMemo(() => {
    if (!links || !Array.isArray(links)) return null;
    return (
      links.find(
        (l) => isLinkActive(l) && !revokedIds.get(contextKey)?.has(l.id),
      ) || null
    );
  }, [links, revokedIds, contextKey]);
  const createdResult =
    (freshCreated?.contextKey === contextKey &&
    freshCreated.gen === generation.current
      ? freshCreated.link
      : null) ||
    createMutation.data?.data?.result ||
    null;
  const createdLink =
    createdResult &&
    (!createdResult.resource_id || createdResult.resource_id === resourceId) &&
    (!createdResult.resource_type ||
      createdResult.resource_type === resourceType) &&
    isLinkActive(createdResult) &&
    !revokedIds.get(contextKey)?.has(createdResult.id)
      ? createdResult
      : null;
  useEffect(() => {
    if (resourceType === "trace" && readToken(createdLink)) {
      setIssued((previous) =>
        previous?.contextKey === contextKey && previous.id === createdLink.id
          ? previous
          : {
              contextKey,
              id: createdLink.id,
              token: readToken(createdLink),
              revision: readTokenRevision(createdLink),
              at: Date.now(),
            },
      );
    }
  }, [createdLink, contextKey, resourceType]);
  const createdSuperseded =
    createdSeenAt !== null &&
    !linksError &&
    Array.isArray(links) &&
    typeof linksUpdatedAt === "number" &&
    linksUpdatedAt > createdSeenAt;
  const shareLink =
    activeLink || (createdLink && !createdSuperseded ? createdLink : null);
  const createError = Boolean(createMutation.isError);
  const creating = Boolean(createMutation.isPending);
  const permissionDenied =
    (linksError && isPermissionError(linksErrorDetail)) ||
    (createError && isPermissionError(createMutation.error)) ||
    Boolean(lifecycleError?.permissionDenied);

  const refetch = useCallback(async () => {
    if (typeof refetchLinks !== "function") return null;
    const gen = generation.current;
    const key = contextKey;
    const startedSeq = nextSequence();
    try {
      const result = await refetchLinks();
      if (!result || result.isError || result.data === undefined) return null;
      noteReadSucceeded(key, startedSeq);
      if (gen === generation.current) {
        setDiscovery({
          gen,
          empty: Array.isArray(result.data) && result.data.length === 0,
        });
      }
      return result;
    } catch {
      return null;
    }
  }, [refetchLinks, generation, contextKey]);

  // An automatic create whose response (success or error) reached this mounted
  // dialog settles its resource's record; one that lands after unmount stays
  // uncertain until a later read.
  const autoCreateData = createMutation.data;
  const autoCreateError = createMutation.isError;
  const autoCreateVariables = createMutation.variables;
  const autoCreateObservedHere =
    Boolean(autoCreateData || autoCreateError) &&
    Boolean(autoCreateVariables) &&
    createGuardKey(
      autoCreateVariables.resource_type,
      autoCreateVariables.resource_id,
      autoCreateVariables.project_id,
    ) === contextKey;
  useEffect(() => {
    if ((!autoCreateData && !autoCreateError) || !autoCreateVariables) return;
    if (autoCreateError) autoCreated.current = true;
    markCreateSettled(
      createGuardKey(
        autoCreateVariables.resource_type,
        autoCreateVariables.resource_id,
        autoCreateVariables.project_id,
      ),
      true,
    );
  }, [autoCreateData, autoCreateError, autoCreateVariables]);

  // An uncertain create that settled is rechecked once by a read that starts
  // after it settled, in whichever open session shows that resource.
  useEffect(() => {
    if (!open || !resourceType || !resourceId) return;
    if (createSettledSeq === null) return;
    if (autoCreateObservedHere) return;
    if (recheckedFor.current.get(contextKey) === createSettledSeq) return;
    recheckedFor.current.set(contextKey, createSettledSeq);
    refetch();
  }, [
    open,
    resourceType,
    resourceId,
    contextKey,
    createSettledSeq,
    autoCreateObservedHere,
    refetch,
  ]);

  useEffect(() => {
    setCreatedSeenAt(createdLink ? Date.now() : null);
  }, [createdLink]);

  useGenerationReset(generation, ({ contextChanged }) => {
    autoCreated.current = false;
    // A query load already in progress for the new context belongs to the
    // new generation, whichever effect observed it first.
    loadingSeenGen.current = linksLoading ? generation.current : -1;
    setVerifying(false);
    setRetryBusy(false);
    setLifecycleError(null);
    setFreshCreated(null);
    if (contextChanged) setIssued(null);
    // A create still in flight on close is kept (same resource): reopen then
    // waits for it instead of reading an empty list and creating again.
    if (contextChanged || !creating) createMutation.reset?.();
  });

  // A query load that started and finished in this generation is a fresh read.
  useEffect(() => {
    if (!open) return;
    if (linksLoading) {
      loadingSeenGen.current = generation.current;
      return;
    }
    if (
      loadingSeenGen.current === generation.current &&
      !linksError &&
      links !== undefined
    ) {
      loadingSeenGen.current = -1;
      setDiscovery({
        gen: generation.current,
        empty: Array.isArray(links) && links.length === 0,
      });
    }
  }, [open, linksLoading, linksError, links, generation]);

  // Each open (and each resource switch) rereads the server once before
  // trusting a cached link. A first load that is still running is already
  // that read.
  useEffect(() => {
    if (!open || !resourceType || !resourceId) return;
    if (verifiedGen.current === generation.current) return;
    verifiedGen.current = generation.current;
    if (linksLoading || links === undefined) return;
    if (typeof refetchLinks !== "function") return;
    const gen = generation.current;
    setVerifying(true);
    refetch().finally(() => {
      if (gen === generation.current) setVerifying(false);
    });
  }, [
    open,
    resourceType,
    resourceId,
    linksLoading,
    links,
    refetchLinks,
    refetch,
    generation,
  ]);

  // Once a trace has sharing history, an empty reread is not a first share.
  // In particular, revoked rows disappearing must not turn Recheck into POST.
  useEffect(() => {
    if (resourceType === "trace" && Array.isArray(links) && links.length > 0)
      noAutoCreate.current.add(contextKey);
  }, [resourceType, links, contextKey]);

  // Auto-create a restricted shared link when dialog opens and none exists.
  // Only after a successful empty discovery in this generation; never from
  // an error state or a cached list left over from an earlier open.
  useEffect(() => {
    if (!open || !resourceType || !resourceId || !canCreate) return;
    if (permissionDenied) return;
    if (discovery.gen !== generation.current || !discovery.empty) return;
    if (noAutoCreate.current.has(contextKey)) return;
    if (createState) return;
    if (
      !linksLoading &&
      !linksFetching &&
      !linksError &&
      links &&
      links.length === 0 &&
      !createMutation.isPending &&
      !createMutation.isError &&
      !autoCreated.current
    ) {
      autoCreated.current = true;
      createMutation.mutate({
        resource_type: resourceType,
        resource_id: resourceId,
        access_type: "restricted",
        ...(scopedProjectId && { project_id: scopedProjectId }),
      });
    }
  }, [
    open,
    canCreate,
    links,
    linksLoading,
    linksFetching,
    linksError,
    permissionDenied,
    resourceType,
    resourceId,
    scopedProjectId,
    createMutation,
    retryNonce,
    revokedIds,
    contextKey,
    discovery,
    generation,
    createState,
  ]);

  // Rereads the list; `onReread` runs once a read for this session succeeds.
  const retry = useCallback(
    async (onReread) => {
      if (retryBusy) return;
      const gen = generation.current;
      setRetryBusy(true);
      try {
        if (createMutation.isError) createMutation.reset?.();
        const result = await refetch();
        if (gen !== generation.current) return;
        if (!result) return;
        setLifecycleError(null);
        onReread?.();
        if (Array.isArray(result.data) && result.data.length === 0) {
          autoCreated.current = false;
          setRetryNonce((n) => n + 1);
        }
      } finally {
        if (gen === generation.current) setRetryBusy(false);
      }
    },
    [retryBusy, createMutation, refetch, generation],
  );

  const allLinksExpired = useMemo(() => {
    if (!Array.isArray(links) || links.length === 0) return false;
    return links.every((l) => {
      if (!l?.is_active || l?.revoked_at || !l?.expires_at) return false;
      const parsed = Date.parse(l.expires_at);
      return Number.isFinite(parsed) && parsed <= Date.now();
    });
  }, [links]);

  const loading = !permissionDenied && (linksLoading || creating || verifying);
  const generating =
    !permissionDenied &&
    !linksError &&
    !createError &&
    (linksLoading || creating);
  const blocked =
    loading ||
    linksError ||
    createError ||
    permissionDenied ||
    retryBusy ||
    lifecycleBusy;
  const canCreateFresh = Boolean(
    open &&
      canCreate &&
      (resourceType === "trace" || allLinksExpired) &&
      resourceId &&
      !shareLink &&
      !blocked &&
      !linksFetching &&
      !lifecycleError &&
      !createState &&
      discovery.gen === generation.current &&
      Array.isArray(links),
  );

  const lifecycle = async (operation) => {
    if (
      !open ||
      (operation === "create"
        ? !canCreateFresh
        : resourceType !== "trace" || !shareLink) ||
      operationRef.current.has(contextKey)
    )
      return;
    const ticket = { gen: generation.current, contextKey, id: shareLink?.id };
    if (operation === "create") {
      noAutoCreate.current.add(contextKey);
      markCreatePending(contextKey);
    }
    operationRef.current.set(contextKey, ticket);
    setPendingOperations(new Map(operationRef.current));
    setLifecycleError(null);
    // An uncertain rotation must not leave the old bearer copyable.
    if (operation === "rotate") setIssued({ ...ticket, token: null });
    const current = () =>
      mounted.current &&
      operationRef.current.get(contextKey) === ticket &&
      generation.current === ticket.gen;
    // Only a response seen by the session that sent it settles a create;
    // anything else leaves the resource uncertain until a later read.
    const settleCreate = (observed) => {
      if (operation === "create") markCreateSettled(contextKey, observed);
    };
    try {
      // Per-call mutate callbacks can be dropped when another resource starts
      // a mutation. The promise always settles its own resource's ticket.
      const response = await (operation === "create"
        ? freshCreateMutation.mutateAsync({
            resource_type: resourceType,
            resource_id: resourceId,
            access_type: "restricted",
            ...(scopedProjectId && { project_id: scopedProjectId }),
          })
        : lifecycleMutation.mutateAsync({ id: shareLink.id, operation }));
      settleCreate(current());
      if (!current()) return;
      if (operation === "revoke") {
        setRevokedIds((previous) =>
          new Map(previous).set(
            contextKey,
            new Set([...(previous.get(contextKey) || []), ticket.id]),
          ),
        );
        noAutoCreate.current.add(contextKey);
        setIssued(null);
        autoCreated.current = true;
      } else if (operation === "create") {
        setFreshCreated({ ...ticket, link: response?.data?.result });
      } else {
        setIssued({
          ...ticket,
          token: readToken(response?.data?.result),
          revision: readTokenRevision(response?.data?.result),
          at: Date.now(),
        });
      }
      refetch();
    } catch (error) {
      const forbidden = isPermissionError(error);
      settleCreate(forbidden);
      if (!current()) return;
      // DELETE may have committed despite a lost response. Hide its bearer
      // until the next explicit action; don't infer rollback from an error.
      setIssued({ ...ticket, token: null });
      setLifecycleError(
        forbidden
          ? {
              message: describeLinkError(error, "create"),
              action: null,
              permissionDenied: true,
            }
          : {
              message:
                "Couldn't confirm the change. Recheck the link before trying again.",
              action: "Recheck",
              permissionDenied: false,
            },
      );
      // An uncertain create is rechecked by the effect above.
      if (operation !== "create" && !forbidden) refetch();
    } finally {
      if (operationRef.current.get(contextKey) === ticket) {
        operationRef.current.delete(contextKey);
        if (mounted.current)
          setPendingOperations(new Map(operationRef.current));
      }
    }
  };
  // The link ID survives rotation; its token revision does not. A server read
  // that puts the link at another revision means a rotation elsewhere made
  // this session's bearer stale, so it is no longer offered.
  const issuedRow =
    issued && Array.isArray(links)
      ? links.find((l) => l.id === issued.id) || null
      : null;
  const token =
    issued?.contextKey === contextKey && issued.id === shareLink?.id
      ? isIssuanceSuperseded(issued, issuedRow, linksUpdatedAt)
        ? null
        : issued.token
      : readToken(shareLink);
  const tokenUrl = token ? `${window.location.origin}/shared/${token}` : null;
  const linkUnavailable =
    !loading &&
    !linksError &&
    !createError &&
    !shareLink &&
    Array.isArray(links) &&
    (links.length > 0 ||
      Boolean(createdLink) ||
      noAutoCreate.current.has(contextKey));

  let notice = null;
  if (lifecycleError) {
    notice = {
      message: lifecycleError.message,
      action: lifecycleError.action,
      ...(lifecycleError.permissionDenied && { severity: "error" }),
    };
  } else if (linksError) {
    const forbidden = isPermissionError(linksErrorDetail);
    notice = {
      message: describeLinkError(linksErrorDetail, "load"),
      action: forbidden ? null : "Retry",
      ...(forbidden && { severity: "error" }),
    };
  } else if (createError) {
    const forbidden = isPermissionError(createMutation.error);
    // A 409 means the resource already has an active link: reread, not retry.
    // A 403 means the caller lacks permission: retrying only fires another 403.
    const retryAction = isActiveLinkConflict(createMutation.error)
      ? "Recheck"
      : "Retry";
    notice = {
      message: describeLinkError(createMutation.error, "create"),
      action: forbidden ? null : retryAction,
      ...(forbidden && { severity: "error" }),
    };
  } else if (!canCreate && !loading) {
    notice = {
      message: shareLink
        ? "Changing this link needs edit access to this workspace. Ask a workspace admin for Member access."
        : NEEDS_EDIT_ACCESS,
      action: null,
    };
  } else if (createSettledSeq !== null) {
    notice = {
      message:
        "Couldn't confirm the new link. Recheck the link before trying again.",
      action: "Recheck",
    };
  } else if (linkUnavailable) {
    notice = {
      message: allLinksExpired
        ? "This share link has expired. Create a new link to share again."
        : "This share link is no longer active. Recheck to see the current state.",
      action: "Recheck",
    };
  }

  return {
    shareLink,
    tokenUrl,
    linksUpdatedAt,
    // Still reading or creating: nothing about the link is settled yet.
    loading,
    generating,
    permissionDenied,
    verifying: !permissionDenied && verifying,
    retryBusy,
    // The link can't be used until a read or create succeeds.
    blocked,
    lifecycleBusy,
    canCreateFresh,
    canWrite: canCreate,
    createFresh: () => lifecycle("create"),
    rotate: () => lifecycle("rotate"),
    revoke: () => lifecycle("revoke"),
    notice,
    refetch,
    retry,
  };
}
