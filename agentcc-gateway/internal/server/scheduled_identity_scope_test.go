package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/plugins/ipacl"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

const (
	scheduledCreator = "synthetic-creator"
	scheduledPeer    = "synthetic-peer"
	scheduledForeign = "synthetic-foreign"
	scheduledAddress = "198.51.100.23"
)

type scheduledObservation struct {
	keyID, orgID, ip, session, label string
	hasAuthorization                 bool
}

type scheduledObserver struct{ seen chan scheduledObservation }

func (*scheduledObserver) Name() string  { return "scheduled-identity-observer" }
func (*scheduledObserver) Priority() int { return 1000 }
func (p *scheduledObserver) ProcessRequest(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	p.seen <- scheduledObservation{
		keyID: rc.Metadata["auth_key_id"], orgID: rc.Metadata[tenant.MetadataKeyOrgID],
		ip: rc.Metadata["client_ip"], session: rc.SessionID, label: rc.Metadata["team"],
		hasAuthorization: rc.Metadata["authorization"] != "",
	}
	return pipeline.ResultContinue()
}
func (*scheduledObserver) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// Wait for publication without racing the worker by inspecting a running job.
// This client is installed on the test scheduler only and never dials a webhook.
type scheduledNotification chan struct{}

func (done scheduledNotification) RoundTrip(r *http.Request) (*http.Response, error) {
	r.Body.Close()
	done <- struct{}{}
	return &http.Response{StatusCode: http.StatusOK, Body: http.NoBody}, nil
}

type scheduledExecutionFixture struct {
	srv      *Server
	observer *scheduledObserver
	done     scheduledNotification
	calls    atomic.Int32
	orgCalls atomic.Int32
}

func newScheduledExecutionFixture(t *testing.T, configure func(*config.Config), extra ...pipeline.Plugin) *scheduledExecutionFixture {
	t.Helper()
	f := &scheduledExecutionFixture{observer: &scheduledObserver{seen: make(chan scheduledObservation, 8)}, done: make(scheduledNotification, 4)}
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodGet {
			fmt.Fprint(w, `{"data":[]}`)
			return
		}
		f.calls.Add(1)
		if r.Header.Get("Authorization") == "Bearer fixture-org-provider" {
			f.orgCalls.Add(1)
		}
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprint(w, `{"model":"gpt-4o","choices":[{"message":{"role":"assistant","content":"fixture answer"}}]}`)
	}))
	t.Cleanup(up.Close)
	cfg := config.DefaultConfig()
	cfg.Auth.Enabled = true
	cfg.Auth.Keys = []config.AuthKeyConfig{
		{Key: scheduledPeer, KeyType: "internal", Metadata: map[string]string{"org_id": "alpha"}},
		{Key: scheduledForeign, KeyType: "internal", Metadata: map[string]string{"org_id": "beta"}},
	}
	cfg.IPACL = config.IPACLConfig{Enabled: true, Allow: []string{scheduledAddress}, TrustedProxies: 1}
	cfg.Providers["openai"] = config.ProviderConfig{APIFormat: "openai", APIKey: "fixture-operator-provider", BaseURL: up.URL, Models: []string{"gpt-4o"}}
	cfg.Routing.AccessGroups = config.AccessGroupsConfig{"mini-only": {Models: []string{"gpt-4o-mini"}}}
	cfg.Routing.Scheduled.Enabled = true
	cfg.Routing.Scheduled.WorkerCount = 1
	cfg.Routing.Scheduled.RetryAttempts = 3
	cfg.Routing.Scheduled.RetryBackoff = time.Millisecond
	if configure != nil {
		configure(cfg)
	}
	keys := auth.NewKeyStore(cfg.Auth)
	keys.SyncFromHashes([]auth.SyncedKey{{ID: "fixture-id", KeyHash: auth.HashKey(scheduledCreator), Metadata: map[string]string{"org_id": "alpha"}}})
	orgs := tenant.NewStore()
	orgs.Set("alpha", &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openai": {Enabled: true, APIKey: "fixture-org-provider", Models: []string{"gpt-4o"}},
	}})
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	plugins := []pipeline.Plugin{ipacl.New(cfg.IPACL, orgs), authplugin.New(keys, cfg.Auth.Enabled), f.observer}
	engine := pipeline.NewEngine(append(plugins, extra...)...)
	f.srv = New(cfg, "", registry, engine, keys, nil, nil, nil, testModelDBPtr(), orgs, nil)
	f.srv.ready.Store(true)
	f.srv.scheduler.SetWebhookClient(&http.Client{Transport: f.done})
	t.Cleanup(func() {
		f.srv.scheduler.Stop()
		_ = f.srv.Shutdown(context.Background())
	})
	return f
}

