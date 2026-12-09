import { isContractedApiPath } from 'src/api/contracts/api-surface';
import { createAssertionMinter } from 'src/sections/omega/shared/sessionAssertion';

const WORKSPACE_SKILLS_BASE = '/omega/api/workspace/skills';
const DRAFT_STORAGE_PREFIX = 'fa:skills:draft:';
const mintAssertion = createAssertionMinter();
let cachedAssertion = null;
let inflightAssertion = null;
const inflightGets = new Map();

async function resolveAssertionToken() {
  const now = Date.now();
  if (cachedAssertion && cachedAssertion.expiresAt - now > 5000) {
    return cachedAssertion.token;
  }
  if (!inflightAssertion) {
    inflightAssertion = mintAssertion()
      .then((res) => {
        if (res?.token) {
          cachedAssertion = {
            token: res.token,
            expiresAt: Math.min(res.expiresAt || now + 15000, now + 15000),
          };
          return res.token;
        }
        return null;
      })
      .catch(() => null)
      .finally(() => {
        inflightAssertion = null;
      });
  }
  return inflightAssertion;
}

export function isWorkspaceSkillsBridgeActive() {
  return !isContractedApiPath('/model-hub/skills/');
}

function parseFrontmatter(instructions = '') {
  const text = String(instructions || '');
  const match = text.match(/^---\s*\n([\s\S]*?)\n---\s*\n?/);
  if (!match) return { tags: [], frontmatter: {}, body: text };
  const raw = match[1];
  const frontmatter = {};
  raw.split('\n').forEach((line) => {
    const idx = line.indexOf(':');
    if (idx === -1) return;
    const key = line.slice(0, idx).trim();
    const val = line.slice(idx + 1).trim();
    if (!key) return;
    if (val.startsWith('[') && val.endsWith(']')) {
      frontmatter[key] = val
        .slice(1, -1)
        .split(',')
        .map((item) => item.trim().replace(/^["']|["']$/g, ''))
        .filter(Boolean);
    } else {
      frontmatter[key] = val.replace(/^["']|["']$/g, '');
    }
  });
  const tags = Array.isArray(frontmatter.tags) ? frontmatter.tags : [];
  return { tags, frontmatter, body: text.slice(match[0].length) };
}

function estimateTokens(text = '') {
  return Math.max(1, Math.ceil(String(text || '').length / 4));
}

function byteLength(text = '') {
  return new TextEncoder().encode(String(text || '')).length;
}

function draftKey(id) {
  return `${DRAFT_STORAGE_PREFIX}${id}`;
}

function readStoredDraft(id) {
  try {
    const raw = window.sessionStorage.getItem(draftKey(id));
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

function writeStoredDraft(id, draft) {
  try {
    if (!draft) window.sessionStorage.removeItem(draftKey(id));
    else window.sessionStorage.setItem(draftKey(id), JSON.stringify(draft));
  } catch {
    // Ignore storage quota or SSR errors.
  }
}

async function workspaceRequest(path, { method = 'GET', body, signal } = {}) {
  const isGet = method === 'GET';
  if (!isGet) inflightGets.clear();
  if (isGet && inflightGets.has(path)) {
    const cached = inflightGets.get(path);
    if (Date.now() - cached.at < 2500) {
      return cached.promise;
    }
    inflightGets.delete(path);
  }
  const run = async () => {
    const headers = { Accept: 'application/json' };
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    const token = await resolveAssertionToken();
    if (token) headers.Authorization = `Bearer ${token}`;
    const response = await fetch(`${WORKSPACE_SKILLS_BASE}${path}`, {
      method,
      headers,
      signal: isGet ? undefined : signal,
      ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
    });
    let payload = null;
    try {
      payload = await response.json();
    } catch {
      payload = null;
    }
    if (!response.ok) {
      if (response.status === 401) cachedAssertion = null;
      const error = new Error(
        payload?.message || payload?.error || `Workspace skills request failed (${response.status}).`,
      );
      error.status = response.status;
      error.code = payload?.code || 'workspace_skills_error';
      error.response = { status: response.status, data: payload };
      throw error;
    }
    return payload || {};
  };
  const promise = run();
  if (isGet) {
    inflightGets.set(path, { at: Date.now(), promise });
    promise.catch(() => inflightGets.delete(path));
  }
  return promise;
}

function mapWorkspaceRevision(rev, skillFallback = {}) {
  const instructions = rev.instructions ?? skillFallback.instructions ?? '';
  const { frontmatter } = parseFrontmatter(instructions);
  const sizeBytes = byteLength(instructions);
  const sha256 = rev.digest || skillFallback.digest || '0000000000000000';
  const number = Number(rev.revision ?? skillFallback.revision ?? 1);
  return {
    id: `${rev.id || skillFallback.id}-v${number}`,
    number,
    digest: sha256,
    note: rev.note || (number === 1 ? 'Initial revision' : `Revision v${number}`),
    createdAt: rev.createdAt || rev.updatedAt || skillFallback.createdAt || new Date().toISOString(),
    createdBy: { id: 'workspace', name: 'Workspace' },
    fileCount: 1,
    totalBytes: sizeBytes,
    labels: number === Number(skillFallback.revision ?? number) ? ['production'] : [],
    source: null,
    frontmatter: {
      name: rev.name || skillFallback.name || '',
      description: rev.description || skillFallback.description || '',
      ...frontmatter,
    },
    files: [
      {
        path: 'SKILL.md',
        sizeBytes,
        sha256,
        tokenEstimate: estimateTokens(instructions),
        content: instructions,
      },
    ],
  };
}

function mapWorkspaceSkill(skill, canManage = true) {
  const instructions = skill.instructions || '';
  const { tags } = parseFrontmatter(instructions);
  const revision = Number(skill.revision ?? 1);
  const storedDraft = readStoredDraft(skill.id);
  const active = skill.status !== 'archived';
  const labels = active
    ? [
        {
          name: 'production',
          version: revision,
          versionId: `${skill.id}-v${revision}`,
          updatedAt: skill.updatedAt || skill.createdAt,
          updatedBy: { id: 'workspace', name: 'Workspace' },
          isProtected: false,
          canMove: canManage,
          canRemove: false,
          releaseRevision: revision,
        },
      ]
    : [];
  return {
    id: skill.id,
    name: skill.name,
    description: skill.description || '',
    tags: Array.isArray(skill.tags) ? skill.tags : tags,
    releaseRevision: revision,
    protectedLabelNames: [],
    permissions: {
      canManageLabelProtection: canManage,
      canArchive: canManage,
      canRunTests: false,
    },
    latestVersion: revision,
    labels,
    hasDraft: Boolean(storedDraft),
    updatedAt: skill.updatedAt || skill.createdAt,
    updatedBy: { id: 'workspace', name: 'Workspace' },
    createdAt: skill.createdAt || skill.updatedAt,
    createdBy: { id: 'workspace', name: 'Workspace' },
    fetches7d: 0,
    fileCount: 1,
    latest: instructions ? mapWorkspaceRevision(skill, skill) : undefined,
    drafts: storedDraft
      ? [
          {
            user: { id: 'workspace', name: 'You' },
            updatedAt: storedDraft.updatedAt,
            baseVersion: storedDraft.baseVersion,
            isMine: true,
          },
        ]
      : [],
    archivedAt: active ? null : skill.updatedAt || skill.createdAt,
  };
}

const STARTER_TEMPLATES = [
  {
    id: 'incident-triage',
    name: 'incident-triage',
    title: 'Incident Triage',
    description: 'Severity classification, evidence collection, and SLA escalation runbook.',
    tags: ['operations', 'sre'],
    files: [
      {
        path: 'SKILL.md',
        content:
          '---\ncategory: operations\ntags: [operations, sre]\n---\n\n# Incident Triage\n\n- Confirm customer impact and assign severity (SEV-1 to SEV-4).\n- Collect failing trace IDs and recent deploy digests.\n- Post structured updates every 15 minutes until mitigated.\n',
      },
    ],
  },
  {
    id: 'code-review',
    name: 'code-review',
    title: 'Code Review Standards',
    description: 'Verify security boundaries, error handling, and design-system conformance.',
    tags: ['engineering', 'review'],
    files: [
      {
        path: 'SKILL.md',
        content:
          '---\ncategory: engineering\ntags: [engineering, review]\n---\n\n# Code Review Standards\n\n- Check authentication and tenant isolation boundaries.\n- Confirm tests exercise failure paths and edge inputs.\n- Flag hardcoded credentials or non-semantic styling.\n',
      },
    ],
  },
  {
    id: 'customer-support',
    name: 'customer-escalation',
    title: 'Customer Escalation Guard',
    description: 'Policy-compliant triage for billing, refunds, and enterprise account changes.',
    tags: ['support', 'policy'],
    files: [
      {
        path: 'SKILL.md',
        content:
          '---\ncategory: support\ntags: [support, policy]\n---\n\n# Customer Escalation Guard\n\n- Verify account ownership before disclosing billing details.\n- Escalate refund requests above policy thresholds to a human approver.\n- Summarize resolution steps and ticket reference clearly.\n',
      },
    ],
  },
  {
    id: 'blank',
    name: 'blank-skill',
    title: 'Blank Skill',
    description: 'Start from a clean SKILL.md document.',
    tags: [],
    files: [
      {
        path: 'SKILL.md',
        content: '---\ntags: []\n---\n\n# Instructions\n\nDescribe when the agent should load this skill and what steps to follow.\n',
      },
    ],
  },
];

function filterAndPaginate(items, params = {}) {
  const search = String(params.search || '').trim().toLowerCase();
  const tag = String(params.tag || '').trim().toLowerCase();
  const label = String(params.label || '').trim().toLowerCase();
  const sort = params.sort || 'updated';
  const order = params.order === 'asc' ? 1 : -1;
  const page = Math.max(1, Number(params.page || 1));
  const pageSize = Math.max(1, Number(params.page_size || params.pageSize || 25));

  const filtered = items.filter((item) => {
    if (tag && !item.tags.some((t) => t.toLowerCase() === tag)) return false;
    if (label && !item.labels.some((l) => l.name.toLowerCase() === label)) return false;
    if (!search) return true;
    const hay = [item.name, item.description, item.id, ...item.tags].join(' ').toLowerCase();
    return hay.includes(search);
  });

  filtered.sort((a, b) => {
    if (sort === 'name') return a.name.localeCompare(b.name) * order;
    if (sort === 'created') return (Date.parse(a.createdAt || 0) - Date.parse(b.createdAt || 0)) * order;
    return (Date.parse(a.updatedAt || 0) - Date.parse(b.updatedAt || 0)) * order;
  });

  const count = filtered.length;
  const totalPages = Math.max(1, Math.ceil(count / pageSize));
  const start = (page - 1) * pageSize;
  const results = filtered.slice(start, start + pageSize);
  return {
    results,
    count,
    page,
    pageSize,
    totalPages,
    stats: {
      total: items.length,
      inProduction: items.filter((item) => item.labels.some((l) => l.name === 'production')).length,
      fetches7d: 0,
      myDrafts: items.filter((item) => item.hasDraft).length,
    },
  };
}

export async function bridgeListSkills(params = {}, { signal } = {}) {
  const data = await workspaceRequest('', { signal });
  const canManage = data.canManage !== false;
  const active = (data.skills || [])
    .filter((item) => item.status !== 'archived')
    .map((item) => mapWorkspaceSkill(item, canManage));
  return filterAndPaginate(active, params);
}

export async function bridgeListArchivedSkills(params = {}, { signal } = {}) {
  const data = await workspaceRequest('', { signal });
  const canManage = data.canManage !== false;
  const archived = (data.skills || [])
    .filter((item) => item.status === 'archived')
    .map((item) => mapWorkspaceSkill(item, canManage));
  return filterAndPaginate(archived, params);
}

export async function bridgeGetSkill(id, { signal } = {}) {
  const data = await workspaceRequest(`/${encodeURIComponent(id)}`, { signal });
  return mapWorkspaceSkill(data.skill, data.canManage !== false);
}

export async function bridgeGetSkillVersions(id, params = {}, { signal } = {}) {
  const [detail, revData] = await Promise.all([
    workspaceRequest(`/${encodeURIComponent(id)}`, { signal }),
    workspaceRequest(`/${encodeURIComponent(id)}/revisions`, { signal }),
  ]);
  const skill = detail.skill || { id };
  const mapped = (revData.revisions || [])
    .map((rev) => mapWorkspaceRevision(rev, skill))
    .sort((a, b) => b.number - a.number);
  const page = Math.max(1, Number(params.page || 1));
  const pageSize = Math.max(1, Number(params.page_size || params.pageSize || 25));
  const start = (page - 1) * pageSize;
  return {
    results: mapped.slice(start, start + pageSize),
    count: mapped.length,
    page,
    pageSize,
    totalPages: Math.max(1, Math.ceil(mapped.length / pageSize)),
  };
}

export async function bridgeGetSkillVersion(id, number, { signal } = {}) {
  try {
    const data = await workspaceRequest(`/${encodeURIComponent(id)}/revisions/${encodeURIComponent(number)}`, { signal });
    const rev = data.skill || data.revision || data;
    return mapWorkspaceRevision(rev, { id, revision: number });
  } catch {
    const detail = await workspaceRequest(`/${encodeURIComponent(id)}`, { signal });
    return mapWorkspaceRevision(detail.skill || { id, revision: number }, detail.skill || { id });
  }
}

export async function bridgeReadSkillFile(id, number, path = 'SKILL.md', { signal } = {}) {
  const version = await bridgeGetSkillVersion(id, number, { signal });
  const file = version.files?.[0] || { path: 'SKILL.md', content: '', sha256: version.digest, sizeBytes: 0 };
  return {
    path: path || file.path,
    text: file.content || '',
    sha256: file.sha256,
    sizeBytes: file.sizeBytes,
  };
}

export async function bridgeCompareSkillVersions(id, from, to, { signal } = {}) {
  const [fromVer, toVer] = await Promise.all([
    bridgeGetSkillVersion(id, from, { signal }),
    bridgeGetSkillVersion(id, to, { signal }),
  ]);
  const fromFile = fromVer.files?.[0] || { content: '', sha256: fromVer.digest };
  const toFile = toVer.files?.[0] || { content: '', sha256: toVer.digest };
  const changed = fromFile.content !== toFile.content;
  return {
    from: { kind: 'version', version: Number(from), label: `v${from}` },
    to: { kind: 'version', version: Number(to), label: `v${to}` },
    summary: { added: 0, removed: 0, modified: changed ? 1 : 0 },
    files: [
      {
        path: 'SKILL.md',
        status: changed ? 'modified' : 'unchanged',
        fromSha256: fromFile.sha256,
        toSha256: toFile.sha256,
        fromText: fromFile.content || '',
        toText: toFile.content || '',
      },
    ],
  };
}

export async function bridgeGetSkillTemplates() {
  return STARTER_TEMPLATES.map((tpl) => ({
    ...tpl,
    files: tpl.files.map((file) => ({
      ...file,
      sizeBytes: byteLength(file.content),
      sha256: `tpl-${tpl.id}`,
      tokenEstimate: estimateTokens(file.content),
    })),
  }));
}

export async function bridgeGetSkillDraft(id) {
  return readStoredDraft(id);
}

export async function bridgeSaveSkillDraft(id, { files, note, baseVersion, revision }) {
  const next = {
    baseVersion: baseVersion ?? 1,
    files: files || [],
    note: note || '',
    revision: Number(revision || 0) + 1,
    updatedAt: new Date().toISOString(),
    source: null,
    recoveryDigest: null,
  };
  writeStoredDraft(id, next);
  return next;
}

export async function bridgeDiscardSkillDraft(id) {
  writeStoredDraft(id, null);
}

export async function bridgeCreateSkill(input = {}) {
  const template = STARTER_TEMPLATES.find((item) => item.id === input.templateId);
  const providedFile = Array.isArray(input.files)
    ? input.files.find((f) => f.path === 'SKILL.md') || input.files[0]
    : null;
  const instructions =
    input.instructions ||
    providedFile?.content ||
    template?.files?.[0]?.content ||
    `---\ntags: [${(input.tags || []).join(', ')}]\n---\n\n# ${input.name || 'New Skill'}\n\n${input.description || ''}\n`;
  const data = await workspaceRequest('', {
    method: 'POST',
    body: {
      name: input.name,
      description: input.description || '',
      instructions,
    },
  });
  return mapWorkspaceSkill(data.skill, data.canManage !== false);
}

export async function bridgePublishSkillDraft(id, { note } = {}) {
  const detail = await workspaceRequest(`/${encodeURIComponent(id)}`);
  const existing = detail.skill || {};
  const draft = readStoredDraft(id);
  const skillFile = draft?.files?.find((f) => f.path === 'SKILL.md') || draft?.files?.[0];
  const nextInstructions = skillFile?.content ?? existing.instructions ?? '';
  const data = await workspaceRequest(`/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: {
      expectedRevision: existing.revision,
      name: existing.name,
      description: existing.description || '',
      instructions: nextInstructions,
    },
  });
  writeStoredDraft(id, null);
  const updated = data.skill || existing;
  const version = mapWorkspaceRevision({ ...updated, note }, updated);
  return {
    releaseRevision: updated.revision,
    evidence: null,
    version,
    unchanged: false,
    checks: bridgeRunSkillChecks({ files: [{ path: 'SKILL.md', content: nextInstructions }] }),
    skill: mapWorkspaceSkill(updated, true),
  };
}

export async function bridgeRestoreSkillVersion(id, { number, note } = {}) {
  const [detail, target] = await Promise.all([
    workspaceRequest(`/${encodeURIComponent(id)}`),
    bridgeGetSkillVersion(id, number),
  ]);
  const existing = detail.skill || {};
  const instructions = target.files?.[0]?.content ?? existing.instructions ?? '';
  const data = await workspaceRequest(`/${encodeURIComponent(id)}`, {
    method: 'PATCH',
    body: {
      expectedRevision: existing.revision,
      name: existing.name,
      description: existing.description || '',
      instructions,
    },
  });
  const updated = data.skill || existing;
  return {
    releaseRevision: updated.revision,
    evidence: null,
    version: mapWorkspaceRevision({ ...updated, note: note || `Restored from v${number}` }, updated),
    unchanged: false,
    checks: bridgeRunSkillChecks({ files: [{ path: 'SKILL.md', content: instructions }] }),
    skill: mapWorkspaceSkill(updated, true),
  };
}

export async function bridgeArchiveSkill(id, expectedRevision) {
  let revision = expectedRevision;
  if (revision == null) {
    const detail = await workspaceRequest(`/${encodeURIComponent(id)}`);
    revision = detail.skill?.revision;
  }
  await workspaceRequest(`/${encodeURIComponent(id)}/archive`, {
    method: 'POST',
    body: { expectedRevision: revision },
  });
  return id;
}

export async function bridgeLoadRestoreReview(id) {
  const skill = await bridgeGetSkill(id);
  return {
    subjectId: skill.id,
    releaseRevision: skill.releaseRevision,
    reviewFingerprint: `ws-restore-${skill.id}-${skill.releaseRevision}`,
    labels: [],
    blocked: false,
    blockers: [],
  };
}

export async function bridgeRestoreArchivedSkill(id) {
  try {
    const data = await workspaceRequest(`/${encodeURIComponent(id)}/restore`, {
      method: 'POST',
      body: {},
    });
    return mapWorkspaceSkill(data.skill, true);
  } catch {
    const detail = await workspaceRequest(`/${encodeURIComponent(id)}`);
    const skill = detail.skill || {};
    const recreated = await workspaceRequest('', {
      method: 'POST',
      body: {
        name: skill.name,
        description: skill.description || '',
        instructions: skill.instructions || '',
      },
    });
    return mapWorkspaceSkill(recreated.skill, true);
  }
}

export async function bridgeGetSkillLabels(id, { signal } = {}) {
  const skill = await bridgeGetSkill(id, { signal });
  return skill.labels || [];
}

export async function bridgeGetSkillLabelHistory(id, { signal } = {}) {
  const versions = await bridgeGetSkillVersions(id, {}, { signal });
  return {
    results: versions.results.map((ver) => ({
      eventId: `${id}-evt-${ver.number}`,
      label: 'production',
      fromVersion: ver.number > 1 ? ver.number - 1 : null,
      toVersion: ver.number,
      actor: ver.createdBy,
      releaseRevision: ver.number,
      note: ver.note,
      createdAt: ver.createdAt,
    })),
    count: versions.count,
    page: 1,
    pageSize: 25,
    totalPages: 1,
  };
}

export async function bridgeGetSkillUsage(id, days = 7) {
  return {
    days,
    total: 0,
    byDay: [],
    byChannel: {},
    byVersion: [],
    consumers: [],
    lastFetchedAt: null,
    firstFetchedOn: null,
  };
}

export function bridgeRunSkillChecks(input = {}) {
  const files = Array.isArray(input.files) ? input.files : [];
  const main = files.find((f) => f.path === 'SKILL.md') || files[0] || { content: '' };
  const text = main.content || '';
  const { frontmatter } = parseFrontmatter(text);
  const items = [];
  if (!text.trim()) {
    items.push({ severity: 'error', path: 'SKILL.md', message: 'SKILL.md cannot be empty.' });
  }
  const skillMdTokens = estimateTokens(text);
  return {
    items,
    summary: {
      errors: items.filter((item) => item.severity === 'error').length,
      warnings: items.filter((item) => item.severity === 'warning').length,
      infos: items.filter((item) => item.severity === 'info').length,
    },
    tokens: {
      metadata: Math.min(skillMdTokens, 40),
      skillMd: skillMdTokens,
      total: skillMdTokens,
    },
    frontmatter,
  };
}
