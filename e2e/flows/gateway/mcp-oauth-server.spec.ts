import { test, expect } from '../../lib/fixtures';
import { flowAnnotation } from '../../lib/flow-meta';

// Browserless: exercises the MCP OAuth 2.1 authorization server metadata,
// JWKS, dynamic client registration, and consent API routes exposed by
// agentcc/urls_mcp_wellknown.py and agentcc/urls_mcp_oauth.py via actor.api.
const WELLKNOWN_OAUTH = '/.well-known/oauth-authorization-server/agentcc/mcp-oauth';
const WELLKNOWN_OIDC = '/.well-known/openid-configuration/agentcc/mcp-oauth';
const JWKS = '/agentcc/mcp-oauth/jwks.json';
const REGISTER = '/agentcc/mcp-oauth/register';
const CONSENTS = '/agentcc/mcp-oauth/consents/';
const UNKNOWN_CONSENT_REQUEST = '/agentcc/mcp-oauth/consent/e2e-unknown-request-id-000000/';
const UNKNOWN_CONSENT_DETAIL = '/agentcc/mcp-oauth/consents/99999999/';

interface AuthorizationServerMetadata {
  issuer: string;
  authorization_endpoint: string;
  token_endpoint: string;
  jwks_uri: string;
  registration_endpoint: string;
  revocation_endpoint: string;
  code_challenge_methods_supported: string[];
  authorization_response_iss_parameter_supported: boolean;
  client_id_metadata_document_supported: boolean;
}

interface JwksDocument {
  keys: Array<Record<string, unknown>>;
}

interface DynamicClientResponse {
  client_id: string;
  application_type: string;
  token_endpoint_auth_method: string;
  redirect_uris: string[];
}

interface ConsentListEnvelope {
  status: boolean;
  result: unknown[];
}

test('GW-E2E-041: MCP OAuth 2.1 discovery, JWKS, client registration, and consent API contracts', {
  tag: ['@flow'],
  annotation: flowAnnotation({
    id: 'GW-E2E-041',
    area: 'gateway',
    userGoal: 'MCP clients can discover the authorization server metadata and public JWKS, dynamically register a PKCE client, and signed-in members can query their organization consent API with unknown requests refused.',
    steps: [
      'fetch RFC 8414 and OIDC well-known discovery metadata for /agentcc/mcp-oauth',
      'fetch the authorization server JWKS document and verify no private JWK fields are exposed',
      'register a public PKCE client via POST /agentcc/mcp-oauth/register',
      'list live MCP OAuth consents for the signed-in organization member',
      'verify unknown pending consent requests and consent revocations return HTTP 404',
    ],
    backendChecks: [
      'Both /.well-known discovery documents advertise matching issuer, endpoints, S256-only PKCE, RFC 9207 iss, and CIMD support.',
      'GET /agentcc/mcp-oauth/jwks.json returns a JSON keys array containing zero private key parameters.',
      'POST /agentcc/mcp-oauth/register returns HTTP 201 with a generated mcpc_ client_id.',
      'GET /agentcc/mcp-oauth/consents/ returns HTTP 200 with a boolean status and result array.',
      'Unknown consent request and unknown consent revocation IDs return HTTP 404.',
    ],
  }),
}, async ({ actor }, testInfo) => {
  await testInfo.attach('seeded', {
    contentType: 'application/json',
    body: JSON.stringify({
      organizationId: actor.organizationId,
      workspaceId: actor.workspaceId,
    }),
  });

  const oauthMeta = await test.step('fetch RFC 8414 and OIDC well-known discovery metadata', async () => {
    const oauthReply = await actor.api.request<AuthorizationServerMetadata>('get', WELLKNOWN_OAUTH);
    expect(oauthReply.status).toBe(200);
    expect(oauthReply.body.issuer).toMatch(/\/agentcc\/mcp-oauth$/);
    expect(oauthReply.body.authorization_endpoint).toBe(`${oauthReply.body.issuer}/authorize`);
    expect(oauthReply.body.token_endpoint).toBe(`${oauthReply.body.issuer}/token`);
    expect(oauthReply.body.jwks_uri).toBe(`${oauthReply.body.issuer}/jwks.json`);
    expect(oauthReply.body.registration_endpoint).toBe(`${oauthReply.body.issuer}/register`);
    expect(oauthReply.body.revocation_endpoint).toBe(`${oauthReply.body.issuer}/revoke`);
    expect(oauthReply.body.code_challenge_methods_supported).toEqual(['S256']);
    expect(oauthReply.body.authorization_response_iss_parameter_supported).toBe(true);
    expect(oauthReply.body.client_id_metadata_document_supported).toBe(true);

    const oidcReply = await actor.api.request<AuthorizationServerMetadata>('get', WELLKNOWN_OIDC);
    expect(oidcReply.status).toBe(200);
    expect(oidcReply.body.issuer).toBe(oauthReply.body.issuer);
    return oauthReply.body;
  });

  await test.step('fetch public JWKS and confirm no private members leak', async () => {
    const jwksReply = await actor.api.request<JwksDocument>('get', JWKS);
    expect(jwksReply.status).toBe(200);
    expect(Array.isArray(jwksReply.body.keys)).toBe(true);
    for (const key of jwksReply.body.keys) {
      for (const forbidden of ['d', 'p', 'q', 'dp', 'dq', 'qi', 'k', 'oth']) {
        expect(key).not.toHaveProperty(forbidden);
      }
    }
  });

  await test.step('register a dynamic public PKCE MCP client', async () => {
    const regReply = await actor.api.request<DynamicClientResponse>('post', REGISTER, {
      data: {
        client_name: `e2e-mcp-oauth-${testInfo.workerIndex}-${Date.now().toString(36)}`,
        redirect_uris: ['https://client.example.test/oauth/callback'],
        token_endpoint_auth_method: 'none',
        grant_types: ['authorization_code', 'refresh_token'],
      },
    });
    expect(regReply.status).toBe(201);
    expect(regReply.body.client_id).toMatch(/^mcpc_/);
    expect(regReply.body.application_type).toBe('web');
    expect(regReply.body.token_endpoint_auth_method).toBe('none');
    expect(oauthMeta.registration_endpoint).toContain('/register');
  });

  await test.step('verify signed-in consent list and 404 refusals on unknown ids', async () => {
    const listReply = await actor.api.get<ConsentListEnvelope>(CONSENTS);
    expect(listReply.status).toBe(true);
    expect(Array.isArray(listReply.result)).toBe(true);

    const missingReq = await actor.api.request('get', UNKNOWN_CONSENT_REQUEST);
    expect(missingReq.status).toBe(404);

    const missingDel = await actor.api.request('delete', UNKNOWN_CONSENT_DETAIL);
    expect(missingDel.status).toBe(404);
  });
});
