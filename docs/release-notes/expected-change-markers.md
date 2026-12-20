# Expected change markers

**Rollout.** Keep marking off until every API instance and explanation worker filters release-marker reads by `kind=release`. This includes the agent event collector, the marker list and the before-marker comparison. Deploy those readers before enabling `whyExplainer` for hosted organizations or `WHY_EXPLAINER` on self-hosted installations.

**Rollback.** Prefer a rollback that retains the release filters. Before starting any reader without them:

1. Disable the explainer for every affected organization or installation and drain in-flight mark requests. Keep writes disabled throughout the rollback.
2. On each affected primary, use the normal data-maintenance process to soft-delete **only** live `ChangeMarker` rows with `kind=expected` (`deleted=true`, with `deleted_at` set). This retires the marks; leave release markers and frozen explanations unchanged.
3. Verify that no `kind=expected, deleted=false` rows remain on the primary or any replica serving marker reads. If any remain, keep the filtered readers in place. Re-enable marking only after the filtered readers are deployed again.
