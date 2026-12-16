package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"mime/multipart"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/async"
	budgettracker "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	rbacplugin "github.com/futureagi/agentcc-gateway/internal/plugins/rbac"
	rbacpkg "github.com/futureagi/agentcc-gateway/internal/rbac"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

type targetAdmissionLogBuf struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *targetAdmissionLogBuf) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *targetAdmissionLogBuf) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

func captureTargetAdmissionWarnings(t *testing.T) *targetAdmissionLogBuf {
	t.Helper()
	buf := &targetAdmissionLogBuf{}
	prev := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(buf, &slog.HandlerOptions{Level: slog.LevelWarn})))
	t.Cleanup(func() { slog.SetDefault(prev) })
	return buf
}

type policyModelRecorder struct {
	record func(string)
}

func (p *policyModelRecorder) Name() string  { return "policy-model-recorder" }
func (p *policyModelRecorder) Priority() int { return 50 }
func (p *policyModelRecorder) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.record(rc.Model)
	return pipeline.ResultContinue()
}
func (p *policyModelRecorder) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

func withAuthEngine(srv *Server, extra ...pipeline.Plugin) {
	plugins := make([]pipeline.Plugin, 0, 1+len(extra))
	plugins = append(plugins, authplugin.New(srv.keyStore, true))
	plugins = append(plugins, extra...)
	srv.handlers.engine = pipeline.NewEngine(plugins...)
}

func assertDirectForbidden(t *testing.T, status int, body string) {
	t.Helper()
	if status != http.StatusForbidden {
		t.Fatalf("status=%d body=%s, want 403 permission_denied", status, body)
	}
	var parsed models.ErrorResponse
	if err := json.Unmarshal([]byte(body), &parsed); err != nil {
		t.Fatalf("unmarshal error body %q: %v", body, err)
	}
	if parsed.Error.Type != models.ErrTypePermission || (parsed.Error.Code != "permission_denied" && parsed.Error.Code != "model_not_permitted") {
		t.Fatalf("error=%+v, want type=%q code=%q or %q", parsed.Error, models.ErrTypePermission, "permission_denied", "model_not_permitted")
	}
}

func chatRequestWithHeaders(t *testing.T, gateway *httptest.Server, model, key string, stream bool, headers map[string]string) (int, string) {
	t.Helper()
	payload := fmt.Sprintf(`{"model":%q,"stream":%t,"messages":[{"role":"user","content":"probe"}]}`, model, stream)
	req, err := http.NewRequest(http.MethodPost, gateway.URL+"/v1/chat/completions", strings.NewReader(payload))
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", "application/json")
	if key != "" {
		req.Header.Set("Authorization", "Bearer "+key)
	}
	for k, v := range headers {
		req.Header.Set(k, v)
	}
	resp, err := (&http.Client{Timeout: 5 * time.Second}).Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatal(err)
	}
	return resp.StatusCode, string(raw)
}

func submitAsyncChat(t *testing.T, srv *Server, gateway *httptest.Server, model, key string, headers map[string]string) *async.Job {
	t.Helper()
	h := map[string]string{"X-Agentcc-Async": "true"}
	for k, v := range headers {
		h[k] = v
	}
	status, body := chatRequestWithHeaders(t, gateway, model, key, false, h)
	if status != http.StatusAccepted {
		t.Fatalf("async submit: status=%d body=%s, want 202", status, body)
	}
	var submitted struct {
		JobID string `json:"job_id"`
	}
	if err := json.Unmarshal([]byte(body), &submitted); err != nil || submitted.JobID == "" {
		t.Fatalf("async submit response: %s (%v)", body, err)
	}
	return waitAsyncJobSnapshot(t, srv, submitted.JobID)
}

