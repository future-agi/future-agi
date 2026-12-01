package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/async"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// orgOnlyLockGateway serves the operator providers of lockedFallbackConfig (a
// lists "primary-model", b lists "backup-model") and the org's own instance of
// a, whose calls the witness records as org-a. Besides the byok and internal
// keys of lockedFallbackConfig it has a managed key in the same org.
func orgOnlyLockGateway(t *testing.T, witness *lockedFallbackWitness, orgProviders map[string]*tenant.ProviderConfig, configure func(*config.Config)) (*Server, *httptest.Server) {
	t.Helper()
	a := lockedFallbackUpstream(t, "operator-a", witness)
	b := lockedFallbackUpstream(t, "operator-b", witness)
	orgA := lockedFallbackUpstream(t, "org-a", witness)
	cfg := lockedFallbackConfig(a.URL, b.URL, false)
	cfg.Auth.Keys = append(cfg.Auth.Keys, config.AuthKeyConfig{Name: "synthetic-managed", Key: "synthetic-managed-probe", KeyType: "managed", Metadata: map[string]string{"org_id": "synthetic-org"}})
	if configure != nil {
		configure(cfg)
	}
	return lockedFallbackServer(t, cfg, &tenant.OrgConfig{Providers: orgProviders}, map[string]config.ProviderConfig{
		"a": {BaseURL: orgA.URL, APIFormat: "openai", Models: []string{"primary-model", "backup-model"}},
	})
}

// orgProviderA is an org provider config for a, listing modelIDs (by default
// both models).
func orgProviderA(enabled bool, apiKey string, modelIDs ...string) map[string]*tenant.ProviderConfig {
	if len(modelIDs) == 0 {
		modelIDs = []string{"primary-model", "backup-model"}
	}
	return map[string]*tenant.ProviderConfig{"a": {Enabled: enabled, APIKey: apiKey, Models: modelIDs}}
}

func orgOnlyLockedRC(keyType string) *models.RequestContext {
	return &models.RequestContext{Model: "primary-model", Metadata: map[string]string{
		"key_type": keyType, "key_org_id": "synthetic-org", "org_id": "synthetic-org",
		"provider_locked": "true", "provider_lock_target": "a",
	}}
}

// A key limited to its org's providers may lock only to a provider the org
// has enabled credentials for, and is then served with those credentials. An
// internal key's lock still names the operator's provider.
func TestProviderLockServesOrgKeysOnlyWithOrgCredentials(t *testing.T) {
	cases := []struct {
		name      string
		key       string
		org       map[string]*tenant.ProviderConfig
		wantCalls []string // nil: refused before any call
	}{
		{"byok/no-org-provider", "synthetic-org-probe", nil, nil},
		{"managed/no-org-provider", "synthetic-managed-probe", nil, nil},
		{"byok/org-provider-disabled", "synthetic-org-probe", orgProviderA(false, "synthetic-org-a"), nil},
		{"byok/org-provider-without-credentials", "synthetic-org-probe", orgProviderA(true, ""), nil},
		{"byok/org-provider", "synthetic-org-probe", orgProviderA(true, "synthetic-org-a"), []string{"org-a:backup-model:Bearer synthetic-org-a"}},
		{"internal/no-org-provider", lockedFallbackInternalKey, nil, []string{"operator-a:backup-model:Bearer synthetic-operator-a"}},
		{"internal/org-provider", lockedFallbackInternalKey, orgProviderA(true, "synthetic-org-a"), []string{"operator-a:backup-model:Bearer synthetic-operator-a"}},
	}
	for _, stream := range []bool{false, true} {
		for _, tc := range cases {
			t.Run(fmt.Sprintf("stream=%t/%s", stream, tc.name), func(t *testing.T) {
				var witness lockedFallbackWitness
				_, gateway := orgOnlyLockGateway(t, &witness, tc.org, nil)
				status, body, headers := adaptiveHTTPResponse(t, gateway, "backup-model", tc.key, stream, http.Header{"X-Agentcc-Provider-Lock": {"a"}})
				calls := witness.snapshot()
				if tc.wantCalls == nil {
					if status != http.StatusForbidden || !strings.Contains(body, "provider_lock_not_allowed") || len(calls) != 0 {
						t.Fatalf("lock to a provider the org has no credentials for: status=%d calls=%q body=%s", status, calls, body)
					}
					return
				}
				if status != http.StatusOK || !strings.Contains(body, "synthetic locked backup") || (stream && !strings.Contains(body, "[DONE]")) {
					t.Fatalf("locked request not served: status=%d calls=%q body=%s", status, calls, body)
				}
				if got := headers.Get("x-agentcc-provider-locked"); got != "a" {
					t.Errorf("accepted provider lock=%q, want a", got)
				}
				if fmt.Sprint(calls) != fmt.Sprint(tc.wantCalls) {
					t.Errorf("calls=%q want=%q", calls, tc.wantCalls)
				}
			})
		}
	}
}