func (f *scheduledExecutionFixture) request(method, path, key, body string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	r.Header.Set("Content-Type", "application/json")
	r.Header.Set("X-Forwarded-For", "203.0.113.1, "+scheduledAddress)
	r.Header.Set("x-agentcc-metadata", `{"team":"nightly","client_ip":"203.0.113.2"}`)
	r.Header.Set("x-agentcc-session-id", "nightly-run")
	if key != "" {
		r.Header.Set("Authorization", "Bearer "+key)
	}
	w := httptest.NewRecorder()
	f.srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

func (f *scheduledExecutionFixture) submit(t *testing.T, key string, after time.Duration) string {
	t.Helper()
	body := fmt.Sprintf(`{"scheduled_at":%q,"webhook_url":"https://example.invalid/done","request":{"model":"gpt-4o","stream":true,"messages":[{"role":"user","content":"test"}]}}`, time.Now().Add(after).Format(time.RFC3339Nano))
	w := f.request(http.MethodPost, "/v1/scheduled", key, body)
	if w.Code != http.StatusCreated {
		t.Fatalf("submit returned %d", w.Code)
	}
	var j scheduled.ScheduledJob
	if err := json.Unmarshal(w.Body.Bytes(), &j); err != nil || j.ID == "" {
		t.Fatal("missing scheduled job id")
	}
	for _, private := range []string{scheduledCreator, "fixture-id", auth.HashKey(scheduledCreator), scheduledAddress, "nightly-run"} {
		if strings.Contains(w.Body.String(), private) {
			t.Fatal("submit serialized private execution state")
		}
	}
	return j.ID
}

func (f *scheduledExecutionFixture) wait(t *testing.T) {
	t.Helper()
	select {
	case <-f.done:
	case <-time.After(10 * time.Second):
		t.Fatal("scheduler did not publish a terminal outcome")
	}
}

func TestScheduledJobRunsAsSubmittingKey(t *testing.T) {
	f := newScheduledExecutionFixture(t, nil)
	id := f.submit(t, scheduledCreator, time.Second)
	f.wait(t)
	select {
	case seen := <-f.observer.seen:
		if seen != (scheduledObservation{keyID: "fixture-id", orgID: "alpha", ip: scheduledAddress, session: "nightly-run", label: "nightly"}) {
			t.Error("pipeline identity or request options differ from the submitting caller")
		}
	default:
		t.Fatal("request did not reach the authenticated pipeline")
	}
	if f.calls.Load() != 1 || f.orgCalls.Load() != 1 {
		t.Error("expected exactly one completion using the org provider")
	}
	for _, key := range []string{scheduledCreator, scheduledPeer} {
		w := f.request(http.MethodGet, "/v1/scheduled/"+id, key, "")
		var job scheduled.ScheduledJob
		if w.Code != http.StatusOK || json.Unmarshal(w.Body.Bytes(), &job) != nil || job.Status != scheduled.StatusCompleted || job.Attempts != 1 || !strings.Contains(string(job.Response), "fixture answer") {
			t.Fatal("owner could not read the completed result")
		}
	}
	got := f.request(http.MethodGet, "/v1/scheduled/"+id, scheduledForeign, "")
	missing := f.request(http.MethodGet, "/v1/scheduled/"+unknownScheduledID, scheduledForeign, "")
	if got.Code != http.StatusNotFound || got.Code != missing.Code || got.Body.String() != missing.Body.String() {
		t.Fatal("foreign result lookup differed from an unknown id")
	}
}

func TestScheduledJobRejectsChangedAuthority(t *testing.T) {
	for _, change := range []string{"revoked", "disabled", "expired", "deleted", "rotated", "model", "provider", "access group", "org", "key ACL", "org ACL"} {
		t.Run(change, func(t *testing.T) {
			f := newScheduledExecutionFixture(t, nil)
			id := f.submit(t, scheduledCreator, time.Hour)
			keys := f.srv.keyStore
			k := keys.Lookup(scheduledCreator)
			switch change {
			case "revoked":
				keys.Revoke(k.ID)
			case "disabled":
				// No setter for this status. The job is not eligible yet.
				k.Status = "disabled"
			case "expired":
				past := time.Now().Add(-time.Hour)
				keys.SyncFromHashes([]auth.SyncedKey{{ID: k.ID, KeyHash: k.KeyHash, Metadata: k.Metadata, ExpiresAt: &past}})
			case "key ACL":
				k.AllowedIPs = []string{"203.0.113.2"}
			case "deleted":
				keys.SyncFromHashes([]auth.SyncedKey{{ID: "other", KeyHash: auth.HashKey("other"), Metadata: k.Metadata}})
			case "rotated":
				keys.SyncFromHashes([]auth.SyncedKey{{ID: k.ID, KeyHash: auth.HashKey("replacement"), Metadata: k.Metadata}})
			case "model":
				keys.Update(k.ID, nil, nil, []string{"other-model"}, nil, nil, "")
			case "provider":
				keys.Update(k.ID, nil, nil, nil, []string{"other-provider"}, nil, "")
			case "access group":
				setScheduledTestMetadata(keys, k.ID, map[string]string{"access_groups": "mini-only"})
			case "org":
				setScheduledTestMetadata(keys, k.ID, map[string]string{"org_id": "beta"})
			case "org ACL":
				org := *f.srv.TenantStore.Get("alpha")
				org.IPACL = &tenant.IPACLConfig{Enabled: true, Deny: []string{scheduledAddress}}
				f.srv.TenantStore.Set("alpha", &org)
			}
			// Make the submitted job eligible only after changing the authority.
			store := f.srv.handlers.scheduledStore
			stored, err := store.Get(id)
			if err != nil {
				t.Fatal(err)
			}
			due := *stored
			due.ScheduledAt = time.Now()
			if err := store.Update(&due); err != nil {
				t.Fatal(err)
			}
			f.wait(t)
			job, err := store.Get(id)
			if err != nil || job.Status != scheduled.StatusFailed || job.Error != scheduled.ErrNotAuthorized.Error() || job.Attempts != 1 || job.Response != nil || f.calls.Load() != 0 {
				t.Error("expected a terminal authorization failure on the first attempt with no upstream call or result")
			}
		})
	}
}

func setScheduledTestMetadata(keys *auth.KeyStore, id string, patch map[string]string) {
	k := keys.Get(id)
	if k == nil {
		return
	}
	merged := make(map[string]string, len(k.Metadata)+len(patch))
	for mk, mv := range k.Metadata {
		merged[mk] = mv
	}
	for mk, mv := range patch {
		merged[mk] = mv
	}
	k.Metadata = merged
}