func waitAsyncJobSnapshot(t *testing.T, srv *Server, id string) *async.Job {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		snap := srv.handlers.asyncStore.Get(id)
		if snap != nil && snap.Status != async.StatusQueued && snap.Status != async.StatusProcessing {
			return snap
		}
		if time.Now().After(deadline) {
			t.Fatalf("async job %s did not finish within 5s (snap=%v)", id, snap)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// Item 1a: Sync primary alias target (single routing target with ModelOverride)
// must satisfy both the key's model list and RBAC role model permissions,
// returning the direct 403 permission_denied error when not permitted.
func TestSyncPrimaryAliasChecksKeyAndRoleModelPermissions(t *testing.T) {
	const aliasModel = "alias/fast"
	const targetModel = "secret-target"

	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			build := func(keyModels []string) (*Server, *httptest.Server, *fallbackUpstream) {
				srv, gateway, up := newFallbackAdmissionServerWith(t, stream, false, nil, keyModels, func(cfg *config.Config) {
					cfg.Providers["shared"] = config.ProviderConfig{
						BaseURL:   cfg.Providers["shared"].BaseURL,
						APIFormat: "openai",
						Models:    []string{targetModel},
					}
					cfg.Routing.Failover.Enabled = false
					cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
						aliasModel: {{Provider: "shared", ModelOverride: targetModel}},
					}
				})
				t.Cleanup(srv.asyncWorker.Stop)
				return srv, gateway, up
			}

			t.Run("key model list denies alias target", func(t *testing.T) {
				srv, gateway, up := build([]string{aliasModel})
				withAuthEngine(srv)
				status, body := probeRequest(t, gateway, aliasModel, fallbackAdmissionKey, stream)
				assertDirectForbidden(t, status, body)
				if got := up.served(); len(got) != 0 {
					t.Fatalf("disallowed alias target reached upstream: %v", got)
				}
			})

			t.Run("role denies alias target", func(t *testing.T) {
				srv, gateway, up := build(nil)
				withRoleCheck(srv, "models:"+aliasModel)
				status, body := probeRequest(t, gateway, aliasModel, fallbackAdmissionKey, stream)
				assertDirectForbidden(t, status, body)
				if got := up.served(); len(got) != 0 {
					t.Fatalf("role-denied alias target reached upstream: %v", got)
				}
			})

			t.Run("permitted alias target succeeds", func(t *testing.T) {
				srv, gateway, up := build([]string{aliasModel, targetModel})
				withRoleCheck(srv, "models:"+aliasModel, "models:"+targetModel)
				status, body := probeRequest(t, gateway, aliasModel, fallbackAdmissionKey, stream)
				if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
					t.Fatalf("status=%d body=%s, want 200", status, body)
				}
				if got := up.served(); !slices.Equal(got, []string{targetModel}) {
					t.Fatalf("upstream served %v, want [%s]", got, targetModel)
				}
			})
		})
	}
}

// Item 1b: Sync conditional route target with ModelOverride must satisfy both
// the key's model list and RBAC role model permissions, returning the direct
// 403 permission_denied error when not permitted.
func TestSyncConditionalRouteChecksKeyAndRoleModelPermissions(t *testing.T) {
	const targetModel = "vip-secret"

	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			build := func(keyModels []string) (*Server, *httptest.Server, *fallbackUpstream) {
				srv, gateway, up := newFallbackAdmissionServerWith(t, stream, false, nil, keyModels, func(cfg *config.Config) {
					cfg.Providers["shared"] = config.ProviderConfig{
						BaseURL:   cfg.Providers["shared"].BaseURL,
						APIFormat: "openai",
						Models:    []string{targetModel},
					}
					cfg.Routing.Failover.Enabled = false
					cfg.Routing.ConditionalRoutes = []config.ConditionalRouteConfig{{
						Name:      "vip-route",
						Condition: config.ConditionConfig{Field: "metadata.tier", Op: "$eq", Value: "vip"},
						Action:    config.RouteActionConfig{Provider: "shared", ModelOverride: targetModel},
					}}
				})
				t.Cleanup(srv.asyncWorker.Stop)
				return srv, gateway, up
			}
			vipHeaders := map[string]string{"x-agentcc-metadata": `{"tier":"vip"}`}

			t.Run("key model list denies conditional target", func(t *testing.T) {
				srv, gateway, up := build([]string{"primary"})
				withAuthEngine(srv)
				status, body := chatRequestWithHeaders(t, gateway, "primary", fallbackAdmissionKey, stream, vipHeaders)
				assertDirectForbidden(t, status, body)
				if got := up.served(); len(got) != 0 {
					t.Fatalf("disallowed conditional target reached upstream: %v", got)
				}
			})

			t.Run("role denies conditional target", func(t *testing.T) {
				srv, gateway, up := build(nil)
				withRoleCheck(srv, "models:primary")
				status, body := chatRequestWithHeaders(t, gateway, "primary", fallbackAdmissionKey, stream, vipHeaders)
				assertDirectForbidden(t, status, body)
				if got := up.served(); len(got) != 0 {
					t.Fatalf("role-denied conditional target reached upstream: %v", got)
				}
			})

			t.Run("permitted conditional target succeeds", func(t *testing.T) {
				srv, gateway, up := build([]string{"primary", targetModel})
				withRoleCheck(srv, "models:primary", "models:"+targetModel)
				status, body := chatRequestWithHeaders(t, gateway, "primary", fallbackAdmissionKey, stream, vipHeaders)
				if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
					t.Fatalf("status=%d body=%s, want 200", status, body)
				}
				if got := up.served(); !slices.Equal(got, []string{targetModel}) {
					t.Fatalf("upstream served %v, want [%s]", got, targetModel)
				}
			})
		})
	}
}

