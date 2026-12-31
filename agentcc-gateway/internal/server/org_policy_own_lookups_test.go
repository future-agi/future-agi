package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/catalog"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	"github.com/futureagi/agentcc-gateway/internal/providers"
	"github.com/futureagi/agentcc-gateway/internal/routing/eligibility"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
	"github.com/futureagi/agentcc-gateway/internal/video"
)

// The organization's provider rules on the paths that find their provider
// outside chat's routing: speech sessions, decisions of internal callers,
// video jobs, mirror copies, queued chat jobs and batches.

// denyProviders is a provider lock that the org extends to every endpoint.
func denyProviders(ids ...string) *tenant.RoutingConfig {
	routing := denyProvidersOnChat(ids...)
	routing.ProviderRulesAllEndpoints = &onAllEndpoints
	return routing
}

// denyProvidersOnChat is a provider lock on chat completions and Messages.
func denyProvidersOnChat(ids ...string) *tenant.RoutingConfig {
	return &tenant.RoutingConfig{ProviderLock: &tenant.ProviderLockConfig{Enabled: true, DenyProviders: ids}}
}

// expectOrgRefusal checks a 403 model_not_permitted that names the rule.
func expectOrgRefusal(t *testing.T, w *httptest.ResponseRecorder, reason string) {
	t.Helper()
	var got struct {
		Error struct {
			Code     string            `json:"code"`
			Metadata map[string]string `json:"metadata"`
		} `json:"error"`
	}
	_ = json.Unmarshal(w.Body.Bytes(), &got)
	if w.Code != http.StatusForbidden || got.Error.Code != codeModelNotPermitted || got.Error.Metadata["reason"] != reason {
		t.Errorf("status %d, body %s; want a 403 %s with reason %s", w.Code, w.Body, codeModelNotPermitted, reason)
	}
}

// A session goes to the first of the org's speech providers that the key and
// the org's rules both allow. When none is left the session is refused before
// the WebSocket opens, and no vendor is called.
func TestSpeechSessionUsesAProviderTheOrgRulesAllow(t *testing.T) {
	const path = "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000"
	for _, tc := range []struct {
		name         string
		deny         []string
		keyProviders []string
		served       string // the provider that serves, or "" for a refusal
		reason       string // the org rule a refusal names, or "" for the key's
	}{
		{name: "no_rule", served: "deepgram"},
		{name: "first_refused", deny: []string{"deepgram"}, served: "deepgram-eu"},
		{name: "second_refused", deny: []string{"deepgram-eu"}, served: "deepgram"},
		{name: "every_one_refused", deny: []string{"deepgram", "deepgram-eu"}, reason: eligibility.CodeOrgProviderDenied},
		{name: "key_refuses_first_org_refuses_second", deny: []string{"deepgram-eu"}, keyProviders: []string{"deepgram-eu"}},
		{name: "org_refuses_first_key_refuses_second", deny: []string{"deepgram"}, keyProviders: []string{"deepgram"}, reason: eligibility.CodeOrgProviderDenied},
	} {
		t.Run(tc.name, func(t *testing.T) {
			cfg := config.DefaultConfig()
			own := map[string]*tenant.ProviderConfig{}
			dials := map[string]func() []recordedSpeechDial{}
			for _, id := range []string{"deepgram", "deepgram-eu"} {
				upstream, recorded := startRecordingSpeechUpstream(t)
				dials[id] = recorded
				cfg.Providers[id] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "fixture-operator", APIFormat: "deepgram"}
				own[id] = &tenant.ProviderConfig{Enabled: true, APIKey: "fixture-" + id, APIFormat: "deepgram"}
			}
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "speech", Key: orgPolicyKey, Owner: "fixture", KeyType: "byok",
				Providers: tc.keyProviders, Metadata: map[string]string{"org_id": orgPolicyOrg}}}
			orgs := tenant.NewStore()
			orgs.Set(orgPolicyOrg, &tenant.OrgConfig{Routing: denyProviders(tc.deny...), Providers: own})
			srv, _ := newSpeechBYOKGateway(t, cfg, orgs)

			w := dialOrgPolicyWebSocket(srv, path, orgPolicyKey)

			for id, recorded := range dials {
				want := 0
				if id == tc.served {
					want = 1
				}
				if got := len(recorded()); got != want {
					t.Errorf("%s got %d sessions, want %d", id, got, want)
				}
			}
			switch {
			case tc.served != "":
				if w.Code != http.StatusSwitchingProtocols {
					t.Errorf("status %d, want an open session: %s", w.Code, w.Body)
				}
			case tc.reason != "":
				expectOrgRefusal(t, w, tc.reason)
			case w.Code != http.StatusForbidden || !strings.Contains(w.Body.String(), "API key does not have access to provider: deepgram"):
				t.Errorf("status %d, body %s; want the key's refusal of the first provider", w.Code, w.Body)
			}
		})
	}
}

