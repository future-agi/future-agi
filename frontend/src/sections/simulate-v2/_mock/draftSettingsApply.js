import { ensureTag } from "./scenarioOrg";

/**
 * Draft settings applied to an import's drafts (PR #5137's create body:
 * startingData, suite, tags). The starting-data choice is for records with
 * no starting state; the suite is where they go once added; tags are set now
 * and kept. Returns the rows and the envState patch for new tags.
 */
export const applyDraftSettings = (rows, settings, envState) => {
  const { startingData = "synthetic", suite = "", tags = [] } = settings || {};
  let es = envState;
  const tagIds = [];
  tags.forEach((name) => {
    const { tag, tags: all } = ensureTag(es, name);
    es = { ...es, scenarioTags: all };
    tagIds.push(tag.id);
  });
  const out = rows.map((r) => ({
    ...r,
    ...(tagIds.length && {
      tagIds: [...new Set([...(r.tagIds || []), ...tagIds])],
    }),
    traceReview: {
      ...(r.traceReview || {}),
      stateModeIfMissing: startingData,
      ...(suite && { suite }),
    },
  }));
  return {
    rows: out,
    patch: tagIds.length ? { scenarioTags: es.scenarioTags } : null,
  };
};
