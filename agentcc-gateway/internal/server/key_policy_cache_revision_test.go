package server

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// While an org's replacement config builds, its requests are served the
// revision published before it. A key that revision still puts under a
// Monitor policy bypasses the cache, so the policy observes the request,
// although the store already holds the replacement without that policy.
// Once the replacement is published the key is unselected and reuses the
// unscoped entry, as after any revocation.
func TestOrgReloadCacheBypassFollowsTheServedRevision(t *testing.T) {
	var monitored atomic.Int64
	hook := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		monitored.Add(1)
		w.Header().Set("Content-Type", "application/json")
		_ = json.NewEncoder(w).Encode(map[string]bool{"pass": true})
	}))
	defer hook.Close()

	// Builds of a check whose config has "hold" wait for release. A request
	// served the earlier revision also starts a background rebuild, which can
	// reach the same build later; it waits too until release.
	entered, release := make(chan struct{}), make(chan struct{})
	var enterOnce, releaseOnce sync.Once
	releaseBuilds := func() {
		releaseOnce.Do(func() { close(release) })
	}
	t.Cleanup(releaseBuilds)
	hold := func(next guardrails.DynamicFactory) guardrails.DynamicFactory {
		return func(name string, cfg map[string]interface{}) guardrails.Guardrail {
			if cfg["hold"] == true {
				enterOnce.Do(func() { close(entered) })
				<-release
			}
			return next(name, cfg)
		}
	}
	settings := cacheGateSettings(map[string]interface{}{"url": hook.URL})
	settings.KeyPolicies[0].Mode = "monitor"
	f := newCacheGateFixtureWith(t, settings, hold)

	// The unselected key stores the response under the unscoped namespace.
	if w := f.send("unselected", "same", ""); w.Code != http.StatusOK {
		t.Fatalf("unselected status=%d body=%s", w.Code, w.Body.String())
	}

	// The replacement drops the Monitor policy and adds an org check whose
	// build is held, so the earlier revision keeps serving.
	replaced := make(chan struct{})
	go func() {
		defer close(replaced)
		f.setOrg(&tenant.OrgConfig{Cache: &tenant.CacheConfig{Enabled: true}, Guardrails: &tenant.GuardrailConfig{Checks: map[string]*tenant.GuardrailCheck{
			"held": {Enabled: true, Action: "warn", Config: map[string]interface{}{"expression": "false", "hold": true}},
		}}})
	}()
	select {
	case <-entered:
	case <-time.After(5 * time.Second):
		t.Fatal("replacement build did not start")
	}

	during := f.send("selected", "same", "")
	t.Logf("during: status=%d cache=%q monitor=%d upstream=%d", during.Code, during.Header().Get("X-Agentcc-Cache"), monitored.Load(), f.upstream.served())
	if during.Code != http.StatusOK || during.Header().Get("X-Agentcc-Cache") != "skip_key_policy" || monitored.Load() != 1 || f.upstream.served() != 2 {
		t.Fatalf("a cache hit skipped the served revision's Monitor policy: status=%d cache=%q monitor=%d upstream=%d",
			during.Code, during.Header().Get("X-Agentcc-Cache"), monitored.Load(), f.upstream.served())
	}

	releaseBuilds()
	select {
	case <-replaced:
	case <-time.After(5 * time.Second):
		t.Fatal("replacement build did not finish")
	}
	after := f.send("selected", "same", "")
	if after.Code != http.StatusOK || after.Header().Get("X-Agentcc-Cache") != "hit_exact" || monitored.Load() != 1 {
		t.Fatalf("published replacement: status=%d cache=%q monitor=%d", after.Code, after.Header().Get("X-Agentcc-Cache"), monitored.Load())
	}
}

// A key-policy change takes effect after the org-check build fails, while the
// published org checks continue serving their prior revision.
func TestKeyPolicyChangeAppliesAfterFailedOrgBuild(t *testing.T) {
	initial := cacheGateSettings(map[string]interface{}{"expression": "request.user == 'never'"})
	f := newCacheGateFixtureWith(t, initial, func(next guardrails.DynamicFactory) guardrails.DynamicFactory {
		return func(name string, cfg map[string]interface{}) guardrails.Guardrail {
			if cfg["fail"] == true {
				panic("synthetic org build failure")
			}
			return next(name, cfg)
		}
	})
	if first := f.send("selected", "allowed", ""); first.Code != http.StatusOK {
		t.Fatalf("initial status=%d body=%s", first.Code, first.Body.String())
	}

	changed := cacheGateSettings(map[string]interface{}{"expression": "request.user == 'restricted'"})
	f.setOrg(&tenant.OrgConfig{
		Cache: &tenant.CacheConfig{Enabled: true},
		Guardrails: &tenant.GuardrailConfig{
			KeyPolicies: changed.KeyPolicies,
			Checks: map[string]*tenant.GuardrailCheck{
				"broken": {Enabled: true, Action: "warn", Config: map[string]interface{}{"fail": true}},
			},
		},
	})
	blocked := f.send("selected", "restricted", "")
	if blocked.Code != http.StatusForbidden || f.upstream.served() != 1 || f.backend.gets.Load() != 0 {
		t.Fatalf("failed-build key policy was not applied: status=%d upstream=%d cache_gets=%d body=%s", blocked.Code, f.upstream.served(), f.backend.gets.Load(), blocked.Body.String())
	}
}
