package edge

import (
	"context"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

func testConfig() config.EdgeConfig {
	return config.EdgeConfig{
		Enabled: true,
		Regions: []config.EdgeRegionConfig{
			{Name: "us-east", Backend: "https://gateway-us-east.example.com", Weight: 50},
			{Name: "eu-west", Backend: "https://gateway-eu-west.example.com", Weight: 50},
		},
		Cache: config.EdgeCacheConfig{
			Enabled:    true,
			DefaultTTL: 300,
			MaxSize:    1048576,
		},
	}
}

func TestGenerateDisabled(t *testing.T) {
	cfg := config.EdgeConfig{Enabled: false}
	result := Generate(cfg)
	if !strings.Contains(result, "disabled") {
		t.Fatalf("expected disabled message, got: %s", result)
	}
}

func TestGenerateNoRegions(t *testing.T) {
	cfg := config.EdgeConfig{Enabled: true}
	result := Generate(cfg)
	if !strings.Contains(result, "no regions") {
		t.Fatalf("expected no regions message, got: %s", result)
	}
}

func TestGenerateContainsBackends(t *testing.T) {
	result := Generate(testConfig())
	if !strings.Contains(result, "https://gateway-us-east.example.com") {
		t.Fatal("expected us-east backend URL in output")
	}
	if !strings.Contains(result, "https://gateway-eu-west.example.com") {
		t.Fatal("expected eu-west backend URL in output")
	}
}

func TestGenerateContainsRegionNames(t *testing.T) {
	result := Generate(testConfig())
	if !strings.Contains(result, `"us-east"`) {
		t.Fatal("expected us-east region name in output")
	}
	if !strings.Contains(result, `"eu-west"`) {
		t.Fatal("expected eu-west region name in output")
	}
}

func TestGenerateContainsWeights(t *testing.T) {
	result := Generate(testConfig())
	if !strings.Contains(result, "weight: 50") {
		t.Fatal("expected weight: 50 in output")
	}
}

func TestGenerateContainsCacheConfig(t *testing.T) {
	result := Generate(testConfig())
	if !strings.Contains(result, "CACHE_ENABLED = true") {
		t.Fatal("expected CACHE_ENABLED = true")
	}
	if !strings.Contains(result, "CACHE_DEFAULT_TTL = 300") {
		t.Fatal("expected CACHE_DEFAULT_TTL = 300")
	}
	if !strings.Contains(result, "CACHE_MAX_SIZE = 1048576") {
		t.Fatal("expected CACHE_MAX_SIZE = 1048576")
	}
}

func TestGenerateContainsCacheLogic(t *testing.T) {
	result := Generate(testConfig())
	if !strings.Contains(result, "caches.default") {
		t.Fatal("expected Cache API usage in output")
	}
	if !strings.Contains(result, "x-agentcc-edge-cache") {
		t.Fatal("expected edge cache header")
	}
	if !strings.Contains(result, "x-agentcc-cache-ttl") {
		t.Fatal("expected cache TTL header check")
	}
}

func TestGenerateNoCacheWhenDisabled(t *testing.T) {
	cfg := testConfig()
	cfg.Cache.Enabled = false
	result := Generate(cfg)
	if !strings.Contains(result, "CACHE_ENABLED = false") {
		t.Fatal("expected CACHE_ENABLED = false")
	}
	// Should not have cache logic blocks.
	if strings.Contains(result, "caches.default") {
		t.Fatal("expected no cache logic when cache disabled")
	}
}

func TestGenerateContainsSelectBackend(t *testing.T) {
	result := Generate(testConfig())
	if !strings.Contains(result, "selectBackend") {
		t.Fatal("expected selectBackend function")
	}
	if !strings.Contains(result, "TOTAL_WEIGHT") {
		t.Fatal("expected TOTAL_WEIGHT constant")
	}
}

func TestGenerateContainsStreamDetection(t *testing.T) {
	result := Generate(testConfig())
	if !strings.Contains(result, "isStream") {
		t.Fatal("expected stream detection")
	}
	if !strings.Contains(result, "parsed.stream") {
		t.Fatal("expected stream field check")
	}
}

func TestGenerateContainsHeaderForwarding(t *testing.T) {
	result := Generate(testConfig())
	if !strings.Contains(result, "request.headers") {
		t.Fatal("expected header forwarding")
	}
	if !strings.Contains(result, "x-agentcc-edge-region") {
		t.Fatal("expected edge region header")
	}
}

func TestGenerateIsValidJS(t *testing.T) {
	result := Generate(testConfig())
	if !strings.Contains(result, "export default") {
		t.Fatal("expected ES module export")
	}
	if !strings.Contains(result, "async fetch") {
		t.Fatal("expected fetch handler")
	}
}

func TestGenerateSingleRegion(t *testing.T) {
	cfg := config.EdgeConfig{
		Enabled: true,
		Regions: []config.EdgeRegionConfig{
			{Name: "us-east", Backend: "https://api.example.com", Weight: 100},
		},
		Cache: config.EdgeCacheConfig{Enabled: false},
	}
	result := Generate(cfg)
	if !strings.Contains(result, "https://api.example.com") {
		t.Fatal("expected single backend URL")
	}
}

func TestGenerateAutoGenComment(t *testing.T) {
	result := Generate(testConfig())
	if !strings.Contains(result, "Auto-generated") {
		t.Fatal("expected auto-generated comment")
	}
	if !strings.Contains(result, "/-/admin/edge/config") {
		t.Fatal("expected admin endpoint reference")
	}
}

func TestGenerateCacheKeyIncludesCallerIdentityAndPath(t *testing.T) {
	result := Generate(testConfig())
	start := strings.Index(result, "async function buildCacheKey(")
	if start == -1 {
		t.Fatal("expected buildCacheKey function in generated script")
	}
	end := strings.Index(result[start:], "\n}\n")
	if end == -1 {
		t.Fatal("expected closing brace for buildCacheKey function")
	}
	fnBody := result[start : start+end]

	for _, want := range []string{
		"request.method",
		"url.pathname",
		"url.search",
		`"authorization"`,
		`"x-api-key"`,
		`"x-goog-api-key"`,
		`"x-agentcc-cache-namespace"`,
		`"x-agentcc-metadata"`,
		`"x-agentcc-provider-lock"`,
		`"x-guardrail-policy"`,
		`"x-agentcc-async"`,
		`"anthropic-version"`,
		`"x-agentcc-provider-key"`,
		"JSON.stringify(",
		"SHA-256",
	} {
		if !strings.Contains(fnBody, want) {
			t.Errorf("buildCacheKey missing %s:\n%s", want, fnBody)
		}
	}
	if strings.Contains(fnBody, "headers: request.headers") {
		t.Errorf("buildCacheKey should not copy raw request.headers onto synthetic cache key:\n%s", fnBody)
	}
}

func TestGenerateAuthenticatesBeforeServingCacheHit(t *testing.T) {
	result := Generate(testConfig())
	fetchIdx := strings.Index(result, "await fetch(targetURL")
	hitIdx := strings.Index(result, `"x-agentcc-edge-cache", "hit"`)
	if fetchIdx == -1 {
		t.Fatal("expected upstream fetch(targetURL, ...) call")
	}
	if hitIdx == -1 {
		t.Fatal("expected edge cache hit header assignment")
	}
	if hitIdx < fetchIdx {
		t.Fatal("generated worker must contact the gateway for authentication before serving any cache hit")
	}
	for _, want := range []string{
		"EDGE_WORKER_VERSION",
		`"x-agentcc-edge-worker-version"`,
		"hasCallerCredential",
		`"if-none-match"`,
		"proxyResponse.status === 304",
		"caches.default.delete(cacheKey)",
	} {
		if !strings.Contains(result, want) {
			t.Errorf("generated worker missing %s", want)
		}
	}
}

func TestGenerateHonoursGatewayCacheControlAndETag(t *testing.T) {
	result := Generate(testConfig())
	for _, want := range []string{
		"isResponseEdgeCacheable",
		"proxyResponse.status !== 200",
		`"etag"`,
		`"public" in cc`,
		`"no-store" in cc`,
		`"private" in cc`,
		`"no-cache" in cc`,
		`startsWith("skip")`,
		`varyValues.includes("*")`,
		`"public, max-age="`,
		`"Authorization"`,
		`"x-api-key"`,
		`"x-goog-api-key"`,
		"ensureRequiredVary",
		"isVolatileResponseHeader",
		`"x-agentcc-cache-force-refresh"`,
		"bodyBuffer.byteLength <= CACHE_MAX_SIZE",
	} {
		if !strings.Contains(result, want) {
			t.Errorf("generated worker missing %s", want)
		}
	}
}

func TestGeneratedWorkerBehavior(t *testing.T) {
	nodePath, err := exec.LookPath("node")
	if err != nil {
		if os.Getenv("CI") != "" {
			t.Fatalf("node binary is required in CI to run TestGeneratedWorkerBehavior: %v", err)
		}
		t.Skip("node binary not available in PATH")
	}

	cfg := testConfig()
	cfg.Cache.MaxSize = 128
	script := Generate(cfg)

	dir := t.TempDir()
	workerPath := filepath.Join(dir, "worker.mjs")
	if err := os.WriteFile(workerPath, []byte(script), 0o600); err != nil {
		t.Fatalf("write worker script: %v", err)
	}

	const runner = `
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { pathToFileURL } from "node:url";

if (!globalThis.crypto || !globalThis.crypto.subtle) {
  const cryptoMod = await import("node:crypto");
  globalThis.crypto = cryptoMod.webcrypto;
}

const cacheStore = new Map();
globalThis.caches = {
  default: {
    async match(keyReq) {
      const url = typeof keyReq === "string" ? keyReq : keyReq.url;
      const entry = cacheStore.get(url);
      if (!entry) return undefined;
      return new Response(entry.body.slice(0), {
        status: entry.status,
        headers: new Headers(entry.headers),
      });
    },
    async put(keyReq, resp) {
      const url = typeof keyReq === "string" ? keyReq : keyReq.url;
      const buf = new Uint8Array(await resp.arrayBuffer());
      cacheStore.set(url, {
        status: resp.status,
        headers: Array.from(resp.headers.entries()),
        body: buf,
      });
    },
    async delete(keyReq) {
      const url = typeof keyReq === "string" ? keyReq : keyReq.url;
      return cacheStore.delete(url);
    },
  },
};

const keys = new Map([
  ["sk-org-a", { org: "orgA" }],
  ["sk-org-a2", { org: "orgA" }],
  ["sk-org-b", { org: "orgB" }],
  ["sk-key-a", { org: "orgA" }],
  ["sk-key-a2", { org: "orgA" }],
  ["sk-key-b", { org: "orgB" }],
  ["sk-goog-a", { org: "orgA" }],
  ["sk-goog-a2", { org: "orgA" }],
]);
const revoked = new Set();
const orgCacheDisabled = new Set();
const keyPolicyKeys = new Set();
let backendCalls = 0;
let oversizedNext = false;
let bad304Mode = "";
let quotedPrivateNext = false;
let freshRateLimitOn304 = false;
let lastUpstreamHeaders = null;

function extractRawKey(headers) {
  const auth = headers.get("authorization") || "";
  if (auth.startsWith("Bearer ")) return auth.slice(7);
  return headers.get("x-api-key") || headers.get("x-goog-api-key") || "";
}

globalThis.fetch = async (url, init) => {
  backendCalls++;
  const parsed = new URL(url);
  const headers = new Headers(init.headers);
  lastUpstreamHeaders = headers;
  const rawKey = extractRawKey(headers);
  const info = keys.get(rawKey);
  if (!info || revoked.has(rawKey)) {
    return new Response(JSON.stringify({ error: "unauthorized" }), {
      status: 401,
      headers: { "Content-Type": "application/json" },
    });
  }

  if (headers.get("x-agentcc-async") === "true") {
    return new Response(JSON.stringify({ job_id: "async-1", status: "queued" }), {
      status: 202,
      headers: { "Content-Type": "application/json" },
    });
  }

  const body = init.body || "";
  if (parsed.pathname === "/v1/embeddings") {
    return new Response(JSON.stringify({ org: info.org, route: "embeddings" }), {
      status: 200,
      headers: { "Content-Type": "application/json" },
    });
  }

  if (keyPolicyKeys.has(rawKey)) {
    return new Response(JSON.stringify({ org: info.org, policy: true }), {
      status: 200,
      headers: {
        "Content-Type": "application/json",
        "Cache-Control": "no-store",
        "x-agentcc-cache": "skip_key_policy",
      },
    });
  }

  if (orgCacheDisabled.has(info.org)) {
    return new Response(JSON.stringify({ org: info.org, cacheDisabled: true }), {
      status: 200,
      headers: {
        "Content-Type": "application/json",
        "x-agentcc-cache": "skip_org_disabled",
      },
    });
  }

  const ns = headers.get("x-agentcc-cache-namespace") || "default";
  const etag = '"' + createHash("sha256").update("etag:" + info.org + "|" + ns + "|" + body).digest("hex").slice(0, 32) + '"';
  const forceRefresh = headers.get("x-agentcc-cache-force-refresh") === "true";
  const reqCC = (headers.get("cache-control") || "").toLowerCase();
  const ifNoneMatch = headers.get("if-none-match") || "";
  const workerVersion = headers.get("x-agentcc-edge-worker-version") || "";
  const varyHeader = "Authorization, x-api-key, x-goog-api-key";
  if (
    workerVersion === "2" &&
    !forceRefresh &&
    !reqCC.includes("no-cache") &&
    !reqCC.includes("no-store") &&
    ifNoneMatch === etag
  ) {
    if (bad304Mode === "empty-etag") {
      bad304Mode = "";
      return new Response(null, {
        status: 304,
        headers: {
          "Cache-Control": "public, max-age=300",
          "Vary": varyHeader,
          "x-agentcc-cache": "hit_conditional",
        },
      });
    }
    if (bad304Mode === "mismatched-etag") {
      bad304Mode = "";
      return new Response(null, {
        status: 304,
        headers: {
          "ETag": '"other-etag"',
          "Cache-Control": "public, max-age=300",
          "Vary": varyHeader,
          "x-agentcc-cache": "hit_conditional",
        },
      });
    }
    const headers304 = {
      "ETag": etag,
      "Cache-Control": "public, max-age=300",
      "Vary": varyHeader,
      "x-agentcc-cache": "hit_conditional",
    };
    if (freshRateLimitOn304) {
      freshRateLimitOn304 = false;
      headers304["x-ratelimit-limit-requests"] = "60";
      headers304["x-ratelimit-remaining-requests"] = "12";
      headers304["x-ratelimit-reset-requests"] = "7";
      headers304["x-agentcc-request-id"] = "req-fresh";
    }
    return new Response(null, {
      status: 304,
      headers: headers304,
    });
  }

  if (quotedPrivateNext) {
    quotedPrivateNext = false;
    return new Response(JSON.stringify({ org: info.org, quotedPrivate: true }), {
      status: 200,
      headers: {
        "Content-Type": "application/json",
        "ETag": etag,
        "Cache-Control": 'public, private="", max-age=300',
        "Vary": varyHeader,
        "x-agentcc-cache": "miss",
      },
    });
  }

  if (oversizedNext) {
    oversizedNext = false;
    return new Response(JSON.stringify({ org: info.org, payload: "x".repeat(256) }), {
      status: 200,
      headers: {
        "Content-Type": "application/json",
        "ETag": etag,
        "Cache-Control": "public, max-age=300",
        "Vary": varyHeader,
        "x-agentcc-cache": "miss",
      },
    });
  }

  return new Response(JSON.stringify({ org: info.org, ns: ns, call: backendCalls }), {
    status: 200,
    headers: {
      "Content-Type": "application/json",
      "ETag": etag,
      "Cache-Control": "public, max-age=300",
      "Vary": varyHeader,
      "x-agentcc-cache": "miss",
      "x-agentcc-cost": "0.004200",
      "x-agentcc-credits-used": "0.004200",
      "x-agentcc-credits-remaining": "9.995800",
      "x-agentcc-provider-latency-ms": "42",
      "x-ratelimit-limit-requests": "60",
      "x-ratelimit-remaining-requests": "59",
      "x-ratelimit-reset-requests": "60",
      "x-agentcc-request-id": "req-" + backendCalls,
    },
  });
};

const workerMod = await import(pathToFileURL(process.argv[2]).href);
const worker = workerMod.default;

async function invoke(path, reqHeaders, body) {
  const pending = [];
  const ctx = { waitUntil(p) { pending.push(p); } };
  const req = new Request("https://edge.example.com" + path, {
    method: "POST",
    headers: reqHeaders,
    body: body,
  });
  const resp = await worker.fetch(req, {}, ctx);
  await Promise.all(pending);
  return {
    status: resp.status,
    headers: resp.headers,
    text: await resp.text(),
  };
}

const chatBody = JSON.stringify({ model: "gpt-4o", messages: [{ role: "user", content: "private prompt" }] });

// 1. Org A prime (miss -> cached with ETag + public Cache-Control; miss keeps cost/rate-limit headers).
const r1 = await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-a" }, chatBody);
assert.equal(r1.status, 200);
assert.equal(r1.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(r1.headers.get("x-agentcc-cost"), "0.004200");
assert.equal(r1.headers.get("x-agentcc-provider-latency-ms"), "42");
assert.equal(r1.headers.get("x-ratelimit-remaining-requests"), "59");
assert.equal(lastUpstreamHeaders.get("x-agentcc-edge-worker-version"), "2");
assert.equal(JSON.parse(r1.text).org, "orgA");
assert.equal(cacheStore.size, 1);

// 2. Org A repeat -> gateway authenticates and returns 304 -> worker serves cached response
// with full Vary headers and without replaying stale cost or rate-limit headers.
const r2 = await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-a" }, chatBody);
assert.equal(r2.status, 200);
assert.equal(r2.headers.get("x-agentcc-edge-cache"), "hit");
assert.equal(r2.headers.get("x-agentcc-cache"), "hit_conditional");
assert.equal(r2.text, r1.text);
const r2Vary = (r2.headers.get("vary") || "").toLowerCase();
assert.ok(r2Vary.includes("authorization"));
assert.ok(r2Vary.includes("x-api-key"));
assert.ok(r2Vary.includes("x-goog-api-key"));
assert.equal(r2.headers.get("x-agentcc-cost"), null);
assert.equal(r2.headers.get("x-agentcc-credits-used"), null);
assert.equal(r2.headers.get("x-agentcc-credits-remaining"), null);
assert.equal(r2.headers.get("x-agentcc-provider-latency-ms"), null);
assert.equal(r2.headers.get("x-ratelimit-limit-requests"), null);
assert.equal(r2.headers.get("x-ratelimit-remaining-requests"), null);
assert.equal(r2.headers.get("x-ratelimit-reset-requests"), null);
assert.equal(r2.headers.get("x-agentcc-request-id"), null);

// 3. Unauthenticated caller with identical body must get 401, never Org A's cached completion.
const r3 = await invoke("/v1/chat/completions", {}, chatBody);
assert.equal(r3.status, 401);
assert.equal(r3.headers.get("x-agentcc-edge-cache"), "miss");
assert.ok(!r3.text.includes("orgA"));

// 4. Org B with identical body must miss and receive Org B's response.
const r4 = await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-b" }, chatBody);
assert.equal(r4.status, 200);
assert.equal(r4.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(JSON.parse(r4.text).org, "orgB");
assert.equal(cacheStore.size, 2);

// 5. Same Org A on a different POST path must not hit chat cache and must not cache unlabelled response.
const r5 = await invoke("/v1/embeddings", { "Authorization": "Bearer sk-org-a" }, chatBody);
assert.equal(r5.status, 200);
assert.equal(r5.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(JSON.parse(r5.text).route, "embeddings");
assert.equal(cacheStore.size, 2);

// 6. Same Org A with a different cache namespace must use a separate key.
const r6 = await invoke("/v1/chat/completions", {
  "Authorization": "Bearer sk-org-a",
  "x-agentcc-cache-namespace": "staging",
}, chatBody);
assert.equal(r6.status, 200);
assert.equal(r6.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(JSON.parse(r6.text).ns, "staging");
assert.equal(cacheStore.size, 3);

// 7. Revoking Org A's key must reject with 401 and evict its stale cached entry.
revoked.add("sk-org-a");
const r7 = await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-a" }, chatBody);
assert.equal(r7.status, 401);
assert.ok(!r7.text.includes("orgA"));
assert.equal(cacheStore.size, 2);
revoked.delete("sk-org-a");

// 8. Key-policy no-store response must not be cached and must evict any prior entry.
await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-a" }, chatBody);
assert.equal(cacheStore.size, 3);
keyPolicyKeys.add("sk-org-a");
const r8 = await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-a" }, chatBody);
assert.equal(r8.status, 200);
assert.equal(r8.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(JSON.parse(r8.text).policy, true);
assert.equal(r8.headers.get("cache-control"), "no-store");
assert.equal(cacheStore.size, 2);
keyPolicyKeys.delete("sk-org-a");

// 9. Org cache disabled response (no public Cache-Control) must not be cached.
orgCacheDisabled.add("orgA");
const r9 = await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-a" }, chatBody);
assert.equal(r9.status, 200);
assert.equal(r9.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(JSON.parse(r9.text).cacheDisabled, true);
assert.equal(cacheStore.size, 2);
orgCacheDisabled.delete("orgA");

// 10. Request Cache-Control: no-store must bypass cache lookup and storage.
const r10 = await invoke("/v1/chat/completions", {
  "Authorization": "Bearer sk-org-b",
  "Cache-Control": "no-store",
}, chatBody);
assert.equal(r10.status, 200);
assert.equal(r10.headers.get("x-agentcc-edge-cache"), "miss");
assert.notEqual(JSON.parse(r10.text).call, JSON.parse(r4.text).call);

// 11. Request force-refresh must bypass conditional hit and update the cached entry.
const r11 = await invoke("/v1/chat/completions", {
  "Authorization": "Bearer sk-org-b",
  "x-agentcc-cache-force-refresh": "true",
}, chatBody);
assert.equal(r11.status, 200);
assert.equal(r11.headers.get("x-agentcc-edge-cache"), "miss");
assert.notEqual(JSON.parse(r11.text).call, JSON.parse(r4.text).call);
const r11Hit = await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-b" }, chatBody);
assert.equal(r11Hit.status, 200);
assert.equal(r11Hit.headers.get("x-agentcc-edge-cache"), "hit");
assert.equal(r11Hit.text, r11.text);

// 12. Same-org keys using the same credential header style must stay isolated in the worker cache,
// proving key isolation comes from buildCacheKey (not only from the gateway's org-scoped ETag).
const sizeBeforeStep12 = cacheStore.size;
const r12a = await invoke("/v1/chat/completions", { "x-api-key": "sk-key-a" }, chatBody);
assert.equal(r12a.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(JSON.parse(r12a.text).org, "orgA");
assert.equal(cacheStore.size, sizeBeforeStep12 + 1);

const r12a2 = await invoke("/v1/chat/completions", { "x-api-key": "sk-key-a2" }, chatBody);
assert.equal(r12a2.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(lastUpstreamHeaders.get("if-none-match"), null);
assert.equal(JSON.parse(r12a2.text).org, "orgA");
assert.notEqual(JSON.parse(r12a2.text).call, JSON.parse(r12a.text).call);
assert.equal(cacheStore.size, sizeBeforeStep12 + 2);

const r12b = await invoke("/v1/chat/completions", { "x-api-key": "sk-key-b" }, chatBody);
assert.equal(r12b.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(lastUpstreamHeaders.get("if-none-match"), null);
assert.equal(JSON.parse(r12b.text).org, "orgB");
assert.equal(cacheStore.size, sizeBeforeStep12 + 3);

// Original sk-key-a entry must remain intact (not overwritten by sk-key-a2 or sk-key-b).
const r12aHit = await invoke("/v1/chat/completions", { "x-api-key": "sk-key-a" }, chatBody);
assert.equal(r12aHit.headers.get("x-agentcc-edge-cache"), "hit");
assert.equal(r12aHit.text, r12a.text);

// Same-org keys using Authorization: Bearer and x-goog-api-key must also have distinct worker keys.
const bearerScopeBody = JSON.stringify({ model: "gpt-4o", messages: [{ role: "user", content: "same-org-bearer" }] });
const r12Bearer1 = await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-a" }, bearerScopeBody);
const r12Bearer2 = await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-a2" }, bearerScopeBody);
assert.equal(r12Bearer1.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(r12Bearer2.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(lastUpstreamHeaders.get("if-none-match"), null);
assert.notEqual(JSON.parse(r12Bearer1.text).call, JSON.parse(r12Bearer2.text).call);

const googScopeBody = JSON.stringify({ model: "gpt-4o", messages: [{ role: "user", content: "same-org-goog" }] });
const r12Goog1 = await invoke("/v1beta/models/gpt-4o:generateContent", { "x-goog-api-key": "sk-goog-a" }, googScopeBody);
const r12Goog2 = await invoke("/v1beta/models/gpt-4o:generateContent", { "x-goog-api-key": "sk-goog-a2" }, googScopeBody);
assert.equal(r12Goog1.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(r12Goog2.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(lastUpstreamHeaders.get("if-none-match"), null);
assert.notEqual(JSON.parse(r12Goog1.text).call, JSON.parse(r12Goog2.text).call);

// 13. Oversized chunked response (no Content-Length) exceeding CACHE_MAX_SIZE must not be cached.
const sizeBefore = cacheStore.size;
oversizedNext = true;
const bigBody = JSON.stringify({ model: "gpt-4o", messages: [{ role: "user", content: "large" }] });
const r13 = await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-a" }, bigBody);
assert.equal(r13.status, 200);
assert.equal(cacheStore.size, sizeBefore);

// 14. Caller-supplied If-None-Match 304 passes through 304 and preserves the cached entry.
const orgBETag = r11Hit.headers.get("etag");
assert.ok(orgBETag);
const sizeBeforeCaller304 = cacheStore.size;
const r14 = await invoke("/v1/chat/completions", {
  "Authorization": "Bearer sk-org-b",
  "If-None-Match": orgBETag,
}, chatBody);
assert.equal(r14.status, 304);
assert.equal(r14.text, "");
assert.equal(cacheStore.size, sizeBeforeCaller304);
const r14Followup = await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-b" }, chatBody);
assert.equal(r14Followup.status, 200);
assert.equal(r14Followup.headers.get("x-agentcc-edge-cache"), "hit");
assert.equal(r14Followup.text, r11.text);

// 15. Gateway 304 with empty or mismatched ETag triggers eviction and fresh fetch, never serving stale cache.
bad304Mode = "empty-etag";
const r15Empty = await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-b" }, chatBody);
assert.equal(r15Empty.status, 200);
assert.equal(r15Empty.headers.get("x-agentcc-edge-cache"), "miss");
assert.notEqual(JSON.parse(r15Empty.text).call, JSON.parse(r11.text).call);
bad304Mode = "mismatched-etag";
const r15Mismatch = await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-b" }, chatBody);
assert.equal(r15Mismatch.status, 200);
assert.equal(r15Mismatch.headers.get("x-agentcc-edge-cache"), "miss");
assert.notEqual(JSON.parse(r15Mismatch.text).call, JSON.parse(r15Empty.text).call);

// 16. Quoted empty private directive (private="") must be treated as uncacheable.
const sizeBeforePrivate = cacheStore.size;
quotedPrivateNext = true;
const privBody = JSON.stringify({ model: "gpt-4o", messages: [{ role: "user", content: "private-quoted" }] });
const r16 = await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-a" }, privBody);
assert.equal(r16.status, 200);
assert.equal(cacheStore.size, sizeBeforePrivate);

// 17. Force-refresh followed by no-store response must evict the prior cached entry.
const sizeBeforeForceEvict = cacheStore.size;
keyPolicyKeys.add("sk-org-b");
const r17 = await invoke("/v1/chat/completions", {
  "Authorization": "Bearer sk-org-b",
  "x-agentcc-cache-force-refresh": "true",
}, chatBody);
assert.equal(r17.status, 200);
assert.equal(r17.headers.get("cache-control"), "no-store");
assert.equal(cacheStore.size, sizeBeforeForceEvict - 1);
keyPolicyKeys.delete("sk-org-b");

// 18. Distinct x-agentcc-metadata headers produce distinct cache keys.
const metaBody = JSON.stringify({ model: "gpt-4o", messages: [{ role: "user", content: "meta-scope" }] });
const r18a = await invoke("/v1/chat/completions", {
  "Authorization": "Bearer sk-org-a",
  "x-agentcc-metadata": '{"provider_lock":"openai"}',
}, metaBody);
const r18b = await invoke("/v1/chat/completions", {
  "Authorization": "Bearer sk-org-a",
  "x-agentcc-metadata": '{"provider_lock":"anthropic"}',
}, metaBody);
assert.equal(r18a.status, 200);
assert.equal(r18b.status, 200);
assert.equal(r18b.headers.get("x-agentcc-edge-cache"), "miss");
assert.notEqual(JSON.parse(r18a.text).call, JSON.parse(r18b.text).call);

// 19. Fresh rate-limit headers on gateway 304 replace miss values while omitting stale cost.
const rlBody = JSON.stringify({ model: "gpt-4o", messages: [{ role: "user", content: "fresh-rl" }] });
const r19Miss = await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-a" }, rlBody);
assert.equal(r19Miss.status, 200);
assert.equal(r19Miss.headers.get("x-agentcc-cost"), "0.004200");
assert.equal(r19Miss.headers.get("x-ratelimit-remaining-requests"), "59");
freshRateLimitOn304 = true;
const r19Hit = await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-a" }, rlBody);
assert.equal(r19Hit.status, 200);
assert.equal(r19Hit.headers.get("x-agentcc-edge-cache"), "hit");
assert.equal(r19Hit.headers.get("x-ratelimit-remaining-requests"), "12");
assert.equal(r19Hit.headers.get("x-ratelimit-reset-requests"), "7");
assert.equal(r19Hit.headers.get("x-agentcc-request-id"), "req-fresh");
assert.equal(r19Hit.headers.get("x-agentcc-cost"), null);
assert.equal(r19Hit.headers.get("x-agentcc-credits-used"), null);
assert.equal(r19Hit.headers.get("x-agentcc-credits-remaining"), null);

// 20. Async requests (x-agentcc-async: true) bypass edge cache revalidation and storage.
const sizeBeforeAsync = cacheStore.size;
const r20 = await invoke("/v1/chat/completions", {
  "Authorization": "Bearer sk-org-a",
  "x-agentcc-async": "true",
}, rlBody);
assert.equal(r20.status, 202);
assert.equal(r20.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(lastUpstreamHeaders.get("if-none-match"), null);
assert.equal(JSON.parse(r20.text).job_id, "async-1");
assert.equal(cacheStore.size, sizeBeforeAsync);
const r20SyncHit = await invoke("/v1/chat/completions", { "Authorization": "Bearer sk-org-a" }, rlBody);
assert.equal(r20SyncHit.status, 200);
assert.equal(r20SyncHit.headers.get("x-agentcc-edge-cache"), "hit");
assert.equal(r20SyncHit.text, r19Miss.text);

// 21. Distinct anthropic-version and x-agentcc-provider-key headers produce distinct cache keys.
const headerScopeBody = JSON.stringify({ model: "gpt-4o", messages: [{ role: "user", content: "header-scope" }] });
const sizeBeforeHeaderScope = cacheStore.size;
const r21a = await invoke("/v1/messages", {
  "Authorization": "Bearer sk-org-a",
  "anthropic-version": "2023-06-01",
}, headerScopeBody);
const r21b = await invoke("/v1/messages", {
  "Authorization": "Bearer sk-org-a",
  "anthropic-version": "2024-06-01",
}, headerScopeBody);
assert.equal(r21a.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(r21b.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(lastUpstreamHeaders.get("if-none-match"), null);
assert.equal(cacheStore.size, sizeBeforeHeaderScope + 2);

const r21c = await invoke("/v1/chat/completions", {
  "Authorization": "Bearer sk-org-a",
  "x-agentcc-provider-key": "byok-key-1",
}, headerScopeBody);
const r21d = await invoke("/v1/chat/completions", {
  "Authorization": "Bearer sk-org-a",
  "x-agentcc-provider-key": "byok-key-2",
}, headerScopeBody);
assert.equal(r21c.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(r21d.headers.get("x-agentcc-edge-cache"), "miss");
assert.equal(lastUpstreamHeaders.get("if-none-match"), null);
assert.equal(cacheStore.size, sizeBeforeHeaderScope + 4);

// 22. Worker overwrites caller-supplied x-agentcc-edge-worker-version with the current version marker.
await invoke("/v1/chat/completions", {
  "Authorization": "Bearer sk-org-a",
  "x-agentcc-edge-worker-version": "1",
}, rlBody);
assert.equal(lastUpstreamHeaders.get("x-agentcc-edge-worker-version"), "2");
`

	runnerPath := filepath.Join(dir, "runner.mjs")
	if err := os.WriteFile(runnerPath, []byte(runner), 0o600); err != nil {
		t.Fatalf("write runner script: %v", err)
	}

	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	out, err := exec.CommandContext(ctx, nodePath, runnerPath, workerPath).CombinedOutput()
	if err != nil {
		t.Fatalf("generated worker behavioral test failed: %v\n%s", err, string(out))
	}
}