// Item 1c: Sync provider failover to a target with ModelOverride must check
// both key and role model permissions, refusing an unpermitted override with
// the direct 403 permission_denied error and zero calls to that target.
func TestSyncFailoverModelOverrideChecksKeyAndRoleModelPermissions(t *testing.T) {
	const overrideModel = "failover-secret"

	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			build := func(keyModels []string) (*Server, *httptest.Server, *fallbackUpstream) {
				srv, gateway, up := newFallbackAdmissionServerWith(t, stream, false, nil, keyModels, func(cfg *config.Config) {
					cfg.Providers["shared"] = config.ProviderConfig{
						BaseURL:   cfg.Providers["shared"].BaseURL,
						APIFormat: "openai",
						Models:    []string{overrideModel},
					}
					cfg.Routing.DefaultStrategy = "least-latency"
					cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2}
					cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
						"primary": {
							{Provider: "probe"},
							{Provider: "shared", ModelOverride: overrideModel},
						},
					}
				})
				t.Cleanup(srv.asyncWorker.Stop)
				srv.handlers.registry.Router().RecordLatency("probe", time.Millisecond)
				srv.handlers.registry.Router().RecordLatency("shared", 2*time.Millisecond)
				return srv, gateway, up
			}

			t.Run("key model list denies failover override target", func(t *testing.T) {
				srv, gateway, up := build([]string{"primary"})
				withAuthEngine(srv)
				status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream)
				assertDirectForbidden(t, status, body)
				if got := up.served(); len(got) != 0 {
					t.Fatalf("disallowed failover override reached upstream: %v", got)
				}
			})

			t.Run("role denies failover override target", func(t *testing.T) {
				srv, gateway, up := build(nil)
				withRoleCheck(srv, "models:primary")
				status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream)
				assertDirectForbidden(t, status, body)
				if got := up.served(); len(got) != 0 {
					t.Fatalf("role-denied failover override reached upstream: %v", got)
				}
			})

			t.Run("permitted failover override target succeeds", func(t *testing.T) {
				srv, gateway, up := build([]string{"primary", overrideModel})
				withRoleCheck(srv, "models:primary", "models:"+overrideModel)
				status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream)
				if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
					t.Fatalf("status=%d body=%s, want 200", status, body)
				}
				if got := up.served(); !slices.Equal(got, []string{overrideModel}) {
					t.Fatalf("upstream served %v, want [%s]", got, overrideModel)
				}
			})
		})
	}
}