// waitAsyncJob polls the job store until the job finishes.
func waitAsyncJob(t *testing.T, srv *Server, id string) *async.Job {
	t.Helper()
	deadline := time.Now().Add(5 * time.Second)
	for {
		job := srv.handlers.asyncStore.Get(id)
		if job == nil {
			t.Fatalf("job %s not stored", id)
		}
		if job.Status == async.StatusCompleted || job.Status == async.StatusFailed {
			return job
		}
		if time.Now().After(deadline) {
			t.Fatalf("job still %q after 5s", job.Status)
		}
		time.Sleep(10 * time.Millisecond)
	}
}

// A queued job runs on the provider the queuing request was resolved to. The
// operator's b also lists backup-model, so a job for the org's key that is
// resolved from the gateway config instead would be served with operator-b's
// credentials.
func TestAsyncJobUsesOrgProviderForOrgKey(t *testing.T) {
	for _, tc := range []struct{ name, key, lock, want string }{
		{"byok", "synthetic-org-probe", "", "org-a:backup-model:Bearer synthetic-org-a"},
		{"byok-locked", "synthetic-org-probe", "a", "org-a:backup-model:Bearer synthetic-org-a"},
		{"internal", lockedFallbackInternalKey, "", "operator-b:backup-model:Bearer synthetic-operator-b"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var witness lockedFallbackWitness
			srv, gateway := orgOnlyLockGateway(t, &witness, orgProviderA(true, "synthetic-org-a"), nil)
			headers := http.Header{"X-Agentcc-Async": {"true"}}
			if tc.lock != "" {
				headers.Set("X-Agentcc-Provider-Lock", tc.lock)
			}
			status, body, _ := adaptiveHTTPResponse(t, gateway, "backup-model", tc.key, false, headers)
			if status != http.StatusAccepted {
				t.Fatalf("submit: status=%d body=%s", status, body)
			}
			var submitted struct {
				JobID string `json:"job_id"`
			}
			if err := json.Unmarshal([]byte(body), &submitted); err != nil || submitted.JobID == "" {
				t.Fatalf("submit response: %s", body)
			}
			job := waitAsyncJob(t, srv, submitted.JobID)
			if job.Status != async.StatusCompleted {
				t.Fatalf("job status=%q error=%+v", job.Status, job.Error)
			}
			if calls := witness.snapshot(); fmt.Sprint(calls) != fmt.Sprint([]string{tc.want}) {
				t.Fatalf("calls=%q want=[%s]", calls, tc.want)
			}
		})
	}
}

// The async worker resolves a job for a key limited to its org's providers
// only among the org's providers, never from the gateway config.
func TestQueuedOrgProviderRefusesOperatorProviders(t *testing.T) {
	var witness lockedFallbackWitness
	srv, _ := orgOnlyLockGateway(t, &witness, nil, nil)
	for _, tc := range []struct {
		name string
		meta map[string]string
	}{
		{"model", map[string]string{}},
		{"model-match", map[string]string{"org_provider_model_match": "backup-model"}},
		{"locked", map[string]string{"provider_locked": "true", "provider_lock_target": "a"}},
	} {
		for _, keyType := range []string{"byok", "managed", ""} {
			t.Run(fmt.Sprintf("%s/key_type=%q", tc.name, keyType), func(t *testing.T) {
				rc := &models.RequestContext{Metadata: map[string]string{"key_type": keyType, "key_org_id": "synthetic-org", "org_id": "synthetic-org"}}
				for k, v := range tc.meta {
					rc.Metadata[k] = v
				}
				if !srv.handlers.orgProvidersOnly(context.Background(), rc) {
					t.Fatal("fixture key is not limited to its org's providers")
				}
				p, model, err := srv.handlers.queuedOrgProvider(context.Background(), rc, "backup-model")
				var apiErr *models.APIError
				if p != nil || !errors.As(err, &apiErr) || apiErr.Status != http.StatusForbidden {
					t.Fatalf("queued job resolved: provider=%v model=%q err=%v", p, model, err)
				}
			})
		}
	}
	if calls := witness.snapshot(); len(calls) != 0 {
		t.Fatalf("upstream calls: %q", calls)
	}
}

