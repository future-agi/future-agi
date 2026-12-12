// Helpers for the hosted connect walk (flows/connectors/hosted-connect-end-user.spec.ts):
// a tiny "developer app" the test serves over local HTTPS, the gateway key an app's
// backend would use for its end users, and reads of what the upstream mock received.
// Nothing here prints or stores a credential: tokens are compared by SHA-256 only.
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdtempSync, readFileSync, rmSync } from "node:fs";
import type { ServerResponse } from "node:http";
import { createServer, type Server } from "node:https";
import { tmpdir } from "node:os";
import { join } from "node:path";
import type { AddressInfo } from "node:net";
import { fileURLToPath } from "node:url";
import { request, type APIRequestContext } from "@playwright/test";
import { E2E } from "./env";
import { GATEWAY_ADMIN_TOKEN } from "./gateway-admin";

/** The mock upstream's address on the public test network (e2e/lib/public-network.ts). The
 * host reaches the docker bridge directly, so the browser maps the name to it. */
export const MOCK_HOST = "mcp.e2e-public.test";
export const MOCK_IP = "11.88.0.13";
// The mock vendor's public-numbered address makes its consent page a public origin; the app's mark it
// shows is served by this stack's API on localhost, which Chromium's local network access checks would
// hold for a permission prompt. A real vendor's page loads a deployment's public mark without one.
export const BROWSER_ARGS = [
  `--host-resolver-rules=MAP ${MOCK_HOST} ${MOCK_IP}`,
  "--disable-features=LocalNetworkAccessChecks,BlockInsecurePrivateNetworkRequests,PrivateNetworkAccessSendPreflights",
];

/** The name the developer's organization shows end users, on its own pages and Future AGI's. */
export const APP_NAME = "Acme Travel";
/** The app's public website as the organization records it (a synthetic name under the reserved
 * .example TLD, never fetched): a vendor's consent page shows its host. */
export const APP_WEBSITE = "https://acme-travel.example";
export const APP_SITE_HOST = new URL(APP_WEBSITE).host;
/** The app's logo: a synthetic 256x256 PNG made for this fixture (fixtures/hosted-connect/). */
export const APP_LOGO_PNG = fileURLToPath(
  new URL("../fixtures/hosted-connect/acme-travel-logo.png", import.meta.url),
);

/** The app's profile as the organization sends it with its hosted connect settings
 * (PUT /agentcc/hosted-connect-settings/ "app"): its website and its logo, base64. */
export const appProfile = () => ({
  website: APP_WEBSITE,
  logo_png: readFileSync(APP_LOGO_PNG).toString("base64"),
});

const sha256 = (value: string) =>
  createHash("sha256").update(value).digest("hex");

export interface DeveloperApp {
  /** https://localhost:<port>, the origin the organization registers. */
  origin: string;
  /** What the app's backend answered to its last confirm call, per link id. */
  confirms: Map<string, { status: number }>;
  /** Make the backend's confirm send this proof instead of the one the page gives it. */
  tamperNextProof(): void;
  /** Hold the next confirm: the backend keeps the link id and proof the page gives it and sends
   * the page on to Future AGI's continue page without calling the org API yet. */
  holdNextConfirm(): void;
  /** Make the held confirm now, the same call as any other; the org API's status. */
  release(): Promise<number>;
  close(): Promise<void>;
}

/** What the developer's app connects: the server its links are for and what its users call it. */
export interface DeveloperAppTarget {
  serverId: string;
  vendor: string;
}

const escapeHtml = (value: string) =>
  value.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);

/** The reference the app's proof-failed page shows for a link: "HC-" and the link id's first
 * eight hex digits, upper-cased. */
export const referenceOf = (linkId: string) =>
  `HC-${linkId
    .replace(/[^0-9a-f]/gi, "")
    .slice(0, 8)
    .toUpperCase()
    .padEnd(8, "0")}`;