// Item 2: When every fallback candidate is denied (sync or async, by key or
// role, by model or provider), the caller receives the requested-model error
// without naming internal fallback models, providers or roles, while the
// warning log records the refusal details server-side.
func TestAllRefusedFallbackOmitsInternalDetailsAndLogsThem(t *testing.T) {
	const (
		requestedModel   = "missing-requested"
		internalFallback = "internal-fb-model"
		internalProvider = "internal-fb-provider"
		internalRole     = "internal-restricted-role"
	)

	roleWith := func(srv *Server, perms ...string) {
		store := rbacpkg.NewStore(config.RBACConfig{
			Enabled:     true,
			DefaultRole: internalRole,
			Roles: map[string]config.RBACRoleConfig{
				internalRole: {Permissions: perms},
			},
		})
		withAuthEngine(srv, rbacplugin.New(store, true))
	}

	assertCleanCallerError := func(t *testing.T, status int, text string) {
		t.Helper()
		if status != http.StatusNotFound || !strings.Contains(text, "model_not_found") {
			t.Fatalf("status=%d error=%s, want requested-model 404 model_not_found", status, text)
		}
		if !strings.Contains(text, requestedModel) {
			t.Errorf("caller error should name requested model %q: %s", requestedModel, text)
		}
		for _, secret := range []string{internalFallback, internalProvider, internalRole, "RBAC"} {
			if strings.Contains(text, secret) {
				t.Errorf("caller error leaked internal detail %q: %s", secret, text)
			}
		}
	}

	modes := []struct {
		name   string
		stream bool
		async  bool
	}{
		{"sync-non-stream", false, false},
		{"sync-stream", true, false},
		{"async", false, true},
	}

	cases := []struct {
		name          string
		keyModels     []string
		keyProviders  []string
		rolePerms     []string
		wantLogDetail string
	}{
		{
			name:          "role denies fallback model",
			rolePerms:     []string{"models:" + requestedModel, "providers:*"},
			wantLogDetail: internalFallback,
		},
		{
			name:          "role denies fallback provider",
			rolePerms:     []string{"models:" + requestedModel, "models:" + internalFallback, "providers:probe"},
			wantLogDetail: internalProvider,
		},
		{
			name:          "key denies fallback model",
			keyModels:     []string{requestedModel},
			wantLogDetail: internalFallback,
		},
		{
			name:          "key denies fallback provider",
			keyProviders:  []string{"probe"},
			wantLogDetail: internalProvider,
		},
	}

	for _, mode := range modes {
		for _, tc := range cases {
			t.Run(mode.name+"/"+tc.name, func(t *testing.T) {
				logs := captureTargetAdmissionWarnings(t)
				chains := map[string][]string{requestedModel: {internalFallback}}
				srv, gateway, up := newFallbackAdmissionServerWith(t, mode.stream, false, chains, tc.keyModels, func(cfg *config.Config) {
					sharedURL := cfg.Providers["shared"].BaseURL
					delete(cfg.Providers, "shared")
					cfg.Providers[internalProvider] = config.ProviderConfig{
						BaseURL:   sharedURL,
						APIFormat: "openai",
						Models:    []string{internalFallback},
					}
					cfg.Auth.Keys[0].Providers = tc.keyProviders
				})
				t.Cleanup(srv.asyncWorker.Stop)
				if len(tc.rolePerms) > 0 {
					roleWith(srv, tc.rolePerms...)
				} else {
					withAuthEngine(srv)
				}

				if mode.async {
					// When key limits reject all fallbacks at submission time,
					// the HTTP handler returns 404 directly; when RBAC rejects
					// at execution time, the async job fails with 404.
					status, body := chatRequestWithHeaders(t, gateway, requestedModel, fallbackAdmissionKey, false, map[string]string{
						"X-Agentcc-Async": "true",
					})
					if status == http.StatusAccepted {
						var submitted struct {
							JobID string `json:"job_id"`
						}
						if err := json.Unmarshal([]byte(body), &submitted); err != nil || submitted.JobID == "" {
							t.Fatalf("async submit body=%s err=%v", body, err)
						}
						job := waitAsyncJobSnapshot(t, srv, submitted.JobID)
						if job.Status != async.StatusFailed || job.Error == nil {
							t.Fatalf("job status=%q err=%+v, want failed with requested-model error", job.Status, job.Error)
						}
						errJSON, _ := json.Marshal(job.Error)
						assertCleanCallerError(t, job.Error.Status, string(errJSON))
					} else {
						assertCleanCallerError(t, status, body)
					}
				} else {
					status, body := probeRequest(t, gateway, requestedModel, fallbackAdmissionKey, mode.stream)
					assertCleanCallerError(t, status, body)
				}

				if got := up.served(); len(got) != 0 {
					t.Fatalf("denied fallback reached upstream: %v", got)
				}
				if !strings.Contains(logs.String(), tc.wantLogDetail) {
					t.Errorf("warning log missing internal detail %q: %s", tc.wantLogDetail, logs.String())
				}
			})
		}
	}
}