// A model fallback under an accepted lock serves a key limited to its org's
// providers only with the org's credentials for the locked provider.
func TestLockedFallbackNeverUsesOperatorCredentialsForOrgKey(t *testing.T) {
	for _, tc := range []struct {
		name, keyType, want string
		org                 map[string]*tenant.ProviderConfig
	}{
		{"byok/no-org-provider", "byok", "", nil},
		{"managed/no-org-provider", "managed", "", nil},
		{"byok/org-provider-disabled", "byok", "", orgProviderA(false, "synthetic-org-a", "primary-model")},
		{"byok/org-provider", "byok", "org", orgProviderA(true, "synthetic-org-a", "primary-model")},
		{"internal", "internal", "operator", nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var witness lockedFallbackWitness
			// The operator's a serves the fallback model; the org's a does not
			// list it, so only routing can reach a for it.
			srv, _ := orgOnlyLockGateway(t, &witness, tc.org, func(cfg *config.Config) {
				p := cfg.Providers["a"]
				p.Models = append(p.Models, "backup-model")
				cfg.Providers["a"] = p
			})
			operatorA, ok := srv.handlers.registry.GetProvider("a")
			if !ok {
				t.Fatal("operator a not registered")
			}
			rc := orgOnlyLockedRC(tc.keyType)
			p, id, model, ok := srv.handlers.resolveFallbackProviderExcluding(context.Background(), "synthetic-org", srv.handlers.tenantStore.Get("synthetic-org"), rc, "backup-model", nil)
			switch tc.want {
			case "":
				if ok || p != nil {
					t.Fatalf("org key fallback resolved to provider=%v id=%q model=%q", p, id, model)
				}
			case "org":
				if !ok || id != "a" || p == nil || p == operatorA {
					t.Fatalf("org key fallback: ok=%t id=%q operator=%t", ok, id, p == operatorA)
				}
			case "operator":
				if !ok || id != "a" || p != operatorA {
					t.Fatalf("internal key fallback: ok=%t id=%q operator=%t", ok, id, p == operatorA)
				}
			}
			if calls := witness.snapshot(); len(calls) != 0 {
				t.Fatalf("upstream calls: %q", calls)
			}
		})
	}
}

// Failover under an accepted lock admits a key limited to its org's providers
// only with the org's credentials for the locked provider.
func TestLockedFailoverNeverAdmitsOperatorCredentialsForOrgKey(t *testing.T) {
	for _, tc := range []struct {
		name, keyType, want string
		org                 map[string]*tenant.ProviderConfig
	}{
		{"byok/no-org-provider", "byok", "", nil},
		{"managed/no-org-provider", "managed", "", nil},
		{"byok/org-provider-without-credentials", "byok", "", orgProviderA(true, "", "primary-model")},
		{"byok/org-provider", "byok", "org", orgProviderA(true, "synthetic-org-a", "primary-model")},
		{"internal", "internal", "operator", nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var witness lockedFallbackWitness
			srv, _ := orgOnlyLockGateway(t, &witness, tc.org, nil)
			fo := srv.handlers.failover.Load()
			if fo == nil {
				t.Fatal("failover not configured")
			}
			operatorA, ok := srv.handlers.registry.GetProvider("a")
			if !ok {
				t.Fatal("operator a not registered")
			}
			var served []providers.Provider
			_, err := srv.handlers.executeProviderFailover(context.Background(), orgOnlyLockedRC(tc.keyType), fo, srv.handlers.tenantStore.Get("synthetic-org"), func(_ context.Context, _ string, p providers.Provider, _ string) error {
				served = append(served, p)
				return nil
			})
			switch tc.want {
			case "":
				if err == nil || len(served) != 0 {
					t.Fatalf("org key failover admitted an operator credential: err=%v attempts=%d", err, len(served))
				}
			case "org":
				if err != nil || len(served) != 1 || served[0] == operatorA {
					t.Fatalf("org key failover: err=%v attempts=%d", err, len(served))
				}
			case "operator":
				if err != nil || len(served) != 1 || served[0] != operatorA {
					t.Fatalf("internal key failover: err=%v attempts=%d", err, len(served))
				}
			}
			if calls := witness.snapshot(); len(calls) != 0 {
				t.Fatalf("upstream calls: %q", calls)
			}
		})
	}
}