// The card Future AGI's own pages use (futureagi/agentcc/views/hosted_connect.py _STYLE): the
// same background, card, lavender brand, buttons, status marks (the error mark's "!" drawn heavier),
// identity row (the app and the vendor a line each on a narrow card), small Copy chip (with an
// invisible 44px-ish tap area) and trust line.
// Its monogram colour c1 is teal, which this app never shows: c1 is a violet here.
const STYLE = `:root{color-scheme:light dark;--bg:#f8f7fc;--card:#fff;--fg:#17151f;--muted:#5f5a75;--line:#e3dff2;--brand:#6a47f0;--on-brand:#fff}
@media (prefers-color-scheme:dark){:root{--bg:#0c0b12;--card:#15131f;--fg:#f3f1fb;--muted:#b3afc6;--line:#2a2640;--brand:#9a82ff;--on-brand:#100c24}}
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;align-content:center;gap:16px;padding:24px 16px;background:var(--bg);color:var(--fg);font:16px/1.5 -apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,'Helvetica Neue',Arial,sans-serif}
main{width:100%;max-width:440px;background:var(--card);border:1px solid var(--line);border-radius:12px;padding:28px 24px;overflow-wrap:break-word;word-break:normal}
h1{font-size:20px;line-height:1.3;margin:0 0 14px;text-wrap:pretty;font-weight:600}
p{margin:0 0 14px}.muted{color:var(--muted);font-size:14px}
main>:last-child,main>div>:last-child,.actions>:last-child{margin-bottom:0}
form{margin:18px 0 0}
button,.button{display:block;width:100%;padding:12px 16px;border:0;border-radius:8px;background:var(--brand);color:var(--on-brand);font:inherit;font-weight:600;text-align:center;text-decoration:none;cursor:pointer}
.actions{margin-top:18px}.actions>*+*{margin-top:10px}.actions form{margin:0}.actions+p{margin-top:14px}
.button.secondary,button.secondary{background:transparent;color:var(--fg);border:1px solid var(--line)}
a{color:var(--brand);text-underline-offset:2px}
button:focus-visible,.button:focus-visible,a:focus-visible{outline:3px solid var(--fg);outline-offset:2px}
.nobr{white-space:nowrap}
.ident{display:flex;align-items:center;gap:12px;margin:0 0 20px;padding:0 0 16px;border-bottom:1px solid var(--line)}
.marks{display:flex;align-items:center;gap:6px;flex:none}
.mono{width:32px;height:32px;border-radius:8px;flex:none;display:inline-flex;align-items:center;justify-content:center;color:#fff;font-size:13px;font-weight:600;letter-spacing:.02em}
.c0{background:#5b3fd6}.c1{background:#6d28d9}.c2{background:#a14a06}.c3{background:#be185d}.c4{background:#1d4ed8}.c5{background:#15803d}
.joint{display:inline-flex;width:16px;height:16px;color:var(--muted)}.joint svg{width:100%;height:100%}
.ident-name{margin:0;min-width:0;font-size:14px;font-weight:600}
@media (max-width:480px){.ident-name{display:flex;flex-direction:column}.ident-sep{display:none}.ident-app,.ident-vendor{display:block;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}}
.status{width:44px;height:44px;border-radius:50%;display:flex;align-items:center;justify-content:center;margin:0 0 14px;background:var(--tint);color:var(--tone)}
.status svg{width:24px;height:24px}
.status.error{--tint:#fde8e8;--tone:#912018}.status.error svg{stroke-width:3}.status.wait{--tint:#ece8fd;--tone:#5b3fd6}
.spinner{width:22px;height:22px;border-radius:50%;border:3px solid currentColor;border-right-color:transparent;animation:spin .9s linear infinite}
@keyframes spin{to{transform:rotate(1turn)}}
@media (prefers-reduced-motion:reduce){.spinner{animation:none}}
@media (prefers-color-scheme:dark){.status.error{--tint:#3a1717;--tone:#ffb4ab}.status.wait{--tint:#251f45;--tone:#b7a8ff}}
.ref code{font:600 13px/1.4 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:var(--fg);user-select:all;-webkit-user-select:all}
button.copy{display:inline-flex;align-items:center;justify-content:center;position:relative;width:auto;min-width:0;min-height:0;margin-left:4px;padding:3px 10px;border:1px solid var(--line);border-radius:6px;background:transparent;color:var(--fg);font-size:13px;line-height:1.2;vertical-align:middle}
button.copy::after{content:"";position:absolute;inset:-8px}
.trust{display:flex;flex-wrap:wrap;align-items:center;justify-content:center;gap:6px;font-size:13px;color:var(--muted)}
.trust a{color:inherit;text-underline-offset:2px}.trust svg{width:14px;height:14px}
[hidden]{display:none!important}`;

