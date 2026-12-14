package server

import (
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
)

// storedModel answers the provider's GET of assistant asst_1 and of run
// th_1/run_1 with the given status, as an object stored with model.
func storedModel(model string, status int) *aclLookup {
	fn := aclLookup(func(r *http.Request) (int, string, bool) {
		switch r.URL.Path {
		case "/v1/assistants/asst_1", "/v1/threads/th_1/runs/run_1":
			if status != http.StatusOK {
				return status, `{"error":{"message":"not found"}}`, true
			}
			return status, `{"id":"obj_1","model":"` + model + `"}`, true
		}
		return 0, "", false
	})
	return &fn
}

// asstStoredModelRequests are the Assistants requests that run on a stored
// model: runs and thread-and-runs that name none, streamed or not, and tool
// outputs that continue a run.
func asstStoredModelRequests() []aclEndpoint {
	return []aclEndpoint{
		{"runs create", "POST", "/v1/threads/th_1/runs", `{"assistant_id":"asst_1"}`, ""},
		{"runs create, streamed", "POST", "/v1/threads/th_1/runs", `{"assistant_id":"asst_1","stream":true}`, ""},
		{"thread and run", "POST", "/v1/threads/runs", `{"assistant_id":"asst_1"}`, ""},
		{"thread and run, streamed", "POST", "/v1/threads/runs", `{"assistant_id":"asst_1","stream":true}`, ""},
		{"submit tool outputs", "POST", "/v1/threads/th_1/runs/run_1/submit_tool_outputs", `{"tool_outputs":[]}`, ""},
	}
}

// TestAssistantsHoldStoredModelToTheKey: a request that names no model runs
// on the model stored on its assistant or run, which may have been chosen by
// another key or outside the gateway. A key held to some models (allowed
// models, access groups, or a license's "internal" group) is checked on that
// model before the request is sent: a model it may not use is refused, with
// no run sent upstream; one it may use is sent as it came.
func TestAssistantsHoldStoredModelToTheKey(t *testing.T) {
	keys := []struct {
		name string
		key  asstKeyOpts
	}{
		{"allowed models", asstKeyOpts{providers: []string{"openai"}, models: []string{"gpt-4o"}}},
		{"access groups", asstKeyOpts{groups: config.AccessGroupsConfig{"team": {Models: []string{"gpt-4o"}}}}},
	}
	for _, k := range keys {
		for _, e := range asstStoredModelRequests() {
			t.Run(k.name+" / "+e.name+" / denied", func(t *testing.T) {
				g := newAsstGateway(t, k.key, false)
				g.up.lookup.Store(storedModel("gpt-4o-mini", http.StatusOK))
				w := g.do(e.method, e.path, e.body, "")
				if w.Code != http.StatusForbidden || g.up.calls.Load() != 0 {
					t.Fatalf("stored gpt-4o-mini: status %d, upstream calls %d; want 403 and none: %s", w.Code, g.up.calls.Load(), w.Body)
				}
				if g.up.lookups.Load() != 1 {
					t.Fatalf("lookups = %d, want 1", g.up.lookups.Load())
				}
			})
			t.Run(k.name+" / "+e.name+" / allowed", func(t *testing.T) {
				g := newAsstGateway(t, k.key, false)
				g.up.lookup.Store(storedModel("gpt-4o", http.StatusOK))
				w := g.do(e.method, e.path, e.body, "")
				if w.Code != http.StatusOK || g.up.calls.Load() != 1 {
					t.Fatalf("stored gpt-4o: status %d, upstream calls %d; want 200 from one call: %s", w.Code, g.up.calls.Load(), w.Body)
				}
				if got := string(g.up.lastBody()); got != e.body {
					t.Errorf("upstream got %s, want the body as sent: %s", got, e.body)
				}
			})
		}
	}
}

