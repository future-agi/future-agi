import { createElement } from "react";
import PropTypes from "prop-types";
import { beforeEach, expect, it, vi } from "vitest";
import { act, renderHook } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { skillsKeys } from "./keys";
import {
  loadSkillReview,
  mapRenewal,
  mapRequest,
  useExecuteReleaseRequest,
} from "./review-production";

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ authenticated: true, user: { id: "user-a" } }),
}));
vi.mock("src/contexts/OrganizationContext", () => ({
  useOrganization: () => ({ currentOrganizationId: "org-a", isReady: true }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "ws-a", isReady: true }),
}));
const envelope = (result) => ({ data: { result } });
const packet = {
  candidate_version_id: "version-4",
  candidate_digest: "digest-4",
  transition: { expected_version: 3, version: 4, label: "production" },
};
const skill = {
  id: "skill",
  labels: [{ name: "production", can_move: true }],
  permissions: { can_manage_label_protection: true },
};
const version = {
  id: "version-4",
  number: 4,
  digest: "digest-4",
  checks: { items: [] },
  file_count: 1,
  files: [{ path: "SKILL.md", sha256: "hash" }],
};
const change = {
  path: "SKILL.md",
  status: "modified",
  from_text: "before",
  to_text: "after",
};
beforeEach(() => {
  vi.clearAllMocks();
  axios.get.mockImplementation(async (url) => {
    if (url.endsWith("/skill/")) return envelope(skill);
    if (url.endsWith("/versions/4/")) return envelope(version);
    if (url.endsWith("/compare/"))
      return envelope({ from: 3, to: 4, files: [change] });
    if (url.endsWith("/versions/4/files/"))
      return envelope({
        path: "SKILL.md",
        sha256: "hash",
        size_bytes: 5,
        total_chars: 5,
        text: "after",
        offset: 0,
        next_offset: null,
        eof: true,
      });
    throw new Error(`Unexpected read ${url}`);
  });
});
it("compares the exact transition rather than latest and reads current label permissions", async () => {
  const result = await loadSkillReview("skill", packet, {});
  expect(result).toMatchObject({
    complete: true,
    candidateDigest: "digest-4",
    originChanges: [{ fromText: "before", toText: "after" }],
    releaseState: { permissions: { canPromote: true } },
  });
  expect(
    axios.get.mock.calls.find(([url]) => url.endsWith("/compare/"))[1].params,
  ).toEqual({ from: 3, to: 4 });
});
it("reads the full candidate against an empty baseline when the label is unassigned", async () => {
  const result = await loadSkillReview(
    "skill",
    { ...packet, transition: { ...packet.transition, expected_version: null } },
    {},
  );
  expect(result.originChanges).toEqual([
    { path: "SKILL.md", status: "added", fromText: "", toText: "after" },
  ]);
  expect(axios.get.mock.calls.some(([url]) => url.endsWith("/compare/"))).toBe(
    false,
  );
});
it("rejects a comparison missing changed file bytes", async () => {
  const read = axios.get.getMockImplementation();
  axios.get.mockImplementation((url, config) =>
    url.endsWith("/compare/")
      ? envelope({ from: 3, to: 4, files: [{ ...change, to_text: undefined }] })
      : read(url, config),
  );
  await expect(loadSkillReview("skill", packet, {})).rejects.toThrow(
    "complete candidate comparison",
  );
});
it("rejects a candidate whose immutable ID differs even with the same digest", async () => {
  await expect(
    loadSkillReview(
      "skill",
      { ...packet, candidate_version_id: "different-version" },
      {},
    ),
  ).rejects.toThrow("no longer matches");
});

