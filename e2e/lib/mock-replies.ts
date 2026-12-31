import { runDocker } from './docker-command';
import { resolveBackendContainer } from './simulate-seed';

// Exact answers of the mock model (stack/mock-llm/server.mjs, /__replies and
// /__requests). The mock has no host port, so the calls leave from the backend
// container. A rule matches on text of the user message, which must be unique
// to the test: rules of every scenario apply to every unscoped model call.

export interface ReplyRule {
  /** At least 12 characters (the mock refuses shorter ones). */
  user_contains: string;
  body: string;
}

const CALL_MOCK = `
import os, sys, urllib.request
data = sys.stdin.buffer.read()
request = urllib.request.Request(
    "http://mock-llm:8080" + os.environ["MOCK_PATH"],
    data=data or None,
    method=os.environ["MOCK_METHOD"],
    headers={"Content-Type": "application/json"},
)
print(urllib.request.urlopen(request, timeout=30).read().decode())
`;

function callMock(method: 'GET' | 'POST' | 'DELETE', path: string, body?: unknown): unknown {
  const stdout = runDocker(`Mock model ${method}`, [
    'exec', '-i', '-e', `MOCK_METHOD=${method}`, '-e', `MOCK_PATH=${path}`,
    resolveBackendContainer(), 'python', '-c', CALL_MOCK,
  ], { input: body === undefined ? '' : JSON.stringify(body) });
  return JSON.parse(stdout.trim());
}

/** Replaces every rule of the scenario. No match leaves the mock's usual echo. */
export function setMockReplies(scenario: string, rules: ReplyRule[]): void {
  callMock('POST', `/__replies/${scenario}`, rules);
}

export function clearMockReplies(scenario: string): void {
  callMock('DELETE', `/__replies/${scenario}`);
}

/** The model calls that a rule of the scenario answered, oldest first, as JSON text. */
export function mockCalls(scenario: string): string[] {
  const { requests } = callMock('GET', `/__requests/${scenario}`) as { requests: unknown[] };
  return requests.map((call) => JSON.stringify(call));
}