// TestAssistantsStoredModelLookupFailsClosed: when the stored model cannot
// be read (the provider does not answer 200, or the request names no plain
// assistant id), a key held to some models is refused and no run is sent.
func TestAssistantsStoredModelLookupFailsClosed(t *testing.T) {
	key := asstKeyOpts{providers: []string{"openai"}, models: []string{"gpt-4o"}}
	for _, e := range asstStoredModelRequests() {
		t.Run(e.name+" / lookup 404", func(t *testing.T) {
			g := newAsstGateway(t, key, false)
			g.up.lookup.Store(storedModel("gpt-4o", http.StatusNotFound))
			if w := g.do(e.method, e.path, e.body, ""); w.Code != http.StatusForbidden || g.up.calls.Load() != 0 {
				t.Fatalf("status %d, upstream calls %d; want 403 and none: %s", w.Code, g.up.calls.Load(), w.Body)
			}
		})
	}
	for _, tc := range []struct {
		body string
		want int
	}{
		{`{}`, http.StatusForbidden},
		{`{"assistant_id":"../asst_1"}`, http.StatusBadRequest},
		{`{"assistant_id":"asst_1/x"}`, http.StatusBadRequest},
	} {
		t.Run("runs create "+tc.body, func(t *testing.T) {
			g := newAsstGateway(t, key, false)
			g.up.lookup.Store(storedModel("gpt-4o", http.StatusOK))
			if w := g.do("POST", "/v1/threads/th_1/runs", tc.body, ""); w.Code != tc.want || g.up.calls.Load() != 0 || g.up.lookups.Load() != 0 {
				t.Fatalf("status %d, upstream calls %d, lookups %d; want %d, none and none: %s", w.Code, g.up.calls.Load(), g.up.lookups.Load(), tc.want, w.Body)
			}
		})
	}
}

// TestAssistantsHoldLicensedStoredModelToTheInternalGroup: a request a
// license authorized is held to the "internal" group on the stored model too.
func TestAssistantsHoldLicensedStoredModelToTheInternalGroup(t *testing.T) {
	key := asstKeyOpts{groups: config.AccessGroupsConfig{"internal": {Models: []string{"gpt-4o"}}}}
	licensed := licenseAuthorizedContext(t)
	for _, e := range asstStoredModelRequests() {
		t.Run(e.name, func(t *testing.T) {
			g := newAsstGateway(t, key, false)
			g.up.lookup.Store(storedModel("gpt-4o-mini", http.StatusOK))
			if w := g.doLicensed(licensed, e.method, e.path, e.body); w.Code != http.StatusForbidden || g.up.calls.Load() != 0 {
				t.Fatalf("status %d, upstream calls %d; want 403 and none: %s", w.Code, g.up.calls.Load(), w.Body)
			}
		})
	}
}

// TestAssistantsUnrestrictedKeyRunsWithoutLookup: a key with no model list
// and no access groups runs on the stored model without a lookup, and a run
// that names its model is checked on that model, not looked up.
func TestAssistantsUnrestrictedKeyRunsWithoutLookup(t *testing.T) {
	g := newAsstGateway(t, asstKeyOpts{}, false)
	g.up.lookup.Store(storedModel("gpt-4o-mini", http.StatusOK))
	for _, e := range asstStoredModelRequests() {
		if w := g.do(e.method, e.path, e.body, ""); w.Code != http.StatusOK {
			t.Fatalf("%s: status %d, want 200: %s", e.name, w.Code, w.Body)
		}
	}
	if n := g.up.lookups.Load(); n != 0 {
		t.Fatalf("lookups = %d for a key with no model restriction, want 0", n)
	}

	restricted := newAsstGateway(t, asstKeyOpts{providers: []string{"openai"}, models: []string{"gpt-4o"}}, false)
	restricted.up.lookup.Store(storedModel("gpt-4o-mini", http.StatusOK))
	if w := restricted.do("POST", "/v1/threads/th_1/runs", `{"assistant_id":"asst_1","model":"gpt-4o"}`, ""); w.Code != http.StatusOK || restricted.up.lookups.Load() != 0 {
		t.Fatalf("run naming gpt-4o: status %d, lookups %d; want 200 and none: %s", w.Code, restricted.up.lookups.Load(), w.Body)
	}
}
