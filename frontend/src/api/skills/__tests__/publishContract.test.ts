import { describe, expect, it } from "vitest";

import {
  validateContractedRequestConfig,
  validateContractedResponse,
} from "src/api/contracts/openapi-contract";
import {
  ModelHubSkillsPublishCreateBody as PushBody,
  ModelHubSkillsPublishCreateResponse as PushResponse,
} from "src/generated/api-contracts/api.zod";

// Publish takes an optional head guard and a dry run. Omitted head fields mean
// no check; null means the name must have no published version; a value must
// match the current head, or the server answers 409 stale_base and writes
// nothing. dry_run must be a JSON boolean, and true runs the same checks
// without writing. If a generated schema drops, nulls or loosens these fields,
// a guarded or dry-run request goes out as a real, unguarded publish.
//
// Two generated artifacts carry this contract: the zod schemas callers parse
// with, and the request guard that checks every call outside production builds.

const url = "/model-hub/skills/publish/";
const files = [{ path: "SKILL.md", content: "---\nname: help-desk\n---\n" }];
const digest = `sha256:${"a".repeat(64)}`;
const candidate = `sha256:${"b".repeat(64)}`;
const newerHead = `sha256:${"c".repeat(64)}`;

const guardedDryRun = {
  files,
  dry_run: true,
  expected_head_version: 3,
  expected_head_digest: digest,
};

const firstPush = {
  files,
  expected_head_version: null,
  expected_head_digest: null,
};

// Values the server refuses with 400, as [field, value].
const refused: [string, unknown][] = [
  ["dry_run", 0],
  ["dry_run", 1],
  ["dry_run", "true"],
  ["dry_run", "false"],
  ["dry_run", "off"],
  ["dry_run", null],
  ["expected_head_version", 0],
  ["expected_head_digest", `sha256:${"A".repeat(64)}`],
  ["expected_head_digest", "a".repeat(64)],
  ["expected_head_digest", `sha256:${"a".repeat(63)}`],
];

// A dry run of a changed SKILL.md against head version 3.
const preview = {
  dry_run: true,
  action: "publish",
  name: "help-desk",
  skill_id: "0f6b2b3a-6a0e-4f4e-9b8e-3f3c2a1d4e5f",
  head_version: 3,
  head_digest: digest,
  release_revision: 5,
  candidate_digest: candidate,
  next_version: 4,
  labels: [],
  tags: [],
  file_count: 1,
  total_bytes: 24,
  changes: { added: 0, removed: 0, modified: 1, unchanged: 0 },
  checks: {
    items: [],
    summary: { errors: 0, warnings: 0, infos: 0 },
    tokens: { metadata: 12, skill_md: 9, total: 21 },
    frontmatter: { name: "help-desk" },
  },
};

// A guarded push whose head moved from version 3 to 4 since the pull, in the
// error envelope the server sends.
const staleMessage =
  "The skill changed since your last pull. Compare it before pushing.";
const stale = {
  status: false,
  type: "conflict",
  code: "stale_base",
  message: staleMessage,
  error: staleMessage,
  result: staleMessage,
  detail: {
    base_version: 3,
    expected_head_digest: digest,
    latest_version: 4,
    latest_digest: newerHead,
    candidate_digest: candidate,
    release_revision: 6,
  },
};

type GuardResult = { ok: boolean; skipped?: boolean; error?: Error };

// "validated" when the guard found the route and checked the payload, "skipped"
// when it did not, otherwise its refusal, which names each field it refused.
const verdict = ({ ok, skipped, error }: GuardResult) => {
  if (!ok) return error?.message;
  return skipped ? "skipped" : "validated";
};

const requestVerdict = (data: Record<string, unknown>) =>
  verdict(validateContractedRequestConfig({ url, method: "post", data }));

const responseVerdict = (status: number, data: unknown) => {
  const config = { url, method: "post" };
  return verdict(validateContractedResponse({ config, status, data }));
};

describe("generated publish request schema", () => {
  it("keeps a dry run and both head fields", () => {
    expect(PushBody.parse(guardedDryRun)).toMatchObject(guardedDryRun);
  });

  it("keeps a null head guard, which requires no published version", () => {
    expect(PushBody.parse(firstPush)).toMatchObject(firstPush);
  });

  it("leaves an omitted head guard unset rather than null, and publishes for real", () => {
    const parsed = PushBody.parse({ files });

    expect(parsed.expected_head_version).toBeUndefined();
    expect(parsed.expected_head_digest).toBeUndefined();
    expect(parsed.dry_run).toBe(false);
  });

  it.each(refused)("refuses %s %j", (field, value) => {
    const parsed = PushBody.safeParse({ files, [field]: value });

    expect(parsed.error?.issues.map((issue) => issue.path.join("."))).toEqual([
      field,
    ]);
  });
});

describe("publish request guard", () => {
  it.each([
    ["a guarded dry run", guardedDryRun],
    ["a first push that requires no published version", firstPush],
  ])("checks and passes %s", (_name, data) => {
    expect(requestVerdict(data)).toBe("validated");
  });

  // The generated zod schema does not check that a version is a whole number,
  // so that case is only checked here, as the server checks it.
  const guardRefused: [string, unknown][] = [
    ...refused,
    ["expected_head_version", 1.5],
  ];

  it.each(guardRefused)("refuses %s %j", (field, value) => {
    expect(requestVerdict({ files, [field]: value })).toContain(`${field}:`);
  });
});

describe("publish responses", () => {
  it.each([
    ["with its file changes", preview],
    ["for a quarantined head", { ...preview, changes: null }],
  ])("reads a dry-run answer %s as a preview", (_name, result) => {
    const body = { status: true, result };

    expect(PushResponse.parse(body)).toEqual(body);
    expect(responseVerdict(200, body)).toBe("validated");
  });

  it("accepts a stale_base refusal that reports the current head", () => {
    expect(responseVerdict(409, stale)).toBe("validated");
  });

  it("refuses a stale_base detail field the contract does not declare", () => {
    const answer = { ...stale, detail: { ...stale.detail, head_version: 4 } };

    expect(responseVerdict(409, answer)).toContain("head_version");
  });
});
