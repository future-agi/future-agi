package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/expression"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	cacheplugin "github.com/futureagi/agentcc-gateway/internal/plugins/cache"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// hookBeforeHandler runs fn once right after HTTP inspection preflight finishes
// (after preflight releases its RequestContext) and before the route handler runs.
func hookBeforeHandler(rt *Router, fn func(*http.Request)) {
	orig := rt.dispatch
	var once sync.Once
	rt.dispatch = func(w http.ResponseWriter, r *http.Request, registration RouteInspection, handler http.HandlerFunc) {
		orig(w, r, registration, func(hw http.ResponseWriter, hr *http.Request) {
			once.Do(func() { fn(hr) })
			handler(hw, hr)
		})
	}
}

func TestPreflightWithoutRequiredStageUsesHandlerRevisionHTTP(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run("stream="+routeR2JSON(t, stream), func(t *testing.T) {
			srv, wire, _ := routeR2Server(t, routeR2Options{org: routeR2Org()})
			defer srv.asyncWorker.Stop()
			plugin := srv.engine.Plugin("guardrails").(*guardrails.GuardrailPlugin)
			hookBeforeHandler(srv.router, func(r *http.Request) {
				state := models.InspectionFromContext(r.Context())
				if state == nil || state.GuardrailSnapshot() != nil {
					t.Error("preflight without requirements must leave the revision unpinned")
				}
				check := routeR2Policy("enforce", "block", "request-gate", map[string]interface{}{
					"expression": "request.user == 'review'",
				})
				srv.TenantStore.Set("org-r2", &tenant.OrgConfig{Guardrails: routeR2Org(check)})
				if err := plugin.ReloadOrg("org-r2"); err != nil {
					t.Error(err)
				}
			})
			body := `{"model":"gpt-5.5","user":"review","messages":[{"role":"user","content":"hello"}],"stream":` + routeR2JSON(t, stream) + `}`
			w := routeR2Send(srv, "/v1/chat/completions", body, "a")
			paths, _ := wire.snapshot()
			if w.Code != http.StatusForbidden || errorOf(t, w).Code != "content_blocked" || len(paths) != 0 {
				t.Fatalf("expected the handler revision before dispatch, got status=%d calls=%d", w.Code, len(paths))
			}
		})
	}
}

func TestPreflightReloadMoveSelectedInputToOrgScopeHTTP(t *testing.T) {
	for _, tc := range []struct {
		name        string
		prompt      string
		wantBlocked bool
	}{
		{name: "valid-response-judged-against-preflight-revision", prompt: "hello world", wantBlocked: false},
		{name: "real-refusal-still-refused", prompt: routeR2Prompt, wantBlocked: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			srv, wire, audit := routeR2Server(t, routeR2Options{
				org: routeR2Org(routeR2Policy("enforce", "block", "pii-detection", nil)),
			})
			defer srv.asyncWorker.Stop()
			grPlugin, ok := srv.engine.Plugin("guardrails").(*guardrails.GuardrailPlugin)
			if !ok {
				t.Fatal("missing guardrails plugin")
			}

			// Move pii-detection from selected-key scope to org scope between
			// HTTP preflight (which releases its RequestContext) and the handler.
			hookBeforeHandler(srv.router, func(*http.Request) {
				srv.TenantStore.Set("org-r2", &tenant.OrgConfig{
					Guardrails: &tenant.GuardrailConfig{
						PipelineMode: "sequential",
						TimeoutMs:    1000,
						Checks: map[string]*tenant.GuardrailCheck{
							"pii-detection": {
								Enabled:             true,
								Action:              "block",
								ConfidenceThreshold: 0.8,
								Config:              map[string]interface{}{},
							},
						},
					},
				})
				grPlugin.InvalidateDynamicCache("org-r2")
			})

			body := `{"model":"gpt-5.5","messages":[{"role":"user","content":` + routeR2JSON(t, tc.prompt) + `}]}`
			w := routeR2Send(srv, "/v1/chat/completions", body, "a")
			paths, _ := wire.snapshot()

			if tc.wantBlocked {
				if w.Code != http.StatusForbidden || errorOf(t, w).Code != "content_blocked" || len(paths) != 0 {
					t.Fatalf("violating request not refused: status=%d upstream=%d body=%s", w.Code, len(paths), w.Body.String())
				}
				results, _ := audit.snapshot()
				if len(results) != 1 || results[0].PolicyScope != "key" || results[0].PolicyID != "r2-block" {
					t.Fatalf("expected preflight key-policy attribution, got %+v", results)
				}
				return
			}

			if w.Code != http.StatusOK || len(paths) != 1 || !strings.Contains(w.Body.String(), "safe reply") {
				t.Fatalf("valid response refused after preflight-to-handler reload: status=%d upstream=%d body=%s", w.Code, len(paths), w.Body.String())
			}

			// A subsequent request uses the reloaded org-scope revision (blocking
			// key b, which was unselected before the reload).
			followBody := `{"model":"gpt-5.5","messages":[{"role":"user","content":` + routeR2JSON(t, routeR2Prompt) + `}]}`
			follow := routeR2Send(srv, "/v1/chat/completions", followBody, "b")
			paths, _ = wire.snapshot()
			if follow.Code != http.StatusForbidden || errorOf(t, follow).Code != "content_blocked" || len(paths) != 1 {
				t.Fatalf("subsequent request did not use reloaded org-scope revision: status=%d upstream=%d body=%s", follow.Code, len(paths), follow.Body.String())
			}
			results, _ := audit.snapshot()
			if len(results) != 1 || results[0].PolicyScope != "org" {
				t.Fatalf("expected org-scope attribution on subsequent request, got %+v", results)
			}
		})
	}
}

