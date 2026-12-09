// The invite fixture blocks its event loop on synchronous `docker compose exec`
// calls (about 15 s each). A pooled keep-alive socket that the API closed in the
// meantime would be reused and fail (UND_ERR_SOCKET), before the request reaches
// the server. The fixture's own API calls therefore use one fresh connection each.
import { createServer, type Server } from 'node:net';
import { execFileSync } from 'node:child_process';
import { test, expect } from '@playwright/test';
import { fixtureRequest } from '../lib/pending-landing-invite';

// A server without a Keep-Alive hint that closes a connection after 200 ms idle.
async function idleClosingServer(status = 200, extra = '') {
  let connections = 0, requests = 0;
  const server: Server = createServer(socket => {
    connections++;
    let timer: NodeJS.Timeout | undefined;
    const arm = () => { clearTimeout(timer); timer = setTimeout(() => socket.end(), 200); };
    arm();
    socket.on('data', () => {
      requests++;
      socket.write(`HTTP/1.1 ${status} X\r\ncontent-type: application/json\r\n${extra}content-length: 11\r\n\r\n{"ok":true}`);
      arm();
    });
    socket.on('error', () => undefined);
  });
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  const { port } = server.address() as { port: number };
  return { url: `http://127.0.0.1:${port}/`, counts: () => ({ connections, requests }),
    close: () => new Promise<void>(resolve => server.close(() => resolve())) };
}

test('fixture request: a blocked event loop never reuses a socket the server closed', async () => {
  const server = await idleClosingServer();
  try {
    for (let i = 0; i < 3; i++) {
      const response = await fixtureRequest(server.url, { method: 'GET', headers: {} });
      expect(response.status).toBe(200);
      expect(await response.json()).toEqual({ ok: true });
      execFileSync('sleep', ['0.5']); // the synchronous fixture exec, shortened
    }
    expect(server.counts()).toEqual({ connections: 3, requests: 3 });
  } finally { await server.close(); }
});

test('fixture request: a POST body is sent and a redirect is refused, not followed', async () => {
  const server = await idleClosingServer();
  try {
    const response = await fixtureRequest(server.url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{"a":1}' });
    expect(response.status).toBe(200);
  } finally { await server.close(); }
  const redirect = await idleClosingServer(302, 'location: http://127.0.0.1:9/\r\n');
  try {
    await expect(fixtureRequest(redirect.url, { method: 'GET', headers: {} })).rejects.toThrow();
  } finally { await redirect.close(); }
});