// UXF-10: the renewal mapper carries the rule changes, and keeps "not sent" (null)
// apart from "nothing changed" ([]) so the dialog never claims nothing changed.
const renewal = {
  request_id: "request",
  revision: 2,
  status: "approved",
  subject_id: "skill",
  previous_fingerprint: "old",
  fingerprint: "new",
  packet: {
    schema: 1,
    subject_kind: "skill",
    subject_id: "skill",
    candidate_version_id: "version-4",
    candidate_digest: "digest-4",
    transition: {
      label: "production",
      version: 4,
      expected_version: 3,
      expected_release_revision: 2,
      expected_security_revision: 1,
      expected_impact_fingerprint: "impact",
    },
    target: null,
    evidence: [],
    external_pipeline: null,
  },
  changes: [
    { item: "transition.expected_security_revision", before: 0, after: 1 },
  ],
  removed_evidence: [],
};
it("maps policy changes with their values, who and when", () => {
  const mapped = mapRenewal({
    ...renewal,
    policy_changes: [
      {
        field: "protected_labels",
        before: [],
        after: ["production"],
        changed_by: "Priya Shah",
        changed_at: "2026-11-16T10:00:00Z",
      },
      {
        field: "security_rules",
        before: null,
        after: null,
        changed_by: null,
        changed_at: null,
      },
    ],
  });
  expect(mapped.policyChanges).toEqual([
    {
      field: "protected_labels",
      before: [],
      after: ["production"],
      changedBy: "Priya Shah",
      changedAt: "2026-11-16T10:00:00Z",
      recorded: true,
    },
    {
      field: "security_rules",
      before: null,
      after: null,
      changedBy: null,
      changedAt: null,
      recorded: false,
    },
  ]);
  expect(mapped.changes).toEqual([
    { item: "transition.expected_security_revision", before: 0, after: 1 },
  ]);
});
it("keeps a missing policy list as null, not as no changes", () => {
  expect(mapRenewal(renewal).policyChanges).toBeNull();
  expect(mapRenewal({ ...renewal, policy_changes: [] }).policyChanges).toEqual(
    [],
  );
});

it("keeps the recorded decision distinct from whether it still applies", () => {
  expect(
    mapRequest({ status: "approved", renewal_required: true }),
  ).toMatchObject({ status: "approved", renewalRequired: true });
  expect(mapRequest({ status: "approved" }).renewalRequired).toBe(false);
});

// Executing a release request moves the label, so the skill's header chip and
// move card must read the new move. A context has no skill comparison to refresh.
const scope = {
  organizationId: "org-a",
  workspaceId: "ws-a",
  userId: "user-a",
};
const executed = (kind) => ({
  request_id: "request",
  revision: 2,
  decision_id: "decision",
  executed_by: "user-a",
  executed_by_name: "Ana Lee",
  approved_by_name: "Priya Shah",
  executed_at: "2026-12-02T10:00:00Z",
  name: "subject",
  subject_id: "subject",
  subject_kind: kind,
  previous_version: 3,
  currentness_at_action: {},
  post_move_state: {
    label: "production",
    version: 4,
    release_revision: 3,
    event_id: "event",
  },
});
async function execute(kind) {
  axios.post.mockResolvedValue(envelope(executed(kind)));
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  function QueryWrapper({ children }) {
    return createElement(QueryClientProvider, { client }, children);
  }
  QueryWrapper.propTypes = { children: PropTypes.node };
  const invalidate = vi.spyOn(client, "invalidateQueries");
  const { result } = renderHook(() => useExecuteReleaseRequest(), {
    wrapper: QueryWrapper,
  });
  await act(() =>
    result.current.mutateAsync({
      requestId: "request",
      revision: 2,
      expectedFingerprint: "fingerprint",
      idempotencyKey: "00000000-0000-4000-8000-000000000001",
    }),
  );
  return invalidate;
}
it("refreshes the skill move comparison after executing a skill release request", async () => {
  const invalidate = await execute("skill");
  for (const part of ["adoption", "protection", "runtimeComparison"]) {
    expect(invalidate).toHaveBeenCalledWith({
      queryKey: skillsKeys.v11(scope, "subject", part),
    });
  }
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: skillsKeys.v11(scope, "release-request"),
  });
});
it("keeps the context refresh and reads no skill comparison after executing a context release request", async () => {
  const invalidate = await execute("agent_context");
  expect(invalidate).toHaveBeenCalledWith({
    queryKey: skillsKeys.v11(scope, "agent_context"),
  });
  expect(
    invalidate.mock.calls.some(([filters]) =>
      filters.queryKey.includes("runtimeComparison"),
    ),
  ).toBe(false);
});