// A session on the platform's speech credential is held to the rules of the
// org of its key.
func TestPlatformSpeechSessionIsHeldToTheOrgRules(t *testing.T) {
	for _, denied := range []bool{false, true} {
		upstream, recorded := startRecordingSpeechUpstream(t)
		cfg := config.DefaultConfig()
		cfg.Providers["deepgram"] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "fixture-operator", APIFormat: "deepgram"}
		cfg.Auth.Enabled = true
		cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "internal", Key: orgPolicyKey, Owner: "fixture", KeyType: "internal", Metadata: map[string]string{"org_id": orgPolicyOrg}}}
		orgs := tenant.NewStore()
		org := &tenant.OrgConfig{}
		if denied {
			org.Routing = denyProviders("deepgram")
		}
		orgs.Set(orgPolicyOrg, org)
		srv, _ := newSpeechBYOKGateway(t, cfg, orgs)

		w := dialOrgPolicyWebSocket(srv, "/deepgram/v1/listen?model=nova-3&encoding=linear16&sample_rate=16000", orgPolicyKey)

		if !denied && (w.Code != http.StatusSwitchingProtocols || len(recorded()) != 1) {
			t.Errorf("without a rule: status %d after %d sessions: %s", w.Code, len(recorded()), w.Body)
		}
		if denied {
			expectOrgRefusal(t, w, eligibility.CodeOrgProviderDenied)
			if n := len(recorded()); n != 0 {
				t.Errorf("the refused provider got %d sessions", n)
			}
		}
	}
}

// An internal caller brings the provider key of a decision. The rules are
// those of the org of its own gateway key; a gateway key of no org has none.
func TestInternalDecisionIsHeldToTheRulesOfItsKeysOrg(t *testing.T) {
	const orgKey = "fixture-internal-org-key"
	org := defaultOrgA()
	org.Routing = denyProviders("typesafe")
	g := newDecisionGateway(t, decisionGatewayOptions{
		orgs: map[string]*tenant.OrgConfig{"org-a": org},
		config: func(cfg *config.Config, _ string) {
			cfg.Auth.Keys = append(cfg.Auth.Keys, config.AuthKeyConfig{Name: "internal-org", Key: orgKey, Owner: "svc", KeyType: "internal", Metadata: map[string]string{"org_id": "org-a"}})
		},
	})

	expectOrgRefusal(t, g.post(t, orgKey, decisionSysBody, models.ProviderKeyHeader, callerOwnKey), eligibility.CodeOrgProviderDenied)
	if n := g.upstream.calls(); n != 0 {
		t.Errorf("the refused provider got %d calls", n)
	}
	if w := g.post(t, keyInternal, decisionSysBody, models.ProviderKeyHeader, callerOwnKey); w.Code != http.StatusOK || g.upstream.calls() != 1 {
		t.Errorf("a key of no org: status %d after %d calls, want 200 after 1: %s", w.Code, g.upstream.calls(), w.Body)
	}
}

