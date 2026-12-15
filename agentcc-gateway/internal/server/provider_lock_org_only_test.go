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
// a, whose calls the witness records as org-a. Its keys are those of
// lockedFallbackConfig: byok, internal, and managed with and without credits,
// and its pipeline runs the credits plugin.
func orgOnlyLockGateway(t *testing.T, witness *lockedFallbackWitness, orgProviders map[string]*tenant.ProviderConfig, configure func(*config.Config)) (*Server, *httptest.Server) {
	t.Helper()
	a := lockedFallbackUpstream(t, "operator-a", witness)
	b := lockedFallbackUpstream(t, "operator-b", witness)
	orgA := lockedFallbackUpstream(t, "org-a", witness)
	cfg := lockedFallbackConfig(a.URL, b.URL, false)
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

// A byok key may lock only to a provider the org has enabled credentials for,
// and is then served with those credentials. A managed key is served the same
// way when the org has them, and otherwise by the configured provider, but only
// while it has credits. An internal key's lock still names the configured
// provider.
func TestProviderLockCredentialsByKeyType(t *testing.T) {
	operatorA := []string{"operator-a:backup-model:Bearer synthetic-operator-a"}
	orgA := []string{"org-a:backup-model:Bearer synthetic-org-a"}
	cases := []struct {
		name    string
		key     string
		org     map[string]*tenant.ProviderConfig
		refusal string   // "lock": 403 provider_lock_not_allowed; "credits": 402 insufficient_credits
		want    []string // upstream calls when served
	}{
		{name: "byok/no-org-provider", key: "synthetic-org-probe", refusal: "lock"},
		{name: "byok/org-provider-disabled", key: "synthetic-org-probe", org: orgProviderA(false, "synthetic-org-a"), refusal: "lock"},
		{name: "byok/org-provider-without-credentials", key: "synthetic-org-probe", org: orgProviderA(true, ""), refusal: "lock"},
		{name: "byok/org-provider", key: "synthetic-org-probe", org: orgProviderA(true, "synthetic-org-a"), want: orgA},
		{name: "managed/no-org-provider", key: lockedFallbackManagedKey, want: operatorA},
		{name: "managed/org-provider-disabled", key: lockedFallbackManagedKey, org: orgProviderA(false, "synthetic-org-a"), want: operatorA},
		{name: "managed/org-provider", key: lockedFallbackManagedKey, org: orgProviderA(true, "synthetic-org-a"), want: orgA},
		{name: "managed-no-credits/no-org-provider", key: lockedFallbackEmptyManagedKey, refusal: "credits"},
		{name: "managed-no-credits/org-provider", key: lockedFallbackEmptyManagedKey, org: orgProviderA(true, "synthetic-org-a"), refusal: "credits"},
		{name: "internal/no-org-provider", key: lockedFallbackInternalKey, want: operatorA},
		{name: "internal/org-provider", key: lockedFallbackInternalKey, org: orgProviderA(true, "synthetic-org-a"), want: operatorA},
	}
	for _, stream := range []bool{false, true} {
		for _, tc := range cases {
			t.Run(fmt.Sprintf("stream=%t/%s", stream, tc.name), func(t *testing.T) {
				var witness lockedFallbackWitness
				var configure func(*config.Config)
				if tc.key == lockedFallbackInternalKey {
					configure = func(cfg *config.Config) {
						pa := cfg.Providers["a"]
						pa.Models = append(pa.Models, "backup-model")
						cfg.Providers["a"] = pa
					}
				}
				_, gateway := orgOnlyLockGateway(t, &witness, tc.org, configure)
				status, body, headers := adaptiveHTTPResponse(t, gateway, "backup-model", tc.key, stream, http.Header{"X-Agentcc-Provider-Lock": {"a"}})
				calls := witness.snapshot()
				switch tc.refusal {
				case "lock":
					if status != http.StatusForbidden || !strings.Contains(body, "provider_lock_not_allowed") || len(calls) != 0 {
						t.Fatalf("lock to a provider the org has no credentials for: status=%d calls=%q body=%s", status, calls, body)
					}
					return
				case "credits":
					if status != http.StatusPaymentRequired || !strings.Contains(body, "insufficient_credits") || len(calls) != 0 {
						t.Fatalf("managed key without credits: status=%d calls=%q body=%s", status, calls, body)
					}
					return
				}
				if status != http.StatusOK || !strings.Contains(body, "synthetic locked backup") || (stream && !strings.Contains(body, "[DONE]")) {
					t.Fatalf("locked request not served: status=%d calls=%q body=%s", status, calls, body)
				}
				if got := headers.Get("x-agentcc-provider-locked"); got != "a" {
					t.Errorf("accepted provider lock=%q, want a", got)
				}
				if fmt.Sprint(calls) != fmt.Sprint(tc.want) {
					t.Errorf("calls=%q want=%q", calls, tc.want)
				}
			})
		}
	}
}

// A managed key with no credits left is refused before any provider call, so
// its lock to a configured provider reaches neither that provider nor the
// model fallback on it. With credits, the same request is served by the
// fallback on the configured provider.
func TestLockedFallbackForManagedKeyNeedsCredits(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			var witness lockedFallbackWitness
			_, gateway := orgOnlyLockGateway(t, &witness, nil, func(cfg *config.Config) {
				p := cfg.Providers["a"]
				p.Models = append(p.Models, "backup-model")
				cfg.Providers["a"] = p
			})
			status, body, headers := lockedFallbackRequest(t, gateway, stream, "a", "", lockedFallbackManagedKey)
			want := []string{"operator-a:primary-model:Bearer synthetic-operator-a", "operator-a:backup-model:Bearer synthetic-operator-a"}
			calls := witness.snapshot()
			if status != http.StatusOK || !strings.Contains(body, "synthetic locked backup") || (stream && !strings.Contains(body, "[DONE]")) || headers.Get("x-agentcc-fallback-used") != "true" {
				t.Fatalf("managed key's locked fallback: status=%d calls=%q body=%s", status, calls, body)
			}
			if fmt.Sprint(calls) != fmt.Sprint(want) {
				t.Fatalf("calls=%q want=%q", calls, want)
			}
			status, body, _ = lockedFallbackRequest(t, gateway, stream, "a", "", lockedFallbackEmptyManagedKey)
			if status != http.StatusPaymentRequired || !strings.Contains(body, "insufficient_credits") {
				t.Fatalf("managed key without credits: status=%d body=%s", status, body)
			}
			if calls := witness.snapshot(); fmt.Sprint(calls) != fmt.Sprint(want) {
				t.Fatalf("request without credits reached an upstream: calls=%q", calls)
			}
		})
	}
}

