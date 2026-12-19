import { request, type APIRequestContext, type BrowserContext } from '@playwright/test';
import { E2E } from './env';

export type GoogleCase = 'valid' | 'signature' | 'issuer' | 'audience' | 'expired' | 'unknown' | 'rotated';
export interface GoogleEvent { kind: 'authorization' | 'token' | 'jwks'; scenario: string | null }

/** Only the owned TLS provider uses the self-signed fixture certificate. */
export async function googleFixture() {
  const url = new URL(E2E.googleMockUrl);
  if (url.protocol !== 'https:' || url.hostname !== 'localhost') throw new Error('Google fixture must be owned localhost HTTPS');
  // One request context per call. The fixture is an HTTP/1.0 server that
  // closes every connection; a second request on a shared context was
  // dropped with "socket hang up" (AUTH-E2E-005), while the first request of
  // every context succeeded.
  const once = async <T>(run: (api: APIRequestContext) => Promise<T>): Promise<T> => {
    const api = await request.newContext({ baseURL: url.origin, ignoreHTTPSErrors: true });
    try {
      return await run(api);
    } finally {
      await api.dispose();
    }
  };
  // The host-to-container hop on the standalone stack can drop a fresh TLS
  // connection mid-handshake (the provider logs SSLEOFError for it). Retry
  // only that transport drop, up to 3 tries with a short backoff; an HTTP
  // error status or any other failure is never retried.
  const call = async <T>(run: (api: APIRequestContext) => Promise<T>): Promise<T> => {
    for (let attempt = 1; ; attempt++) {
      try {
        return await once(run);
      } catch (error) {
        const dropped = /socket hang up|ECONNRESET/.test(String((error as Error)?.message ?? error));
        if (!dropped || attempt >= 3) throw error;
        await new Promise(resolve => setTimeout(resolve, 500 * attempt));
      }
    }
  };
  return {
    async configure(context: BrowserContext, email: string, mode: GoogleCase) {
      const { scenario } = await call(async api => {
        const response = await api.post('/scenario', { data: { email, mode } });
        if (response.status() !== 201) throw new Error(`Google fixture scenario refused: ${response.status()}`);
        return await response.json() as { scenario: string };
      });
      await context.addCookies([
        { name: 'e2e_google_scenario', value: scenario, url: 'https://mock-google:28443', secure: true, sameSite: 'Lax' },
      ]);
      return scenario;
    },
    async events(): Promise<GoogleEvent[]> {
      return call(async api => {
        const response = await api.get('/events');
        if (!response.ok()) throw new Error(`Google fixture events unavailable: ${response.status()}`);
        return await response.json() as GoogleEvent[];
      });
    },
    dispose: async () => {},
  };
}
