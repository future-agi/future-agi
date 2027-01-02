import type { APIRequestContext } from '@playwright/test';
import { expect } from '@playwright/test';
import { readdirSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { E2E } from './env';
import { knowledgeHeaders, type KnowledgeActor } from './kb-upload';

export const AGENT_SOURCE_DIR = fileURLToPath(new URL('../fixtures/agent-source', import.meta.url));
export const AGENT_SOURCE_NAME = 'agent-source';

export interface UploadedSource { source_id: string; name: string; file_count: number; total_bytes: number }

export interface UploadAgentSourceOptions {
  /** Distinct comment appended to main.py so repeated scans in one workspace do not hit scan reuse. */
  contentTag?: string;
}

export async function uploadAgentSource(
  req: APIRequestContext,
  actor: KnowledgeActor,
  name: string = AGENT_SOURCE_NAME,
  options: UploadAgentSourceOptions = {},
): Promise<UploadedSource> {
  if (new URL(E2E.apiUrl).hostname !== 'localhost') throw new Error('agent source fixture requires localhost');
  const tag = options.contentTag?.replace(/[\r\n]+/g, ' ').trim();
  const form = new FormData();
  for (const file of readdirSync(AGENT_SOURCE_DIR).sort()) {
    let bytes = readFileSync(path.join(AGENT_SOURCE_DIR, file));
    if (file === 'main.py' && tag) {
      bytes = Buffer.concat([bytes, Buffer.from(`\n# ${tag}\n`, 'utf8')]);
    }
    form.append('files', new Blob([bytes]), file);
    form.append('paths', file);
  }
  form.append('name', name);
  const response = await req.post(`${E2E.apiUrl}/simulate/api/harness-jobs/sources/`, {
    headers: knowledgeHeaders(actor), multipart: form,
  });
  expect(response.status(), await response.text()).toBe(201);
  return (await response.json()) as UploadedSource;
}
