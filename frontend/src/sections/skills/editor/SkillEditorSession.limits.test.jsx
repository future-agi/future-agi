vi.mock('./useDraftChecks', () => ({ default: () => ({ current: true, pending: false, checks: { summary: { errors: 0, warnings: 0 }, items: [] } }) }));
import { afterEach, expect, it, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import SkillEditorSession from './SkillEditorSession';

const server = vi.hoisted(() => ({ maxFiles: undefined }));
vi.mock('src/api/skills', () => ({
  // A real mutation reports isPending: false. Without it the session's `locked` is undefined and FileTree's readOnly default (true) hides the file actions.
  useSaveSkillDraft: () => ({ mutateAsync: vi.fn(), isPending: false }), useDiscardSkillDraft: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useSkillsLimits: () => ({ data: server.maxFiles ? { MAX_FILES: server.maxFiles } : undefined }),
  getSkillErrorCode: (error) => error.code,
}));
vi.mock('src/api/skills/testing', () => ({ useSkillV11Scope: () => ({ identity: 'org:workspace:user', enabled: true }), useSkillTestingOptions: () => ({ data: { assistEnabled: false } }) }));
vi.mock('src/api/skills/context-skill-inventory', () => ({ useLinkedSkillUpstream: () => ({}) }));
vi.mock('./SkillFileEditor', () => ({ default: ({ file }) => <textarea aria-label="File content" value={file.content} readOnly /> }));
vi.mock('./PublishDialog', () => ({ default: () => null }));
vi.mock('./DraftChecksPanel', () => ({ default: () => null }));
vi.mock('../tests/EditorTestsPanel', () => ({ default: () => null }));
vi.mock('../assist/AssistPanel', () => ({ default: () => null }));

const skill = { id: 'skill-id', name: 'sample-skill', latestVersion: 2, permissions: { canRunTests: true } };
const files = (root, count) => Array.from({ length: count }, (_, index) => ({ path: index ? `file-${index}.md` : root, content: '' }));
const skillDraft = (count) => ({ baseVersion: 2, note: '', revision: 4, files: files('SKILL.md', count) });
const digest = `sha256:${'a'.repeat(64)}`;
const contextDraft = (count) => ({ baseVersion: 2, note: '', revision: 4, files: files('AGENTS.md', count), description: 'Purpose', contextSpec: { description: 'Purpose', links: [] }, resolvedLock: { schema: 1, links: [] }, digest, recoveryDigest: digest });
const contextApi = { saveDraft: vi.fn(), saveInput: (draft, revision) => ({ ...draft, revision }), discardDraft: vi.fn() };
const props = (kind, count) => kind === 'agent_context'
  ? { kind, scopeKey: 'org:workspace:user:context', resourceApi: contextApi, initialDraft: contextDraft(count) }
  : { initialDraft: skillDraft(count) };
afterEach(() => { cleanup(); server.maxFiles = undefined; });

// The real FileTree, so "Add file" follows the bound the session passes it. Context drafts are checked against the same bound.
it.each([
  ['skill', 300, 201, true],
  ['skill', 300, 300, false],
  ['skill', undefined, 200, false],
  ['agent_context', 300, 201, true],
])('in a %s draft with a server file limit of %s and %s files, Add file is enabled: %s', (kind, maxFiles, count, enabled) => {
  server.maxFiles = maxFiles;
  render(<MemoryRouter><SkillEditorSession skill={skill} refetchDraft={vi.fn()} {...props(kind, count)} /></MemoryRouter>);
  const create = screen.getByRole('button', { name: 'Add file' });
  if (enabled) expect(create).toBeEnabled();
  else expect(create).toBeDisabled();
});