// The rules hold when a video job is submitted. A job accepted before its org
// set a rule keeps the provider it was accepted for: the worker sends it
// there, and its owner can still read, cancel and delete it.
func TestVideoJobKeepsTheProviderItWasAcceptedFor(t *testing.T) {
	f := newVideoHTTP(t)
	first := f.request(http.MethodPost, "/v1/videos", f.keyA, "accepted", videoTestBody)
	if first.Code != http.StatusAccepted {
		t.Fatal(first.Code, first.Body)
	}
	id := jsonObject(t, first)["id"].(string)
	f.s.handlers.tenantStore.Set("a", &tenant.OrgConfig{Routing: denyProviders("byteplus")})

	expectOrgRefusal(t, f.request(http.MethodPost, "/v1/videos", f.keyA, "later", videoTestBody), eligibility.CodeOrgProviderDenied)
	expectOrgRefusal(t, f.request(http.MethodPost, "/v1/videos", f.keyA, "accepted", videoTestBody), eligibility.CodeOrgProviderDenied)
	if other := f.request(http.MethodPost, "/v1/videos", f.keyB, "other-org", videoTestBody); other.Code != http.StatusAccepted {
		t.Errorf("an org without the rule: status %d, want 202: %s", other.Code, other.Body)
	}

	if err := f.service.NewWorker().Tick(context.Background()); err != nil {
		t.Fatal(err)
	}
	job, err := f.store.GetAccounting(context.Background(), id)
	if err != nil {
		t.Fatal(err)
	}
	if job.Service != "byteplus" || job.ProviderJobID != "fake-id" || job.Status != video.StatusQueued {
		t.Errorf("job on %q with provider job %q is %s, want it queued at byteplus as fake-id", job.Service, job.ProviderJobID, job.Status)
	}

	for _, call := range []struct{ method, path string }{
		{http.MethodGet, "/v1/videos"},
		{http.MethodGet, "/v1/videos/" + id},
		{http.MethodPost, "/v1/videos/" + id + "/cancel"},
		{http.MethodDelete, "/v1/videos/" + id},
	} {
		if w := f.request(call.method, call.path, f.keyA, "", ""); w.Code >= 400 {
			t.Errorf("%s %s: status %d, want the owner's answer: %s", call.method, call.path, w.Code, w.Body)
		}
	}
}

// mirrorCopies counts the copies the mirror target got. A copy is sent in the
// background, so for a request that must have none it waits a moment for one.
func mirrorCopies(t *testing.T, g *cfgSecGateway, want int) int {
	t.Helper()
	if want > 0 {
		waitForUpstreamCalls(t, g.shadow, want)
	}
	for deadline := time.Now().Add(100 * time.Millisecond); g.shadow.count() == want && time.Now().Before(deadline); {
		time.Sleep(5 * time.Millisecond)
	}
	return g.shadow.count()
}

// A mirror copy is sent only to a provider allowed by the rules that the org
// extends to every endpoint, whichever way its target is found. A refused copy
// is skipped, and the request it copies is answered as before. Rules on chat
// completions and Messages leave the copy as it is.
func TestMirrorCopyIsHeldToTheOrgRules(t *testing.T) {
	request := func(mirror string) map[string]string {
		return map[string]string{"x-agentcc-config": `{"mirror":` + mirror + `}`}
	}
	const (
		named  = `{"target_provider":"shadow","target_model":"m-shadow","sample_rate":1.0}`
		listed = `{"target_model":"m-shadow","sample_rate":1.0}`
	)
	global := func(cfg *config.Config) {
		cfg.Routing.Mirror = config.MirrorConfig{Enabled: true, Rules: []config.MirrorRule{{SourceModel: "*", TargetProvider: "shadow", TargetModel: "m-shadow", SampleRate: 1}}}
	}
	for _, tc := range []struct {
		name, key string
		headers   map[string]string
		config    func(*config.Config)
	}{
		{"own_provider_named", cfgSecByokKey, request(named), nil},
		{"own_provider_by_model", cfgSecByokKey, request(listed), nil},
		{"operator_provider_named", cfgSecIntlKey, request(named), nil},
		{"operator_provider_by_model", cfgSecIntlKey, request(listed), nil},
		{"operator_mirror", cfgSecIntlKey, nil, global},
		{"operator_mirror_sampled_by_request", cfgSecIntlKey, request(`{"sample_rate":1.0}`), global},
	} {
		t.Run(tc.name, func(t *testing.T) {
			for _, rule := range []struct {
				name    string
				routing *tenant.RoutingConfig
				copies  int
			}{
				{"no_rule", nil, 1},
				{"allowed", denyProviders("beta"), 1},
				{"lock_refuses", denyProviders("shadow"), 0},
				{"lock_on_chat", denyProvidersOnChat("shadow"), 1},
				{"data_policy_refuses", &tenant.RoutingConfig{DataPolicy: &tenant.DataPolicyConfig{ZDR: true}, ProviderRulesAllEndpoints: &onAllEndpoints}, 0},
				{"data_policy_on_chat", &tenant.RoutingConfig{DataPolicy: &tenant.DataPolicyConfig{ZDR: true}}, 1},
			} {
				t.Run(rule.name, func(t *testing.T) {
					logs := captureServerDebugLog(t)
					g := newCfgSecGateway(t, rule.routing, tc.config)
					// alpha, which serves the request itself, is always attested.
					g.srv.handlers.tenantStore.Get(cfgSecOrg).Providers["alpha"].ZDRAttested = true

					w := cfgSecChat(g.srv, tc.key, "m-primary", false, "", tc.headers)

					if w.Code != http.StatusOK || g.alpha.count() != 1 {
						t.Fatalf("status %d after %d calls of alpha, want 200 after 1: %s", w.Code, g.alpha.count(), w.Body)
					}
					if got := mirrorCopies(t, g, rule.copies); got != rule.copies {
						t.Errorf("the mirror target got %d copies, want %d", got, rule.copies)
					}
					if refused := strings.Contains(logs.String(), "reason=org_policy"); refused != (rule.copies == 0) {
						t.Errorf("logged an org_policy refusal: %t, want %t", refused, rule.copies == 0)
					}
				})
			}
		})
	}
}