// Item 3: Sync and async policy plugins key on the same requested model name
// (not the rewritten wire model), while both paths still check rewritten
// alias targets and send the wire model upstream.
func TestAsyncAndSyncUseRequestedModelAsPolicyKey(t *testing.T) {
	t.Run("org prefix model keys RBAC and budget on requested model", func(t *testing.T) {
		const requested = "openai/gpt-wire"
		const wire = "gpt-wire"

		build := func(keyModels []string) (*Server, *httptest.Server, *fallbackUpstream) {
			upServer, up := fallbackRecordingUpstream(t, false)
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{
				Name:     "byok-user",
				Key:      fallbackAdmissionKey,
				KeyType:  "byok",
				Models:   keyModels,
				Metadata: map[string]string{"org_id": "policy-org"},
			}}
			cfg.Providers = map[string]config.ProviderConfig{
				"openai": {BaseURL: upServer.URL, APIFormat: "openai", APIKey: "operator-key"},
			}
			tenants := tenant.NewStore()
			tenants.Set("policy-org", &tenant.OrgConfig{
				Providers: map[string]*tenant.ProviderConfig{
					"openai": {Enabled: true, APIKey: "org-key", Models: []string{wire}},
				},
			})
			srv, gateway := newProbeServer(t, cfg, tenants)
			t.Cleanup(srv.asyncWorker.Stop)
			return srv, gateway, up
		}

		t.Run("policy plugin sees requested model on sync and org async is refused", func(t *testing.T) {
			srv, gateway, up := build([]string{requested})
			var mu sync.Mutex
			var seenModels []string
			observer := &policyModelRecorder{
				record: func(m string) {
					mu.Lock()
					seenModels = append(seenModels, m)
					mu.Unlock()
				},
			}
			store := rbacpkg.NewStore(config.RBACConfig{
				Enabled:     true,
				DefaultRole: "restricted",
				Roles: map[string]config.RBACRoleConfig{
					"restricted": {Permissions: []string{"providers:*", "models:" + requested}},
				},
			})
			withAuthEngine(srv, rbacplugin.New(store, true), observer)

			status, body := probeRequest(t, gateway, requested, fallbackAdmissionKey, false)
			if status != http.StatusOK || !strings.Contains(body, "served:"+wire) {
				t.Fatalf("sync status=%d body=%s, want 200 serving %q", status, body, wire)
			}

			// Org keys (byok/managed) cannot queue async jobs in this release
			// (400 deferred_run_unavailable after routing); internal-key async
			// parity is covered in the routing-alias subtest below.
			asyncStatus, asyncBody := chatRequestWithHeaders(t, gateway, requested, fallbackAdmissionKey, false, map[string]string{"X-Agentcc-Async": "true"})
			if asyncStatus != http.StatusBadRequest || !strings.Contains(asyncBody, "deferred_run_unavailable") {
				t.Fatalf("org key async submit: status=%d body=%s, want 400 deferred_run_unavailable", asyncStatus, asyncBody)
			}
			if got := up.served(); !slices.Equal(got, []string{wire}) {
				t.Fatalf("upstream served %v, want [%s]", got, wire)
			}
			mu.Lock()
			gotSeen := slices.Clone(seenModels)
			mu.Unlock()
			if !slices.Equal(gotSeen, []string{requested}) {
				t.Fatalf("policy plugins saw models %v, want requested model %q", gotSeen, requested)
			}
		})
	})

	t.Run("routing alias keys policy on requested model and checks wire target on sync and async", func(t *testing.T) {
		const alias = "alias/fast"
		const wireTarget = "wire-target"

		build := func() (*Server, *httptest.Server, *fallbackUpstream) {
			srv, gateway, up := newFallbackAdmissionServerWith(t, false, false, nil, nil, func(cfg *config.Config) {
				cfg.Providers["shared"] = config.ProviderConfig{
					BaseURL:   cfg.Providers["shared"].BaseURL,
					APIFormat: "openai",
					Models:    []string{wireTarget},
				}
				cfg.Routing.Failover.Enabled = false
				cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{
					alias: {{Provider: "shared", ModelOverride: wireTarget}},
				}
			})
			t.Cleanup(srv.asyncWorker.Stop)
			return srv, gateway, up
		}

		t.Run("per-model budget on requested alias blocks both sync and async", func(t *testing.T) {
			srv, gateway, up := build()
			tracker := budgettracker.NewTracker(config.BudgetsConfig{
				Enabled:       true,
				DefaultPeriod: "monthly",
				Org:           &config.BudgetLevelConfig{Limit: 1000, PerModel: map[string]float64{alias: 1}},
			})
			tracker.RecordSpend("", "", "", budgettracker.CanonicalModel(alias), nil, 5)
			withBudgetCheck(srv, tracker, budgetplugin.NewPricingLookup(nil))

			status, body := probeRequest(t, gateway, alias, fallbackAdmissionKey, false)
			if status != http.StatusTooManyRequests {
				t.Fatalf("sync status=%d body=%s, want 429 budget exceeded", status, body)
			}

			job := submitAsyncChat(t, srv, gateway, alias, fallbackAdmissionKey, nil)
			if job.Status != async.StatusFailed || job.Error == nil || job.Error.Status != http.StatusTooManyRequests {
				t.Fatalf("async status=%q err=%+v, want 429 budget exceeded", job.Status, job.Error)
			}
			if got := up.served(); len(got) != 0 {
				t.Fatalf("over-budget requests reached upstream: %v", got)
			}
		})

		for _, tc := range []struct {
			name    string
			perms   []string
			allowed bool
		}{
			{"only wire target granted denies requested model", []string{"models:" + wireTarget}, false},
			{"only requested alias granted denies wire target", []string{"models:" + alias}, false},
			{"both requested alias and wire target granted succeeds", []string{"models:" + alias, "models:" + wireTarget}, true},
		} {
			t.Run(tc.name, func(t *testing.T) {
				srv, gateway, up := build()
				withRoleCheck(srv, tc.perms...)

				syncStatus, syncBody := probeRequest(t, gateway, alias, fallbackAdmissionKey, false)
				job := submitAsyncChat(t, srv, gateway, alias, fallbackAdmissionKey, nil)

				if !tc.allowed {
					assertDirectForbidden(t, syncStatus, syncBody)
					if job.Status != async.StatusFailed || job.Error == nil || job.Error.Status != http.StatusForbidden || job.Error.Code != "permission_denied" {
						t.Fatalf("async status=%q err=%+v, want 403 permission_denied", job.Status, job.Error)
					}
					if got := up.served(); len(got) != 0 {
						t.Fatalf("denied alias reached upstream: %v", got)
					}
					return
				}

				if syncStatus != http.StatusOK || !strings.Contains(syncBody, "fallback-served") {
					t.Fatalf("sync status=%d body=%s, want 200", syncStatus, syncBody)
				}
				if job.Status != async.StatusCompleted || job.Response == nil {
					t.Fatalf("async status=%q err=%+v, want completed", job.Status, job.Error)
				}
				if got := up.served(); !slices.Equal(got, []string{wireTarget, wireTarget}) {
					t.Fatalf("upstream served %v, want [%s %s]", got, wireTarget, wireTarget)
				}
			})
		}
	})
}