// Inline marks in Future AGI's 24x24 stroke style (hosted_connect._SVG).
const SVG =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" ' +
  'stroke-linejoin="round" aria-hidden="true" focusable="false">';
const JOINT = `<span class="joint">${SVG}<path d="M5 9h12l-3-3"/><path d="M19 15H7l3 3"/></svg></span>`;
// Who runs the sign-in pages the person just came from, with its policies (hosted_connect._TRUST).
const TRUST =
  `<footer class="trust">${SVG}<path d="M12 3l7 3v5c0 4.5-3 8.5-7 10-4-1.5-7-5.5-7-10V6z"/>` +
  '<path d="M9 12l2 2 4-4"/></svg><span>Secured by Future AGI</span><span aria-hidden="true">·</span>' +
  '<a href="https://futureagi.com/privacy" target="_blank" rel="noopener noreferrer">Privacy</a>' +
  '<span aria-hidden="true">·</span>' +
  '<a href="https://futureagi.com/terms" target="_blank" rel="noopener noreferrer">Terms</a></footer>';

// Monograms as Future AGI draws them (hosted_connect._colour, _monogram).
const MONO_COLOURS = 6;
const colourOf = (name: string) =>
  [...name].reduce((sum, c) => sum + (c.codePointAt(0) ?? 0), 0) % MONO_COLOURS;
const monogram = (name: string, colour: number) => {
  const [first = "", second = ""] = name.match(/\w+/g) ?? [];
  const letters = !first
    ? "?"
    : second && /\s/.test(name)
      ? first[0] + second[0]
      : first[0];
  return `<span class="mono c${colour}" aria-hidden="true">${escapeHtml(letters.toUpperCase())}</span>`;
};

/** The developer's app: a page at /return that reads `#link_id=..&connect_proof=..` from
 * the URL fragment, hands both to its own backend (POST /confirm, which calls the org API
 * with the org key for the user signed in to the app), and on success sends the browser on
 * to Future AGI's continue page. When the confirm fails the page says so on the same card as
 * Future AGI's pages (who is asking for which vendor, an error mark, the likely cause), offers
 * one way on, to start over in the app, shows a reference to quote, and links the app's own
 * support page (GET /support): POST /retry mints a new link for the same user
 * through the backend (POST /agentcc/connect-links/ with the org key) and sends the browser to
 * it. The signed-in app user is the `dev_user` cookie. */