func TestPreflightReloadMoveSelectedOutputToOrgScopeHTTP(t *testing.T) {
	for _, tc := range []struct {
		name        string
		reply       string
		wantBlocked bool
	}{
		{name: "valid-output-allowed", reply: "safe reply", wantBlocked: false},
		{name: "violating-output-refused", reply: "runtime-sensitive", wantBlocked: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			up := &dialectUpstream{reply: tc.reply}
			upstream := httptest.NewServer(up)
			defer upstream.Close()

			cfg := &tenant.GuardrailConfig{
				KeyPolicies: []*tenant.KeyGuardrailPolicy{runtimePolicy("runtime-post", "enforce", "block", true, nil)},
			}
			srv, audit := runtimePolicyServer(t, upstream.URL, cfg, nil)
			defer srv.asyncWorker.Stop()
			grPlugin, ok := srv.engine.Plugin("guardrails").(*guardrails.GuardrailPlugin)
			if !ok {
				t.Fatal("missing guardrails plugin")
			}

			hookBeforeHandler(srv.router, func(*http.Request) {
				srv.TenantStore.Set("org-runtime", &tenant.OrgConfig{
					Guardrails: &tenant.GuardrailConfig{
						Checks: map[string]*tenant.GuardrailCheck{
							"runtime-post": {
								Enabled:             true,
								Action:              "block",
								ConfidenceThreshold: 0.5,
								Config:              map[string]interface{}{},
							},
						},
					},
				})
				grPlugin.InvalidateDynamicCache("org-runtime")
			})

			rt := guardedRoute{"chat", "/v1/chat/completions", `{"model":"gpt-5.5","stream":%v,"messages":[{"role":"user","content":%q}]}`}
			w := runtimePolicySend(srv, rt, false, "a")

			if tc.wantBlocked {
				if w.Code != http.StatusForbidden || errorOf(t, w).Code != "content_blocked" || strings.Contains(w.Body.String(), "runtime-sensitive") {
					t.Fatalf("violating output not refused: status=%d body=%s", w.Code, w.Body.String())
				}
				assertRuntimeAttribution(t, audit, "blocked", "enforce")
				return
			}

			if w.Code != http.StatusOK || up.served() != 1 || !strings.Contains(w.Body.String(), "safe reply") {
				t.Fatalf("valid output refused after preflight-to-handler reload: status=%d upstream=%d body=%s", w.Code, up.served(), w.Body.String())
			}
		})
	}
}