func audioFallbackUpstream(t *testing.T) (*httptest.Server, *fallbackUpstream) {
	t.Helper()
	up := &fallbackUpstream{}
	s := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			w.WriteHeader(http.StatusMethodNotAllowed)
			return
		}
		if r.URL.Path != "/v1/audio/transcriptions" && r.URL.Path != "/v1/audio/translations" {
			http.NotFound(w, r)
			return
		}
		_ = r.ParseMultipartForm(1 << 20)
		model := r.FormValue("model")
		up.mu.Lock()
		up.models = append(up.models, model)
		up.mu.Unlock()
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusOK)
		fmt.Fprintf(w, `{"text":"served:%s"}`, model)
	}))
	t.Cleanup(s.Close)
	return s, up
}

func postAudioMultipart(t *testing.T, gateway *httptest.Server, path, model, key string) (int, string) {
	t.Helper()
	var buf bytes.Buffer
	mw := multipart.NewWriter(&buf)
	fw, err := mw.CreateFormFile("file", "clip.wav")
	if err != nil {
		t.Fatal(err)
	}
	if _, err := fw.Write([]byte("synthetic-audio-bytes")); err != nil {
		t.Fatal(err)
	}
	if err := mw.WriteField("model", model); err != nil {
		t.Fatal(err)
	}
	if err := mw.Close(); err != nil {
		t.Fatal(err)
	}
	req, err := http.NewRequest(http.MethodPost, gateway.URL+path, &buf)
	if err != nil {
		t.Fatal(err)
	}
	req.Header.Set("Content-Type", mw.FormDataContentType())
	if key != "" {
		req.Header.Set("Authorization", "Bearer "+key)
	}
	resp, err := (&http.Client{Timeout: 5 * time.Second}).Do(req)
	if err != nil {
		t.Fatal(err)
	}
	defer resp.Body.Close()
	raw, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatal(err)
	}
	return resp.StatusCode, string(raw)
}

func newAudioFallbackServer(t *testing.T, orgChains bool, chains map[string][]string, keyModels, keyProviders []string) (*Server, *httptest.Server, *fallbackUpstream, *fallbackUpstream) {
	t.Helper()
	firstSrv, firstUp := audioFallbackUpstream(t)
	secondSrv, secondUp := audioFallbackUpstream(t)
	probeSrv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(http.StatusServiceUnavailable)
	}))
	t.Cleanup(probeSrv.Close)

	cfg := probeConfig(probeSrv.URL)
	cfg.Providers["audio-first"] = config.ProviderConfig{BaseURL: firstSrv.URL, APIFormat: "openai", Models: []string{"fallback"}}
	cfg.Providers["audio-second"] = config.ProviderConfig{BaseURL: secondSrv.URL, APIFormat: "openai", Models: []string{"allowed-fallback"}}
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{{
		Name:      "audio-synthetic",
		Key:       fallbackAdmissionKey,
		KeyType:   "internal",
		Models:    keyModels,
		Providers: keyProviders,
		Metadata:  map[string]string{"org_id": "audio-org"},
	}}
	orgCfg := &tenant.OrgConfig{}
	if orgChains {
		orgCfg.Routing = &tenant.RoutingConfig{ModelFallbacks: chains}
	} else {
		cfg.Routing.ModelFallbacks = chains
	}
	tenants := tenant.NewStore()
	tenants.Set("audio-org", orgCfg)
	srv, gateway := newProbeServer(t, cfg, tenants)
	t.Cleanup(srv.asyncWorker.Stop)
	return srv, gateway, firstUp, secondUp
}

