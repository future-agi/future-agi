// Keep provenance out of the renderer's model and separate from the resolver
// module: replacing the resolver does not give its result a current stamp.
const provenance = new WeakMap();

const matchingScope = (candidate, scope) =>
  candidate != null &&
  candidate.workspaceId === scope.workspaceId &&
  candidate.kind === scope.kind &&
  candidate.recordId === scope.recordId;

export function scopedRecoveryAnswer(evidence) {
  const { scope, generation, component, current, held } = evidence;
  if (!scope || scope.kind !== (component === "creation" ? "list" : component))
    return null;
  const matches = (answer) =>
    answer != null &&
    answer.generation === generation &&
    answer.primaryComponent === scope.kind &&
    matchingScope(answer.scope, scope);
  return matches(current) ? current : matches(held) ? held : null;
}

export function stampRecoveryModel(model, evidence, viewer, answer) {
  const { scope, generation, component, surface } = evidence;
  provenance.set(model, {
    scope: { ...scope },
    generation,
    component,
    surface,
    answerIdentity: answer?.identity,
    // Material identity can be the same on a later read, including a retry.
    issuedAt: answer?.issue?.issuedAt,
    sequence: answer?.issue?.sequence,
    checkedAt: answer?.checkedAt,
    workspaceName: viewer.workspaceName,
    canEdit: viewer.canEdit,
    canOpenUpdates: viewer.canOpenUpdates,
    role: viewer.role,
  });
  return model;
}

export function isCurrentRecoveryModel(model, evidence, viewer) {
  const stamp = provenance.get(model);
  const { scope, generation, component, surface } = evidence;
  if (!stamp || typeof scope?.workspaceId !== "string" || !scope.workspaceId)
    return false;
  const answer = scopedRecoveryAnswer(evidence);
  return (
    matchingScope(stamp.scope, scope) &&
    stamp.generation === generation &&
    stamp.component === component &&
    stamp.surface === surface &&
    stamp.answerIdentity === answer?.identity &&
    stamp.issuedAt === answer?.issue?.issuedAt &&
    stamp.sequence === answer?.issue?.sequence &&
    stamp.checkedAt === answer?.checkedAt &&
    stamp.workspaceName === viewer.workspaceName &&
    stamp.canEdit === viewer.canEdit &&
    stamp.canOpenUpdates === viewer.canOpenUpdates &&
    stamp.role === viewer.role
  );
}