func TestPreflightReloadMoveSelectedInputToOrgScopeWithCacheHTTP(t *testing.T) {
	for _, tc := range []struct {
		name        string
		user        string
		wantBlocked bool
	}{
		{name: "valid-request-bypasses-cache-under-preflight-revision", user: "allowed", wantBlocked: false},
		{name: "violating-request-still-refused-with-warm-cache", user: "restricted", wantBlocked: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			up := &dialectUpstream{reply: "safe reply"}
			upstream := httptest.NewServer(up)
			defer upstream.Close()

			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{
				{Name: "selected", Key: "preflight-cache-selected", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "preflight-cache-org"}},
				{Name: "unselected", Key: "preflight-cache-unselected", Owner: "synthetic", KeyType: "internal", Metadata: map[string]string{"org_id": "preflight-cache-org"}},
			}
			cfg.Providers["openai"] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "synthetic", APIFormat: "openai", Models: []string{"gpt-5.5"}}
			cfg.Guardrails = config.GuardrailsConfig{Enabled: true, DefaultTimeout: time.Second}

			exprCfg := map[string]interface{}{"expression": "request.user == 'restricted'"}
			tenants := tenant.NewStore()
			tenants.Set("preflight-cache-org", &tenant.OrgConfig{
				Cache:      &tenant.CacheConfig{Enabled: true},
				Guardrails: cacheGateSettings(exprCfg),
			})
			grEngine := guardrails.NewEngine(cfg.Guardrails, map[string]guardrails.Guardrail{})
			factory := func(name string, c map[string]interface{}) guardrails.Guardrail {
				if expression.IsExpressionConfig(c) {
					return expression.New(name, c)
				}
				return nil
			}
			providersRegistry, err := providers.NewRegistry(cfg)
			if err != nil {
				t.Fatal(err)
			}
			keys := auth.NewKeyStore(cfg.Auth)
			backend := &cacheGateBackend{Backend: cache.NewMemoryBackend(cache.NewStore(100))}
			cached := cacheplugin.New(backend, time.Minute)
			cached.SetTenantStore(tenants)
			grPlugin := guardrails.NewPlugin(grEngine, map[string]guardrails.Guardrail{}, factory, nil, tenants)
			cached.SetKeyPolicySelection(grPlugin)
			plugins := pipeline.NewEngine(authplugin.New(keys, true), cached, grPlugin)
			srv := New(cfg, "", providersRegistry, plugins, keys, grEngine, nil, nil, testModelDBPtr(), tenants, nil)
			defer srv.asyncWorker.Stop()
			srv.ready.Store(true)

			send := func(key, user string) *httptest.ResponseRecorder {
				body, _ := json.Marshal(map[string]interface{}{
					"model":    "gpt-5.5",
					"messages": []map[string]string{{"role": "user", "content": "identical safe prompt"}},
					"user":     user,
				})
				req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(string(body)))
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("Authorization", "Bearer preflight-cache-"+key)
				w := httptest.NewRecorder()
				srv.httpServer.Handler.ServeHTTP(w, req)
				return w
			}

			// Warm the exact cache via the unselected key before attaching the reload hook.
			warm := send("unselected", tc.user)
			if warm.Code != http.StatusOK || up.served() != 1 || backend.sets.Load() != 1 {
				t.Fatalf("warm cache request failed: status=%d upstream=%d sets=%d body=%s", warm.Code, up.served(), backend.sets.Load(), warm.Body.String())
			}

			// Move the selected-key check to org scope between preflight and handler.
			hookBeforeHandler(srv.router, func(*http.Request) {
				tenants.Set("preflight-cache-org", &tenant.OrgConfig{
					Cache: &tenant.CacheConfig{Enabled: true},
					Guardrails: &tenant.GuardrailConfig{
						Checks: map[string]*tenant.GuardrailCheck{
							"request-gate": {
								Enabled: true,
								Action:  "block",
								Config:  exprCfg,
							},
						},
					},
				})
				grPlugin.InvalidateDynamicCache("preflight-cache-org")
			})

			w := send("selected", tc.user)
			if tc.wantBlocked {
				if w.Code != http.StatusForbidden || errorOf(t, w).Code != "content_blocked" || up.served() != 1 {
					t.Fatalf("violating cached request not refused: status=%d upstream=%d cache=%q body=%s", w.Code, up.served(), w.Header().Get("X-Agentcc-Cache"), w.Body.String())
				}
				return
			}
			if w.Code != http.StatusOK || w.Header().Get("X-Agentcc-Cache") != "skip_key_policy" || up.served() != 2 || !strings.Contains(w.Body.String(), "safe reply") {
				t.Fatalf("valid request did not stay on preflight revision with cache: status=%d cache=%q upstream=%d body=%s", w.Code, w.Header().Get("X-Agentcc-Cache"), up.served(), w.Body.String())
			}
		})
	}
}
