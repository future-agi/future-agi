import { createHash, webcrypto } from "node:crypto";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import axios from "src/utils/axios";
import { readSkillFile } from "src/api/skills";
import TestInventoryReview from "./TestInventoryReview";

// The real Skills query hook, proposal mapper and digest check run here. Only the network, the
// signed-in scope, the other file sources and icons are stand-ins.
vi.mock("src/auth/hooks", () => ({ useAuthContext: () => ({ authenticated: true, loading: false, user: { id: "reviewer" } }) }));
vi.mock("src/contexts/OrganizationContext", () => ({ useOrganization: () => ({ isReady: true, currentOrganizationId: "org-7" }) }));
vi.mock("src/contexts/WorkspaceContext", () => ({ useWorkspace: () => ({ isReady: true, currentWorkspaceId: "ws-7" }) }));
vi.mock("src/utils/axios", () => ({ default: { get: vi.fn() } }));
vi.mock("src/api/skills", () => ({ readSkillFile: vi.fn() }));
vi.mock("src/api/skills/context-production", () => ({ readContextText: vi.fn() }));
vi.mock("src/components/iconify", () => ({ default: () => null }));

const SKILL = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const PROPOSAL_ID = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";
const TEXT = { before: "Answer from the refund policy.", after: "Ask for the order number, then answer from the refund policy.", policy: "Refunds are open for 30 days." };
const TAMPERED = "Refunds are open for 90 days.";
const UNAVAILABLE = "This file's content isn't available for inspection.";
const sha = (text) => createHash("sha256").update(text).digest("hex");
const listed = (path, text) => ({ path, sha256: sha(text), sizeBytes: text.length, flags: [] });

// The check's preview as the run mapper returns it: one skill, its proposal arm and its frozen base draft r4.
const proposalArm = { skillId: SKILL, digest: "sha256:after", version: null, draftRevision: null };
const baseArm = { skillId: SKILL, digest: "sha256:before", version: null, draftRevision: 4 };
const proposalBundle = { skillId: SKILL, digest: proposalArm.digest, files: [listed("SKILL.md", TEXT.after), listed("policy.md", TEXT.policy)] };
const baseBundle = { skillId: SKILL, digest: baseArm.digest, files: [listed("SKILL.md", TEXT.before), listed("policy.md", TEXT.policy)] };
const checkPreview = { fingerprint: "check-plan", assistProposalId: PROPOSAL_ID, candidate: proposalArm, base: baseArm, inventory: [proposalBundle, baseBundle], outboundFindings: [] };
const ARM = { proposal: "This skill · proposal", base: "This skill · base draft r4" };

// The proposal endpoint's record in its wire shape; the drawer maps it with the real mapAssist.
const usage = { known_input_tokens: 120, known_output_tokens: 40, known_total_tokens: 160, unknown_calls: 0, complete: true };
const cost = { known_estimate_usd: "0.00200000", reserved_estimate_usd: "0", unknown_calls: 0, complete: true, pricing_source: "fixture-prices" };
const diffEntry = (path, status, from, to) => ({ path, status, from_sha256: sha(from), to_sha256: sha(to), ...(status === "unchanged" ? {} : { from_text: from, to_text: to }) });
const capabilities = { before_digest: baseArm.digest, after_digest: proposalArm.digest, changes: [] };
const diff = { from: "draft", to: "draft", summary: { added: 0, removed: 0, modified: 1, unchanged: 1 }, files: [diffEntry("SKILL.md", "modified", TEXT.before, TEXT.after), diffEntry("policy.md", "unchanged", TEXT.policy, TEXT.policy)] };
const proposalFiles = { reason: "Ask for the order number before answering.", changed_paths: ["SKILL.md"], files: [{ path: "SKILL.md", content: TEXT.after }, { path: "policy.md", content: TEXT.policy }] };
const proposalRecord = (changes = {}) => ({
  id: PROPOSAL_ID, kind: "revise", status: "completed", base_revision: 4, base_digest: baseArm.digest, input_fingerprint: "assist-input",
  payload_expired: false, proposal: proposalFiles, comparison: { capabilities, diff }, verification: null,
  missing_information: [], exposed_case_ids: [], checks: null, error: null,
  metrics: { task_usage: usage, judge_usage: usage, task_cost: cost, judge_cost: cost, elapsed_ms: 1200, provider_duration_ms: 900 },
  ...changes,
});