// waitLockAsyncJob polls the job store until the job finishes.
func waitLockAsyncJob(t *testing.T, srv *Server, id string) *async.Job {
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
// operator's b also lists backup-model, so a job for an org key that is
// resolved from the gateway config instead would be served with operator-b's
// credentials. A managed key's lock to a provider the org has no credentials
// for runs on the configured provider while the key has credits, and fails
// with insufficient_credits when it has none.
func TestAsyncJobProviderByKeyType(t *testing.T) {
	for _, tc := range []struct {
		name, key, lock string
		org             bool
		want            string // the job's one upstream call; "" when it fails on credits
	}{
		{"byok", "synthetic-org-probe", "", true, "org-a:backup-model:Bearer synthetic-org-a"},
		{"byok-locked", "synthetic-org-probe", "a", true, "org-a:backup-model:Bearer synthetic-org-a"},
		{"managed", lockedFallbackManagedKey, "", true, "org-a:backup-model:Bearer synthetic-org-a"},
		{"managed-locked", lockedFallbackManagedKey, "a", true, "org-a:backup-model:Bearer synthetic-org-a"},
		{"managed-locked/no-org-provider", lockedFallbackManagedKey, "a", false, "operator-a:backup-model:Bearer synthetic-operator-a"},
		{"managed-no-credits-locked/no-org-provider", lockedFallbackEmptyManagedKey, "a", false, ""},
		{"internal", lockedFallbackInternalKey, "", true, "operator-b:backup-model:Bearer synthetic-operator-b"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var witness lockedFallbackWitness
			var org map[string]*tenant.ProviderConfig
			if tc.org {
				org = orgProviderA(true, "synthetic-org-a")
			}
			srv, gateway := orgOnlyLockGateway(t, &witness, org, nil)
			headers := http.Header{"X-Agentcc-Async": {"true"}}
			if tc.lock != "" {
				headers.Set("X-Agentcc-Provider-Lock", tc.lock)
			}
			status, body, _ := adaptiveHTTPResponse(t, gateway, "backup-model", tc.key, false, headers)
			if tc.key != lockedFallbackInternalKey {
				if status != http.StatusBadRequest || !strings.Contains(body, "deferred_run_unavailable") {
					t.Fatalf("org key async submit: status=%d body=%s, want 400 deferred_run_unavailable", status, body)
				}
				if calls := witness.snapshot(); len(calls) != 0 {
					t.Fatalf("refused org async reached upstream: calls=%q", calls)
				}
				return
			}
			if status != http.StatusAccepted {
				t.Fatalf("submit: status=%d body=%s", status, body)
			}
			var submitted struct {
				JobID string `json:"job_id"`
			}
			if err := json.Unmarshal([]byte(body), &submitted); err != nil || submitted.JobID == "" {
				t.Fatalf("submit response: %s", body)
			}
			job := waitLockAsyncJob(t, srv, submitted.JobID)
			if tc.want == "" {
				if job.Status != async.StatusFailed || job.Error == nil || job.Error.Status != http.StatusPaymentRequired || job.Error.Type != "insufficient_credits" {
					t.Fatalf("job without credits: status=%q error=%+v", job.Status, job.Error)
				}
				if calls := witness.snapshot(); len(calls) != 0 {
					t.Fatalf("job without credits reached an upstream: calls=%q", calls)
				}
				return
			}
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
// among the org's providers. Only a managed key's accepted lock may resolve to
// the configured provider; the job's credits are checked when it runs.
func TestQueuedOrgProviderOperatorProvidersByKeyType(t *testing.T) {
	var witness lockedFallbackWitness
	srv, _ := orgOnlyLockGateway(t, &witness, nil, nil)
	operatorA, ok := srv.handlers.registry.GetProvider("a")
	if !ok {
		t.Fatal("operator a not registered")
	}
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
				if keyType == "managed" && tc.name == "locked" {
					if err != nil || p != operatorA || model != "backup-model" || rc.Provider != "a" {
						t.Fatalf("managed key's queued lock: operator=%t model=%q provider=%q err=%v", p == operatorA, model, rc.Provider, err)
					}
					return
				}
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

// A model fallback under an accepted lock serves a byok key, or one of unknown
// type, only with the org's credentials for the locked provider. A managed key
// may also be served by the configured locked provider, whose request the
// credits plugin admitted before the first provider call; without a lock it is
// served only by the org's providers.
func TestLockedFallbackOperatorCredentialsByKeyType(t *testing.T) {
	for _, tc := range []struct {
		name, keyType, want string
		unlocked            bool
		org                 map[string]*tenant.ProviderConfig
	}{
		{"byok/no-org-provider", "byok", "", false, nil},
		{"unknown/no-org-provider", "", "", false, nil},
		{"byok/org-provider-disabled", "byok", "", false, orgProviderA(false, "synthetic-org-a", "primary-model")},
		{"byok/org-provider", "byok", "org", false, orgProviderA(true, "synthetic-org-a", "primary-model")},
		{"managed/no-org-provider", "managed", "operator", false, nil},
		{"managed/org-provider", "managed", "org", false, orgProviderA(true, "synthetic-org-a", "primary-model")},
		{"managed/unlocked", "managed", "", true, nil},
		{"internal", "internal", "operator", false, nil},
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
			if tc.unlocked {
				delete(rc.Metadata, "provider_locked")
				delete(rc.Metadata, "provider_lock_target")
			}
			p, id, model, ok := srv.handlers.resolveFallbackProviderExcluding(context.Background(), "synthetic-org", srv.handlers.tenantStore.Get("synthetic-org"), rc, "backup-model", nil)
			switch tc.want {
			case "":
				if ok || p != nil {
					t.Fatalf("fallback resolved to provider=%v id=%q model=%q", p, id, model)
				}
			case "org":
				if !ok || id != "a" || p == nil || p == operatorA {
					t.Fatalf("fallback with org credentials: ok=%t id=%q operator=%t", ok, id, p == operatorA)
				}
			case "operator":
				if !ok || id != "a" || p != operatorA {
					t.Fatalf("fallback with operator credentials: ok=%t id=%q operator=%t", ok, id, p == operatorA)
				}
			}
			if calls := witness.snapshot(); len(calls) != 0 {
				t.Fatalf("upstream calls: %q", calls)
			}
		})
	}
}

// Failover under an accepted lock admits a byok key, or one of unknown type,
// only with the org's credentials for the locked provider. A managed key may
// also be admitted to the configured locked provider; without a lock it is
// admitted only to the org's providers.
func TestLockedFailoverOperatorCredentialsByKeyType(t *testing.T) {
	for _, tc := range []struct {
		name, keyType, want string
		unlocked            bool
		org                 map[string]*tenant.ProviderConfig
	}{
		{"byok/no-org-provider", "byok", "", false, nil},
		{"unknown/no-org-provider", "", "", false, nil},
		{"byok/org-provider-without-credentials", "byok", "", false, orgProviderA(true, "", "primary-model")},
		{"byok/org-provider", "byok", "org", false, orgProviderA(true, "synthetic-org-a", "primary-model")},
		{"managed/no-org-provider", "managed", "operator", false, nil},
		{"managed/org-provider", "managed", "org", false, orgProviderA(true, "synthetic-org-a", "primary-model")},
		{"managed/unlocked", "managed", "", true, nil},
		{"internal", "internal", "operator", false, nil},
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
			rc := orgOnlyLockedRC(tc.keyType)
			if tc.unlocked {
				delete(rc.Metadata, "provider_locked")
				delete(rc.Metadata, "provider_lock_target")
			}
			var served []providers.Provider
			_, err := srv.handlers.executeProviderFailover(context.Background(), rc, fo, srv.handlers.tenantStore.Get("synthetic-org"), func(_ context.Context, _ string, p providers.Provider, _ string) error {
				served = append(served, p)
				return nil
			})
			switch tc.want {
			case "":
				if err == nil || len(served) != 0 {
					t.Fatalf("failover admitted an operator credential: err=%v attempts=%d", err, len(served))
				}
			case "org":
				if err != nil || len(served) != 1 || served[0] == operatorA {
					t.Fatalf("failover with org credentials: err=%v attempts=%d", err, len(served))
				}
			case "operator":
				if err != nil || len(served) != 1 || served[0] != operatorA {
					t.Fatalf("failover with operator credentials: err=%v attempts=%d", err, len(served))
				}
			}
			if calls := witness.snapshot(); len(calls) != 0 {
				t.Fatalf("upstream calls: %q", calls)
			}
		})
	}
}