export async function startDeveloperApp(
  org: { apiKey: string; secretKey: string; id: string },
  target: DeveloperAppTarget,
): Promise<DeveloperApp> {
  const dir = mkdtempSync(join(tmpdir(), "hc-dev-"));
  const key = join(dir, "key.pem");
  const cert = join(dir, "cert.pem");
  execFileSync(
    "openssl",
    [
      "req",
      "-x509",
      "-newkey",
      "rsa:2048",
      "-nodes",
      "-days",
      "1",
      "-keyout",
      key,
      "-out",
      cert,
      "-subj",
      "/CN=localhost",
      "-addext",
      "subjectAltName=DNS:localhost,IP:127.0.0.1",
    ],
    { stdio: "ignore" },
  );
  const api = await request.newContext({
    baseURL: E2E.apiUrl,
    extraHTTPHeaders: {
      "X-Api-Key": org.apiKey,
      "X-Secret-Key": org.secretKey,
    },
  });
  const confirms = new Map<string, { status: number }>();
  let tamper = false;
  let hold = false;
  let held: { linkId: string; user: string; proof?: string } | null = null;
  let origin = "";
  // Each word of the vendor's name stays whole (never "Sign-" on one line and "in" on the next).
  const vendorWords = target.vendor
    .split(" ")
    .map((w) => `<span class="nobr">${escapeHtml(w)}</span>`)
    .join(" ");
  // The identity row Future AGI's pages open with: the app's monogram, the joint, the vendor's,
  // then the app, a separator and the vendor (hosted_connect._ident).
  const appColour = colourOf(APP_NAME);
  let vendorColour = colourOf(target.vendor);
  if (vendorColour === appColour)
    vendorColour = (vendorColour + 1) % MONO_COLOURS;
  const ident =
    `<div class="ident"><span class="marks">${monogram(APP_NAME, appColour)}${JOINT}` +
    `${monogram(target.vendor, vendorColour)}</span><p class="ident-name"><span class="ident-app">${escapeHtml(APP_NAME)}</span>` +
    `<span class="ident-sep"> · </span><span class="ident-vendor">${vendorWords}</span></p></div>`;
  // The app's own row, on its pages that are not about a connection.
  const appRow =
    `<div class="ident"><span class="marks">${monogram(APP_NAME, appColour)}</span>` +
    `<p class="ident-name">${escapeHtml(APP_NAME)}</p></div>`;
  const page = (
    title: string,
    main: string,
    after = "",
  ) => `<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>${title}</title>
<meta name="color-scheme" content="light dark"><style>${STYLE}</style></head>
<body><main>${main}</main>${after}</body></html>`;
  const html = (res: ServerResponse, status: number, body: string) => {
    res.writeHead(status, {
      "Content-Type": "text/html; charset=utf-8",
      "Cache-Control": "no-store",
    });
    res.end(body);
  };
  const continueUrl = (linkId: string) =>
    `${E2E.apiUrl}/agentcc/hosted-connect/${org.id}/${linkId}/continue/`;
  // The backend's confirm: the org API, with the org key, for the user signed in to the app.
  const confirm = async (
    linkId: string,
    user: string,
    proof: string | undefined,
  ) => {
    const r = await api.post(
      `/agentcc/connect-links/${encodeURIComponent(linkId)}/confirm/`,
      { data: { external_user_id: user, connect_proof: proof } },
    );
    confirms.set(linkId, { status: r.status() });
    return r.status();
  };
  const server: Server = createServer(
    { key: readFileSync(key), cert: readFileSync(cert) },
    (req, res) => {
      const url = new URL(req.url ?? "/", "https://localhost");
      const user =
        /(?:^|; )dev_user=([^;]+)/.exec(req.headers.cookie ?? "")?.[1] ?? "";
      if (req.method === "GET" && url.pathname === "/return") {
        // The failed state is in the page from the start, hidden, so its words are the server's.
        html(
          res,
          200,
          page(
            APP_NAME,
            `${ident}<div id="working"><div class="status wait"><span class="spinner" aria-hidden="true"></span></div>
<h1>Finishing your connection</h1><p>${APP_NAME} is confirming your connection…</p></div>
<div id="failed" hidden><div class="status error"><svg role="img" aria-label="Error" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 7v6"/><path d="M12 17h.01"/></svg></div>
<h1>We could not connect your ${vendorWords} account</h1>
<p>We couldn't confirm this sign-in, so nothing was connected.</p>
<p class="muted">This can happen if the link was opened in a different browser. Select Start over in ${APP_NAME} to get a new link.</p>
<div class="actions"><form method="post" action="/retry"><button type="submit" class="primary">Start over in ${APP_NAME}</button></form></div>
<p class="muted ref">If you contact ${APP_NAME} for help, quote this reference ID: <code id="ref">HC-XXXXXXXX</code> <button type="button" class="copy" aria-label="Copy reference ID">Copy</button></p>
<p class="muted">Still stuck? <a href="/support">Contact ${APP_NAME} support</a></p></div>`,
            `${TRUST}<script>
const p = new URLSearchParams(location.hash.slice(1));
const body = { link_id: p.get('link_id'), connect_proof: p.get('connect_proof') };
history.replaceState(null, '', location.pathname);
fetch('/confirm', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
  .then(r => r.json().then(j => ({ ok: r.ok, j })))
  .then(({ ok, j }) => {
    if (ok) { location.assign(j.continue); return; }
    if (j.ref) document.getElementById('ref').textContent = j.ref;
    document.getElementById('working').remove();
    document.getElementById('failed').hidden = false;
  });
const copy = document.querySelector('button.copy');
copy.addEventListener('click', () => {
  if (!navigator.clipboard) return;
  navigator.clipboard.writeText(document.getElementById('ref').textContent).then(() => { copy.textContent = 'Copied'; }, () => {});
});
</script>`,
          ),
        );
        return;
      }
      if (req.method === "POST" && url.pathname === "/retry") {
        // A new link for the same signed-in user, from the app's backend with the org key.
        void (async () => {
          const r = user
            ? await api.post("/agentcc/connect-links/", {
                data: {
                  external_user_id: user,
                  server_id: target.serverId,
                  return_url: `${origin}/return`,
                },
              })
            : null;
          const minted =
            r?.status() === 201
              ? ((await r.json()) as { result: { url: string } }).result.url
              : "";
          if (minted) {
            res
              .writeHead(303, { Location: minted, "Cache-Control": "no-store" })
              .end();
            return;
          }
          html(
            res,
            502,
            page(
              APP_NAME,
              `${appRow}<h1>We could not start a new connection</h1><p class="muted">Try again in a moment.</p>`,
            ),
          );
        })().catch(() => {
          if (!res.headersSent) res.writeHead(502);
          res.end();
        });
        return;
      }
      if (req.method === "POST" && url.pathname === "/confirm") {
        let raw = "";
        req.on("data", (c) => {
          raw += c;
        });
        req.on(
          "end",
          () =>
            void (async () => {
              const body = JSON.parse(raw || "{}") as {
                link_id?: string;
                connect_proof?: string;
              };
              const linkId = body.link_id ?? "";
              if (hold) {
                // Held: the page goes on to Future AGI, which waits until release() confirms.
                hold = false;
                held = { linkId, user, proof: body.connect_proof };
                res.writeHead(200, { "Content-Type": "application/json" });
                res.end(JSON.stringify({ continue: continueUrl(linkId) }));
                return;
              }
              const proof = tamper
                ? `${body.connect_proof ?? ""}x`
                : body.connect_proof;
              tamper = false;
              const ok = (await confirm(linkId, user, proof)) === 200;
              res.writeHead(ok ? 200 : 404, {
                "Content-Type": "application/json",
              });
              res.end(
                JSON.stringify(
                  ok
                    ? { continue: continueUrl(linkId) }
                    : { ref: referenceOf(linkId) },
                ),
              );
            })().catch(() => {
              if (!res.headersSent) res.writeHead(502);
              res.end();
            }),
        );
        return;
      }
      if (req.method === "GET" && url.pathname === "/") {
        // Where a Return button without a success address leads (Future AGI's pages).
        html(
          res,
          200,
          page(
            APP_NAME,
            `<h1>${APP_NAME}</h1><p>You're back at ${APP_NAME}.</p>`,
          ),
        );
        return;
      }
      if (req.method === "GET" && url.pathname === "/support") {
        // Where the proof-failed page's "Contact support" leads: the app's own help page.
        html(
          res,
          200,
          page(
            APP_NAME,
            `${appRow}<h1>${APP_NAME} support</h1><p>Tell us what happened and we'll help you connect your account.</p>
<p class="muted">Write to the ${APP_NAME} support team from your account settings.</p>`,
          ),
        );
        return;
      }
      if (req.method === "GET" && url.pathname === "/done") {
        html(
          res,
          200,
          page(
            APP_NAME,
            `${appRow}<h1>Back at ${APP_NAME}</h1><p>Your account is connected.</p>`,
          ),
        );
        return;
      }
      res.writeHead(404).end();
    },
  );
  await new Promise<void>((resolve) => server.listen(0, "127.0.0.1", resolve));
  origin = `https://localhost:${(server.address() as AddressInfo).port}`;
  return {
    origin,
    confirms,
    tamperNextProof() {
      tamper = true;
    },
    holdNextConfirm() {
      hold = true;
    },
    async release() {
      if (!held) throw new Error("no confirm is held");
      const { linkId, user, proof } = held;
      held = null;
      return confirm(linkId, user, proof);
    },
    async close() {
      await new Promise<void>((resolve) => server.close(() => resolve()));
      await api.dispose();
      rmSync(dir, { recursive: true, force: true });
    },
  };
}