function showInventory(record) {
  axios.get.mockResolvedValue({ data: { result: record } });
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const review = { fingerprint: checkPreview.fingerprint, reviewedAllFiles: false, noKnownAnswerKeys: false, classifications: [], falsePositiveSecretFindings: [] };
  return render(<QueryClientProvider client={queryClient}><MemoryRouter><TestInventoryReview subjectKind="skill" subjectId={SKILL} preview={checkPreview} value={review} onChange={vi.fn()} /></MemoryRouter></QueryClientProvider>);
}
const openRow = (path, arm) => fireEvent.click(screen.getByRole("row", { name: `View ${path} (${ARM[arm]})` }));

beforeEach(() => { vi.clearAllMocks(); vi.stubGlobal("crypto", webcrypto); });
afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

// Each arm opens its own text, read from the proposal; the author's current draft is never read.
const OPENED = [
  ["SKILL.md", "proposal", TEXT.after],
  ["SKILL.md", "base", TEXT.before],
  ["policy.md", "proposal", TEXT.policy],
  ["policy.md", "base", TEXT.policy],
];
// Anything that doesn't line up with the reviewed inventory is not shown.
const REFUSED = [
  ["the base draft is not the proposal's own", () => proposalRecord({ base_digest: "sha256:another-base" })],
  ["the diff no longer lists the file", () => proposalRecord({ comparison: { capabilities, diff: { ...diff, files: [] } } })],
  ["its text differs from the reviewed file", () => proposalRecord({ proposal: { ...proposalFiles, files: [{ path: "policy.md", content: TAMPERED }] } })],
  ["the proposal's files have expired", () => proposalRecord({ payload_expired: true, proposal: null, comparison: null })],
  ["the record is a different proposal", () => proposalRecord({ id: "cccccccc-cccc-4ccc-8ccc-cccccccccccc" })],
  ["the proposal has not finished", () => proposalRecord({ status: "running" })],
];

describe("files of an AI proposal check", () => {
  it("names both arms as the check's results do, in the source column and in every row and menu", () => {
    showInventory(proposalRecord());
    expect(screen.getAllByText(ARM.proposal)).toHaveLength(2);
    expect(screen.getAllByText(ARM.base)).toHaveLength(2);
    // The same paths are listed once per arm, so each row's name says which arm it opens.
    Object.values(ARM).forEach((arm) => {
      ["SKILL.md", "policy.md"].forEach((path) => {
        expect(screen.getByRole("row", { name: `View ${path} (${arm})` })).toBeInTheDocument();
        expect(screen.getByRole("button", { name: `Actions for ${path} (${arm})` })).toBeInTheDocument();
      });
    });
    // Nothing is read before a file is opened.
    expect(axios.get).not.toHaveBeenCalled();
  });

  it.each(OPENED)("shows %s from the %s arm, read from the proposal before any consent", async (path, arm, shown) => {
    showInventory(proposalRecord());
    openRow(path, arm);
    expect(await screen.findByText(shown)).toBeVisible();
    expect(screen.getByText("Matches the reviewed file.")).toBeVisible();
    expect(axios.get).toHaveBeenCalledOnce();
    const [url, config] = axios.get.mock.calls[0];
    expect(url).toContain(`/skills/${SKILL}/assist/${PROPOSAL_ID}/`);
    expect(config.headers).toEqual({ "X-Organization-Id": "org-7", "X-Workspace-Id": "ws-7" });
    expect(readSkillFile).not.toHaveBeenCalled();
  });

  it.each(REFUSED)("does not show the base draft's policy.md when %s", async (_, record) => {
    showInventory(record());
    openRow("policy.md", "base");
    expect(await screen.findByText(UNAVAILABLE)).toBeVisible();
    expect(screen.queryByText(TAMPERED)).toBeNull();
    expect(screen.queryByText(TEXT.policy)).toBeNull();
    expect(axios.get).toHaveBeenCalledOnce();
    expect(axios.get.mock.calls[0][0]).toContain(`/assist/${PROPOSAL_ID}/`);
    expect(readSkillFile).not.toHaveBeenCalled();
  });
});
