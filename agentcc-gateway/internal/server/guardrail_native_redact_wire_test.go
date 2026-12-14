package server

import (
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/pii"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// Synthetic PII only. The upstream records the bytes it actually received.
const nativeRedactEmail = "alice@example.com"

type nativeRedactRoute struct {
	name, path, body string
	// rewrite: the gateway rewrites this route's request; otherwise it refuses.
	rewrite bool
	// upstream path the request reaches when it is forwarded.
	upstream string
}

// The prompt is substituted with %[1]q (a JSON string).
var nativeRedactRoutes = []nativeRedactRoute{
	{"responses", "/v1/responses", `{"model":"gpt-5.5","input":[{"role":"user","content":[{"type":"input_text","text":%[1]q}]}]}`, false, "/v1/responses"},
	{"responses stream", "/v1/responses", `{"model":"gpt-5.5","stream":true,"input":[{"role":"user","content":[{"type":"input_text","text":%[1]q}]}]}`, false, "/v1/responses"},
	{"responses string input", "/v1/responses", `{"model":"gpt-5.5","input":%[1]q}`, false, "/v1/responses"},
	{"messages native", "/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":16,"messages":[{"role":"user","content":%[1]q}]}`, false, "/v1/messages"},
	{"messages native stream", "/v1/messages", `{"model":"claude-sonnet-5-5","stream":true,"max_tokens":16,"messages":[{"role":"user","content":%[1]q}]}`, false, "/v1/messages"},
	{"genai native", "/v1beta/models/gemini-3.8-flash:generateContent", `{"contents":[{"role":"user","parts":[{"text":%[1]q}]}]}`, false, "/v1beta/models/gemini-3.8-flash:generateContent"},
	{"completions native", "/v1/completions", `{"model":"gpt-5.5","prompt":%[1]q,"max_tokens":8,"user":"synthetic-user"}`, true, "/v1/completions"},
	{"completions native array", "/v1/completions", `{"model":"gpt-5.5","prompt":["clean first",%[1]q],"max_tokens":8}`, true, "/v1/completions"},
	{"completions native suffix", "/v1/completions", `{"model":"gpt-5.5","prompt":"clean","suffix":%[1]q,"max_tokens":8}`, true, "/v1/completions"},
	{"embeddings", "/v1/embeddings", `{"model":"text-embedding-3-small","input":%[1]q,"encoding_format":"float"}`, true, "/v1/embeddings"},
	{"embeddings array", "/v1/embeddings", `{"model":"text-embedding-3-small","input":["clean",%[1]q]}`, true, "/v1/embeddings"},
	{"speech", "/v1/audio/speech", `{"model":"tts-1","input":%[1]q,"voice":"alloy"}`, true, "/v1/audio/speech"},
	{"speech stream", "/v1/audio/speech/stream", `{"model":"tts-1","input":%[1]q,"voice":"alloy"}`, true, "/v1/audio/speech"},
}

func nativeRedactServer(t *testing.T, org *tenant.GuardrailConfig, staticRemediation string) (*Server, *routeR2Wire, *runtimePolicyAudit) {
	t.Helper()
	wire := &routeR2Wire{}
	up := httptest.NewServer(wire)
	t.Cleanup(up.Close)
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Name: "selected", Key: "sk-agentcc-nr-a", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "org-nr"}},
		{Name: "other-key", Key: "sk-agentcc-nr-b", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "org-nr"}},
	}
	cfg.Providers["openai"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "synthetic", APIFormat: "openai", Models: []string{"gpt-5.5", "text-embedding-3-small", "tts-1"}}
	cfg.Providers["anthropic"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "synthetic", APIFormat: "anthropic", Models: []string{"claude-sonnet-5-5"}}
	cfg.Providers["gemini"] = config.ProviderConfig{BaseURL: up.URL, APIKey: "synthetic", APIFormat: "gemini", Models: []string{"gemini-3.8-flash"}}
	cfg.Guardrails = config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second}
	static := map[string]guardrails.Guardrail{}
	if staticRemediation != "" {
		static["nr-static-pii"] = pii.New(map[string]interface{}{"remediation": staticRemediation})
		cfg.Guardrails.Rules = []config.GuardrailRuleConfig{{Name: "nr-static-pii", Stage: "pre", Mode: "sync", Action: "log", Threshold: .8}}
	}
	store := tenant.NewStore()
	store.Set("org-nr", &tenant.OrgConfig{Guardrails: org})
	engine := guardrails.NewEngine(cfg.Guardrails, static)
	factory := func(name string, c map[string]interface{}) guardrails.Guardrail {
		if name == "pii-detection" {
			return pii.New(c)
		}
		return nil
	}
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	keys := auth.NewKeyStore(cfg.Auth)
	audit := &runtimePolicyAudit{finalized: make(chan struct{}, 1)}
	srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true), guardrails.NewPlugin(engine, static, factory, nil, store), audit), keys, engine, nil, nil, testModelDBPtr(), store, nil)
	srv.handlers.SetCaptureStreamContent(false)
	srv.ready.Store(true)
	return srv, wire, audit
}

func nativeRedactSend(srv *Server, path, body, key string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("anthropic-version", "2023-06-01")
	r.Header.Set("Authorization", "Bearer sk-agentcc-nr-"+key)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

// An Enforce redact or mask remediation (static rule, org rule or key policy)
// never lets the raw PII reach the upstream on a route that forwards a native
// body: the gateway rewrites the request it sends, or refuses it with
// input_guardrail_unsupported before any upstream call.
func TestNativeRouteRedactNeverForwardsRawPII(t *testing.T) {
	redact := func(remediation string) *tenant.GuardrailCheck {
		return &tenant.GuardrailCheck{Enabled: true, Action: "log", ConfidenceThreshold: .8, Config: map[string]interface{}{"remediation": remediation}}
	}
	for _, rt := range nativeRedactRoutes {
		for _, source := range []string{"org", "key", "static"} {
			for _, remediation := range []string{"redact", "mask"} {
				t.Run(rt.name+"/"+source+"/"+remediation, func(t *testing.T) {
					org := &tenant.GuardrailConfig{PipelineMode: "sequential", TimeoutMs: 1000}
					static := ""
					switch source {
					case "org":
						org.Checks = map[string]*tenant.GuardrailCheck{"pii-detection": redact(remediation)}
					case "key":
						org.KeyPolicies = []*tenant.KeyGuardrailPolicy{{ID: "nr-redact", Name: "Redact", Mode: "enforce", KeyIDs: []string{"cfg_1"}, Checks: map[string]*tenant.GuardrailCheck{"pii-detection": redact(remediation)}}}
					case "static":
						static = remediation
					}
					srv, wire, audit := nativeRedactServer(t, org, static)
					w := nativeRedactSend(srv, rt.path, fmt.Sprintf(rt.body, "contact "+nativeRedactEmail+" today"), "a")
					paths, bodies := wire.snapshot()
					t.Logf("status=%d upstream_calls=%d paths=%q", w.Code, len(bodies), paths)
					for _, b := range bodies {
						if strings.Contains(string(b), nativeRedactEmail) {
							t.Fatalf("upstream received the raw PII: %s", b)
						}
					}
					results, _ := audit.snapshot()
					outcomes := []string{}
					for _, r := range results {
						if strings.Contains(routeR2JSON(t, r), nativeRedactEmail) {
							t.Fatal("attribution leaked synthetic PII")
						}
						outcomes = append(outcomes, r.Outcome)
					}
					t.Logf("outcomes=%q", outcomes)
					if source != "static" {
						want := "blocked"
						if rt.rewrite {
							want = "redacted"
						}
						found := false
						for _, r := range results {
							if r.Name == "pii-detection" && r.Outcome == want {
								found = true
							}
						}
						if !found {
							t.Fatalf("missing pii-detection %s attribution: %q", want, outcomes)
						}
					}
					if rt.rewrite {
						if w.Code != http.StatusOK || len(bodies) != 1 || paths[0] != rt.upstream {
							t.Fatalf("status=%d calls=%d paths=%q; want one rewritten call to %s: %s", w.Code, len(bodies), paths, rt.upstream, w.Body.String())
						}
						marker := "[REDACTED:email]"
						if remediation == "mask" {
							marker = "***"
						}
						if !strings.Contains(string(bodies[0]), marker) {
							t.Fatalf("forwarded body lacks the remediation %q: %s", marker, bodies[0])
						}
						return
					}
					if w.Code != http.StatusForbidden || len(bodies) != 0 {
						t.Fatalf("status=%d calls=%d; want 403 and no upstream call: %s", w.Code, len(bodies), w.Body.String())
					}
					if !strings.Contains(w.Body.String(), "input_guardrail_unsupported") {
						t.Fatalf("refusal is not input_guardrail_unsupported: %s", w.Body.String())
					}
				})
			}
		}
	}
}

// Controls: without PII, with a Monitor policy, or for a key the policy does
// not select, the native body is forwarded byte for byte.
func TestNativeRouteRedactControlsForwardUnchanged(t *testing.T) {
	redact := &tenant.GuardrailCheck{Enabled: true, Action: "log", ConfidenceThreshold: .8, Config: map[string]interface{}{"remediation": "redact"}}
	for _, rt := range nativeRedactRoutes {
		for _, tc := range []struct {
			name, mode, key, prompt string
		}{
			{"clean", "enforce", "a", "contact the team today"},
			{"monitor", "monitor", "a", "contact " + nativeRedactEmail + " today"},
			{"unselected key", "enforce", "b", "contact " + nativeRedactEmail + " today"},
		} {
			t.Run(rt.name+"/"+tc.name, func(t *testing.T) {
				org := &tenant.GuardrailConfig{PipelineMode: "sequential", TimeoutMs: 1000, KeyPolicies: []*tenant.KeyGuardrailPolicy{{ID: "nr-redact", Name: "Redact", Mode: tc.mode, KeyIDs: []string{"cfg_1"}, Checks: map[string]*tenant.GuardrailCheck{"pii-detection": redact}}}}
				srv, wire, _ := nativeRedactServer(t, org, "")
				body := fmt.Sprintf(rt.body, tc.prompt)
				w := nativeRedactSend(srv, rt.path, body, tc.key)
				paths, bodies := wire.snapshot()
				if w.Code != http.StatusOK || len(bodies) != 1 || paths[0] != rt.upstream {
					t.Fatalf("status=%d calls=%d paths=%q: %s", w.Code, len(bodies), paths, w.Body.String())
				}
				if !strings.Contains(string(bodies[0]), tc.prompt) {
					t.Fatalf("forwarded body changed: %s", bodies[0])
				}
			})
		}
	}
}

// Remediations from different sources compose: an org rule that redacts
// emails and a key policy that redacts SSNs both reach the forwarded request.
func TestNativeRouteRedactComposesSources(t *testing.T) {
	const ssn = "078-05-1120"
	redact := func(entity string) map[string]*tenant.GuardrailCheck {
		return map[string]*tenant.GuardrailCheck{"pii-detection": {Enabled: true, Action: "log", ConfidenceThreshold: .8, Config: map[string]interface{}{"remediation": "redact", "entities": []interface{}{entity}}}}
	}
	for _, rt := range nativeRedactRoutes {
		if !rt.rewrite || strings.Contains(rt.name, "suffix") {
			continue
		}
		t.Run(rt.name, func(t *testing.T) {
			org := &tenant.GuardrailConfig{PipelineMode: "parallel", TimeoutMs: 1000,
				KeyPolicies: []*tenant.KeyGuardrailPolicy{{ID: "nr-ssn", Name: "SSN", Mode: "enforce", Priority: 2, KeyIDs: []string{"cfg_1"}, Checks: redact("ssn")}},
			}
			org.Checks = redact("email")
			srv, wire, _ := nativeRedactServer(t, org, "")
			w := nativeRedactSend(srv, rt.path, fmt.Sprintf(rt.body, "contact "+nativeRedactEmail+" ssn "+ssn), "a")
			_, bodies := wire.snapshot()
			if w.Code != http.StatusOK || len(bodies) != 1 {
				t.Fatalf("status=%d calls=%d: %s", w.Code, len(bodies), w.Body.String())
			}
			got := string(bodies[0])
			if strings.Contains(got, nativeRedactEmail) || strings.Contains(got, ssn) {
				t.Fatalf("upstream received raw PII: %s", got)
			}
			if !strings.Contains(got, "[REDACTED:email]") || !strings.Contains(got, "[REDACTED:ssn]") {
				t.Fatalf("forwarded body lacks one of the remediations: %s", got)
			}
		})
	}
}

// A key policy that redacts on a selected key while an org Block rule also
// matches still blocks: rewriting never bypasses a Block.
func TestNativeRouteRedactDoesNotBypassBlock(t *testing.T) {
	for _, rt := range nativeRedactRoutes {
		t.Run(rt.name, func(t *testing.T) {
			org := &tenant.GuardrailConfig{PipelineMode: "sequential", TimeoutMs: 1000,
				KeyPolicies: []*tenant.KeyGuardrailPolicy{
					{ID: "nr-redact", Name: "Redact", Mode: "enforce", Priority: 1, KeyIDs: []string{"cfg_1"}, Checks: map[string]*tenant.GuardrailCheck{"pii-detection": {Enabled: true, Action: "log", ConfidenceThreshold: .8, Config: map[string]interface{}{"remediation": "redact"}}}},
					{ID: "nr-block", Name: "Block", Mode: "enforce", Priority: 2, KeyIDs: []string{"cfg_1"}, Checks: map[string]*tenant.GuardrailCheck{"pii-detection": {Enabled: true, Action: "block", ConfidenceThreshold: .8}}},
				},
			}
			srv, wire, _ := nativeRedactServer(t, org, "")
			w := nativeRedactSend(srv, rt.path, fmt.Sprintf(rt.body, "contact "+nativeRedactEmail+" today"), "a")
			_, bodies := wire.snapshot()
			if w.Code != http.StatusForbidden || len(bodies) != 0 {
				t.Fatalf("status=%d calls=%d; want 403 and no upstream call: %s", w.Code, len(bodies), w.Body.String())
			}
		})
	}
}

var _ = models.InspectionInput