/** The key an app's backend gives the gateway for its end users: a gateway key with the
 * `end_users` permission. No product path mints one yet, so the test asks the gateway's
 * admin API for it the way the gateway's own tests grant it (metadata the control plane
 * alone sets). Returns the raw key; callers must keep it out of attachments. */
export async function mintEndUsersGatewayKey(
  orgId: string,
  userId: string,
  name: string,
): Promise<string> {
  const admin = await request.newContext({
    baseURL: E2E.gatewayUrl,
    extraHTTPHeaders: { Authorization: `Bearer ${GATEWAY_ADMIN_TOKEN}` },
  });
  try {
    const res = await admin.post("/-/keys", {
      data: {
        name,
        metadata: { org_id: orgId, user_id: userId, end_users: "true" },
      },
    });
    if (res.status() !== 201)
      throw new Error(`gateway key create answered ${res.status()}`);
    return ((await res.json()) as { key: string }).key;
  } finally {
    await admin.dispose();
  }
}

export interface McpAnswer {
  status: number;
  body: any;
}

/** One MCP call over Streamable HTTP at the gateway, as the app's backend makes it for an end user. */
export async function mcpCall(
  req: APIRequestContext,
  path: string,
  key: string,
  endUser: string | null,
  message: object,
  session?: string,
): Promise<McpAnswer & { session?: string }> {
  const res = await req.post(`${E2E.gatewayUrl}${path}`, {
    headers: {
      Authorization: `Bearer ${key}`,
      "Content-Type": "application/json",
      Accept: "application/json, text/event-stream",
      ...(endUser ? { "X-Agentcc-End-User": endUser } : {}),
      ...(session ? { "Mcp-Session-Id": session } : {}),
    },
    data: message,
    maxRedirects: 0,
  });
  const text = await res.text();
  const sse = (res.headers()["content-type"] ?? "").includes(
    "text/event-stream",
  );
  const payload = sse
    ? text
        .split("\n")
        .filter((l) => l.startsWith("data:"))
        .map((l) => l.slice(5).trim())
        .pop() ?? ""
    : text;
  let body: any = null;
  try {
    body = payload ? JSON.parse(payload) : null;
  } catch {
    body = { raw: payload.slice(0, 200) };
  }
  return {
    status: res.status(),
    body,
    session: res.headers()["mcp-session-id"],
  };
}