// The copy of a request billed to credits goes out on a provider key, so the
// provider's own attestation decides, and the request stays billed as it was.
func TestMirrorCopyIsJudgedAsACallOnAProviderKey(t *testing.T) {
	for _, attested := range []bool{true, false} {
		rc := models.AcquireRequestContext()
		rc.Metadata["billing_mode"] = billingManaged
		org := &tenant.OrgConfig{
			Routing:   &tenant.RoutingConfig{DataPolicy: &tenant.DataPolicyConfig{ZDR: true}},
			Providers: map[string]*tenant.ProviderConfig{"shadow": {Enabled: true, APIKey: "fixture-own", ZDRAttested: attested}},
		}
		if refusal := (&Handlers{}).ownKeyPolicyRefusal(rc, org, "shadow", "m-shadow", nil); (refusal == nil) != attested {
			t.Errorf("attested %t: refusal %v", attested, refusal)
		}
		if got := rc.Metadata["billing_mode"]; got != billingManaged {
			t.Errorf("the request is now billed as %q", got)
		}
		rc.Release()
	}
}

// The preview block reads the environment of the request that is copied.
func TestMirrorCopyToAPreviewModelIsHeldToItsEnvironment(t *testing.T) {
	const preview = "m-shadow-preview"
	for env, copies := range map[string]int{"prod": 0, "staging": 1} {
		g := newCfgSecGateway(t, &tenant.RoutingConfig{DataPolicy: &tenant.DataPolicyConfig{BlockPreviewInEnvs: []string{"prod"}}, ProviderRulesAllEndpoints: &onAllEndpoints}, nil)
		g.srv.handlers.catalog = catalog.NewStore()
		g.srv.handlers.catalog.Put(&catalog.Snapshot{ProviderID: "shadow", Models: map[string]*catalog.Model{preview: eligModel(preview, 1e-6)}})

		w := cfgSecChat(g.srv, cfgSecIntlKey, "m-primary", false, "", map[string]string{
			"x-agentcc-env":    env,
			"x-agentcc-config": `{"mirror":{"target_provider":"shadow","target_model":"` + preview + `","sample_rate":1.0}}`,
		})

		if got := mirrorCopies(t, g, copies); w.Code != http.StatusOK || got != copies {
			t.Errorf("%s: status %d and %d copies, want 200 and %d: %s", env, w.Code, got, copies, w.Body)
		}
	}
}