// Item 4: Fallback-permission tests for /v1/audio/transcriptions and
// /v1/audio/translations across global and org fallback chains.
func TestAudioTranscriptionAndTranslationFallbackPermissions(t *testing.T) {
	routes := []struct {
		name string
		path string
	}{
		{"transcriptions", "/v1/audio/transcriptions"},
		{"translations", "/v1/audio/translations"},
	}

	for _, route := range routes {
		for _, orgChains := range []bool{false, true} {
			prefix := fmt.Sprintf("%s/org_chains=%t", route.name, orgChains)

			t.Run(prefix+"/key model list skips disallowed fallback", func(t *testing.T) {
				chains := map[string][]string{"missing": {"fallback", "allowed-fallback"}}
				srv, gateway, firstUp, secondUp := newAudioFallbackServer(t, orgChains, chains, []string{"missing", "allowed-fallback"}, nil)
				withAuthEngine(srv)

				status, body := postAudioMultipart(t, gateway, route.path, "missing", fallbackAdmissionKey)
				if status != http.StatusOK || !strings.Contains(body, "served:allowed-fallback") {
					t.Fatalf("status=%d body=%s, want 200 from allowed-fallback", status, body)
				}
				if got := firstUp.served(); len(got) != 0 {
					t.Fatalf("disallowed fallback reached audio-first: %v", got)
				}
				if got := secondUp.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
					t.Fatalf("audio-second served %v, want [allowed-fallback]", got)
				}
			})

			t.Run(prefix+"/key model list denies all fallbacks", func(t *testing.T) {
				logs := captureTargetAdmissionWarnings(t)
				chains := map[string][]string{"missing": {"fallback"}}
				srv, gateway, firstUp, secondUp := newAudioFallbackServer(t, orgChains, chains, []string{"missing"}, nil)
				withAuthEngine(srv)

				status, body := postAudioMultipart(t, gateway, route.path, "missing", fallbackAdmissionKey)
				if status != http.StatusNotFound || !strings.Contains(body, "model_not_found") {
					t.Fatalf("status=%d body=%s, want requested-model 404", status, body)
				}
				assertNoFallbackDetail(t, body)
				if strings.Contains(body, "audio-first") || strings.Contains(body, "audio-second") {
					t.Errorf("error body leaked internal provider name: %s", body)
				}
				if got := append(firstUp.served(), secondUp.served()...); len(got) != 0 {
					t.Fatalf("denied fallback reached upstream: %v", got)
				}
				if !strings.Contains(logs.String(), "fallback") {
					t.Errorf("warning log did not record refused fallback details: %s", logs.String())
				}
			})

			t.Run(prefix+"/key provider list skips disallowed provider", func(t *testing.T) {
				chains := map[string][]string{"missing": {"fallback", "allowed-fallback"}}
				srv, gateway, firstUp, secondUp := newAudioFallbackServer(t, orgChains, chains, nil, []string{"probe", "audio-second"})
				withAuthEngine(srv)

				status, body := postAudioMultipart(t, gateway, route.path, "missing", fallbackAdmissionKey)
				if status != http.StatusOK || !strings.Contains(body, "served:allowed-fallback") {
					t.Fatalf("status=%d body=%s, want 200 from audio-second", status, body)
				}
				if got := firstUp.served(); len(got) != 0 {
					t.Fatalf("disallowed provider audio-first served %v", got)
				}
				if got := secondUp.served(); !slices.Equal(got, []string{"allowed-fallback"}) {
					t.Fatalf("audio-second served %v, want [allowed-fallback]", got)
				}
			})

			t.Run(prefix+"/key provider list denies all fallback providers", func(t *testing.T) {
				chains := map[string][]string{"missing": {"fallback"}}
				srv, gateway, firstUp, secondUp := newAudioFallbackServer(t, orgChains, chains, nil, []string{"probe"})
				withAuthEngine(srv)

				status, body := postAudioMultipart(t, gateway, route.path, "missing", fallbackAdmissionKey)
				if status != http.StatusNotFound || !strings.Contains(body, "model_not_found") {
					t.Fatalf("status=%d body=%s, want requested-model 404", status, body)
				}
				assertNoFallbackDetail(t, body)
				if strings.Contains(body, "audio-first") {
					t.Errorf("error body leaked provider name: %s", body)
				}
				if got := append(firstUp.served(), secondUp.served()...); len(got) != 0 {
					t.Fatalf("denied provider reached upstream: %v", got)
				}
			})

			t.Run(prefix+"/role denies fallback model", func(t *testing.T) {
				logs := captureTargetAdmissionWarnings(t)
				chains := map[string][]string{"missing": {"fallback"}}
				srv, gateway, firstUp, _ := newAudioFallbackServer(t, orgChains, chains, nil, nil)
				withRoleCheck(srv, "models:missing")

				status, body := postAudioMultipart(t, gateway, route.path, "missing", fallbackAdmissionKey)
				if status != http.StatusNotFound || !strings.Contains(body, "model_not_found") {
					t.Fatalf("status=%d body=%s, want requested-model 404", status, body)
				}
				assertNoFallbackDetail(t, body)
				if strings.Contains(body, "audio-first") {
					t.Errorf("error body leaked provider name: %s", body)
				}
				if got := firstUp.served(); len(got) != 0 {
					t.Fatalf("role-denied fallback reached upstream: %v", got)
				}
				if !strings.Contains(logs.String(), "fallback") {
					t.Errorf("warning log missing fallback denial detail: %s", logs.String())
				}
			})

			t.Run(prefix+"/role denies fallback provider", func(t *testing.T) {
				logs := captureTargetAdmissionWarnings(t)
				chains := map[string][]string{"missing": {"fallback"}}
				srv, gateway, firstUp, _ := newAudioFallbackServer(t, orgChains, chains, nil, nil)
				withRolePermissions(srv, "models:missing", "models:fallback", "providers:probe")

				status, body := postAudioMultipart(t, gateway, route.path, "missing", fallbackAdmissionKey)
				if status != http.StatusNotFound || !strings.Contains(body, "model_not_found") {
					t.Fatalf("status=%d body=%s, want requested-model 404", status, body)
				}
				assertNoFallbackDetail(t, body)
				if strings.Contains(body, "audio-first") {
					t.Errorf("error body leaked provider name: %s", body)
				}
				if got := firstUp.served(); len(got) != 0 {
					t.Fatalf("role-denied provider reached upstream: %v", got)
				}
				if !strings.Contains(logs.String(), "audio-first") {
					t.Errorf("warning log missing provider denial detail: %s", logs.String())
				}
			})

			t.Run(prefix+"/budget denies over-limit fallback model", func(t *testing.T) {
				chains := map[string][]string{"missing": {"fallback"}}
				srv, gateway, firstUp, _ := newAudioFallbackServer(t, orgChains, chains, nil, nil)
				tracker := budgettracker.NewTracker(config.BudgetsConfig{
					Enabled:       true,
					DefaultPeriod: "monthly",
					Org:           &config.BudgetLevelConfig{Limit: 1000, PerModel: map[string]float64{"fallback": 1}},
				})
				tracker.RecordSpend("", "", "", "fallback", nil, 5)
				withBudgetCheck(srv, tracker, budgetplugin.NewPricingLookup(nil))

				status, body := postAudioMultipart(t, gateway, route.path, "missing", fallbackAdmissionKey)
				if status != http.StatusNotFound || !strings.Contains(body, "model_not_found") {
					t.Fatalf("status=%d body=%s, want requested-model 404", status, body)
				}
				assertNoFallbackDetail(t, body)
				if got := firstUp.served(); len(got) != 0 {
					t.Fatalf("over-budget fallback reached upstream: %v", got)
				}
			})

			t.Run(prefix+"/role permits fallback model and provider", func(t *testing.T) {
				chains := map[string][]string{"missing": {"fallback"}}
				srv, gateway, firstUp, _ := newAudioFallbackServer(t, orgChains, chains, nil, nil)
				withRolePermissions(srv, "models:missing", "models:fallback", "providers:audio-first")

				status, body := postAudioMultipart(t, gateway, route.path, "missing", fallbackAdmissionKey)
				if status != http.StatusOK || !strings.Contains(body, "served:fallback") {
					t.Fatalf("status=%d body=%s, want 200 served:fallback", status, body)
				}
				if got := firstUp.served(); !slices.Equal(got, []string{"fallback"}) {
					t.Fatalf("audio-first served %v, want [fallback]", got)
				}
			})
		}
	}
}