/** A new MCP session at `path` for `endUser` and one tools/call in it. */
export async function callTool(
  req: APIRequestContext,
  path: string,
  key: string,
  endUser: string | null,
  name: string,
  args: object,
): Promise<McpAnswer> {
  const init = await mcpCall(req, path, key, endUser, {
    jsonrpc: "2.0",
    id: 1,
    method: "initialize",
    params: {
      protocolVersion: "2025-06-18",
      capabilities: {},
      clientInfo: { name: "hosted-connect-walk", version: "1" },
    },
  });
  if (init.status !== 200) return init;
  await mcpCall(
    req,
    path,
    key,
    endUser,
    { jsonrpc: "2.0", method: "notifications/initialized" },
    init.session,
  );
  return mcpCall(
    req,
    path,
    key,
    endUser,
    {
      jsonrpc: "2.0",
      id: 2,
      method: "tools/call",
      params: { name, arguments: args },
    },
    init.session,
  );
}

export interface UpstreamCall {
  method: string;
  name: string;
  principal: string;
  credential: string;
  rejected: string;
}

/** The tool calls the mock upstream received (GET /__received): the OAuth subject the bearer
 * carried and the SHA-256 of the credential, never its value. */
export async function upstreamToolCalls(): Promise<UpstreamCall[]> {
  const mock = await request.newContext({ ignoreHTTPSErrors: true });
  try {
    const res = await mock.get(`https://${MOCK_IP}:8443/__received`, {
      headers: { Host: MOCK_HOST },
    });
    const rows = (
      (await res.json()) as { received: Array<Record<string, any>> }
    ).received;
    return rows
      .filter((r) => r.method === "tools/call")
      .map((r) => ({
        method: r.method,
        name: r.name ?? "",
        principal: r.principal ?? "",
        credential: r.auth?.sha256 ?? "",
        rejected: r.rejected ?? "",
      }));
  } finally {
    await mock.dispose();
  }
}

export { sha256 };
