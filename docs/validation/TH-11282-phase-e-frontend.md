# TH-11282 E7 provenance

Environment versions snapshot source kind, bundle digest and optional local build time in their existing documents, and the list queries only that small JSON subtree. History consumes the fields through the API adapter. Later changes to the job cannot rewrite an earlier version's provenance.

TDD: the API test first failed twice on missing source_kind; frontend tests first failed four times on missing labels. Backend versioning API + record suites passed 105 tests; the focused provenance rerun passed after timestamp validation. Frontend history timeline + panel suites passed 71 tests. Frozen Yarn install, changed-file ESLint, design-system changed lint and opt-out checks passed.

Bundle V2 has no required local build timestamp. When metadata.built_at is a valid timestamp it is shown; otherwise the label is simply "Uploaded bundle". Upload or version creation time is never presented as local build time. No browser visual check or live Playwright run was performed.

OpenAPI: generated with tfc.settings.openapi; only HarnessVersion and HarnessDraftItem were copied into the existing schema, preserving unavailable EE-cloud routes, then frontend contracts were regenerated. Full EE schema drift remains unverified (same checkout limitation as E1–E5).

`yarn contracts:check` confirmed generated files and management contract coverage, then failed the app-wide runtime coverage gate on the existing E5 `HarnessEnvironmentViewSet.secret_compare` doc-only input decorator (1, budget 0). That endpoint is outside E7; its validation implementation was not changed.
