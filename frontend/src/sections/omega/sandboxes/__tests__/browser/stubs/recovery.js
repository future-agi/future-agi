// Import by an absolute app alias; the harness resolver skips its own stub dir.
import { resolveRecovery as realResolve } from "/src/sections/omega/sandboxes/lib/recovery.js";

export * from "/src/sections/omega/sandboxes/lib/recovery.js";

export function resolveRecovery(evidence, viewer) {
  if (evidence.surface !== "list") return realResolve(evidence, viewer);
  const fault = window.__sbxRecoveryFault;
  if (fault === "throw") throw new Error("Synthetic recovery failure");
  if (fault === "malformed") return { cause: "HOST" };
  if (fault === "stale") {
    const model = realResolve(evidence, {
      ...viewer,
      canEdit: true,
      role: "owner",
    });
    // For members this is a real, previously privileged model. For admins,
    // simulate positive admission retained from another snapshot.
    return viewer.canEdit
      ? { ...model, canCreateNow: true, createReason: null }
      : model;
  }
  const model = realResolve(evidence, viewer);
  if (model.cause) {
    // Count material projections, not React StrictMode renders of the same
    // model. Assertions also require the actual list's completed announcement.
    const projection = { model, checking: evidence.interactions.checking };
    const models = (window.__sbxRecoveryModels ??= []);
    if (JSON.stringify(models.at(-1)) !== JSON.stringify(projection)) {
      models.push(projection);
    }
  }
  return model;
}