// A chat job in the shared store is run by the worker that claims it, which
// finds the provider again. A rule the org set after the job was queued, and
// extends to every endpoint, holds then: the job fails with the refusal, and
// the provider is not called. A rule on chat completions and Messages held when
// the job was submitted.
func TestQueuedChatJobIsHeldToTheOrgRulesWhenItRuns(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}
	for _, path := range []struct {
		name    string
		headers map[string]string
	}{
		{"routed", nil},
		{"provider_lock", map[string]string{"x-agentcc-provider-lock": orgPolicyProvider}},
	} {
		for _, rule := range []struct {
			name    string
			routing *tenant.RoutingConfig
			refused bool
		}{
			{"no_rule", nil, false},
			{"refused", denyProviders(orgPolicyProvider), true},
			{"rule_on_chat", denyProvidersOnChat(orgPolicyProvider), false},
		} {
			t.Run(path.name+"/"+rule.name, func(t *testing.T) {
				var calls atomic.Int32
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					path, model, stream := okRequestModel(r)
					if r.Method == http.MethodPost {
						calls.Add(1)
					}
					okAnswer(w, path, model, stream)
				}))
				t.Cleanup(upstream.Close)
				client, prefix := batchtest.RedisNamespace(t, addr)
				off := false
				cfg := config.DefaultConfig()
				cfg.Redis.Prefix = prefix
				// The worker claims no job until the first control-plane sync.
				cfg.ControlPlane.URL, cfg.ControlPlane.SyncOnStartup = "http://control-plane.invalid", true
				cfg.Routing.ProviderLock.Enabled = true
				cfg.Providers[orgPolicyProvider] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "fixture-operator", APIFormat: "openai", Models: []string{orgPolicyModel}, AutoDiscover: &off, Local: &off}
				cfg.Auth.Enabled = true
				cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "internal", Key: orgPolicyKey, Owner: "fixture", KeyType: "internal", Metadata: map[string]string{"org_id": orgPolicyOrg}}}
				registry, err := providers.NewRegistry(cfg)
				if err != nil {
					t.Fatal(err)
				}
				t.Cleanup(func() { registry.Close() })
				orgs := tenant.NewStore()
				orgs.Set(orgPolicyOrg, &tenant.OrgConfig{})
				keys := auth.NewKeyStore(cfg.Auth)
				srv := New(cfg, "", registry, pipeline.NewEngine(authplugin.New(keys, true)), keys, nil, nil, nil, testModelDBPtr(), orgs, nil, client)
				releaseTestServer(t, srv)
				srv.ready.Store(true)

				headers := map[string]string{"x-agentcc-async": "true"}
				for k, v := range path.headers {
					headers[k] = v
				}
				w := objCall(t, srv, http.MethodPost, "/v1/chat/completions", orgPolicyKey, chatBody(orgPolicyModel), headers)
				if w.Code != http.StatusAccepted {
					t.Fatalf("status %d, want 202: %s", w.Code, w.Body)
				}
				id, _ := mediaDecode(t, w)["job_id"].(string)
				if rule.routing != nil {
					orgs.Set(orgPolicyOrg, &tenant.OrgConfig{Routing: rule.routing})
				}
				srv.MarkInitialSyncDone()
				job := waitAsyncJob(t, srv, orgPolicyKey, id)

				if !rule.refused {
					if job["status"] != "completed" || calls.Load() != 1 {
						t.Errorf("job %v after %d calls, want it completed after 1", job, calls.Load())
					}
					return
				}
				failure, _ := job["error"].(map[string]any)
				metadata, _ := failure["Metadata"].(map[string]any)
				if job["status"] != "failed" || failure["Code"] != codeModelNotPermitted || metadata["reason"] != eligibility.CodeOrgProviderDenied {
					t.Errorf("job %v, want it failed with %s for %s", job, codeModelNotPermitted, eligibility.CodeOrgProviderDenied)
				}
				if n := calls.Load(); n != 0 {
					t.Errorf("the refused provider got %d calls", n)
				}
			})
		}
	}
}

// Each line of a batch is a chat request of the batch's key, so a line for a
// provider the org's rules refuse ends in the refusal and calls no provider.
func TestBatchLinesAreHeldToTheOrgRules(t *testing.T) {
	rig := newR7BatchRig(t, true, false)
	rig.srv.handlers.tenantStore.Set(r7BatchOrgA, &tenant.OrgConfig{
		Routing:   denyProvidersOnChat("openai"),
		Providers: map[string]*tenant.ProviderConfig{"openai": {Enabled: true, APIKey: r7BatchOrgAUpKey, Models: []string{"gpt-4o-mini"}}},
	})
	code, _, submitted, raw := rig.admin(t, http.MethodPost, "/-/batches", r7BatchBody, rig.keys.orgA)
	if code != http.StatusAccepted {
		t.Fatalf("submit: status %d body %s", code, raw)
	}
	path := fmt.Sprintf("/-/batches/%s?org_id=%s", submitted["batch_id"], r7BatchOrgA)
	var results []any
	for deadline := time.Now().Add(10 * time.Second); len(results) < 2 && time.Now().Before(deadline); time.Sleep(10 * time.Millisecond) {
		// No line is served, so the batch ends as failed.
		if _, _, batch, _ := rig.admin(t, http.MethodGet, path, "", ""); batch["status"] == "failed" {
			results, _ = batch["results"].([]any)
			break
		}
	}
	if len(results) != 2 {
		t.Fatalf("%d results, want 2: %v", len(results), results)
	}
	for _, r := range results {
		line := r.(map[string]any)
		message, _ := line["error"].(string)
		if line["status"] != "error" || !strings.Contains(message, "your organization's provider lock does not allow provider openai") {
			t.Errorf("line %v, want the org's refusal", line)
		}
	}
	if calls := rig.up.seen(); len(calls) != 0 {
		t.Errorf("the refused provider got %d calls", len(calls))
	}
}
