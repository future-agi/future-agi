package main

import (
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/cmd/agentcc-mockup/mock"
	"github.com/futureagi/agentcc-gateway/internal/auth"
)

// orgReadinessConfig is a gateway config whose control plane is app.
func orgReadinessConfig(provider, app string) string {
	return `server:
  host: 127.0.0.1
  port: %d
providers:
  openai:
    base_url: ` + provider + `
    api_key: fake
    api_format: openai
    models: [gpt-4o]
auth:
  enabled: true
control_plane:
  url: ` + app + `
  sync_on_startup: true
admin:
  token: ` + testAdminToken + `
`
}

// waitReady polls /readyz until it answers 200 and returns how long it took.
func (g *readinessGateway) waitReady(within time.Duration) time.Duration {
	g.t.Helper()
	start := time.Now()
	for g.get("/readyz") != http.StatusOK {
		if time.Since(start) > within {
			g.t.Fatalf("/readyz still answers 503 after %v", within)
		}
		time.Sleep(20 * time.Millisecond)
	}
	return time.Since(start)
}

// startManyOrgsApp is an app with orgs orgs, which answers the org configs in
// pages and takes perOrg to build each one, as the app does. Its first answer
// to them fails. syncedTestKey belongs to the last org, the only one with a
// provider of its own.
func startManyOrgsApp(t *testing.T, orgs int, perOrg time.Duration, pages *atomic.Int32) *httptest.Server {
	t.Helper()
	orgID := func(i int) string { return fmt.Sprintf("00000000-0000-4000-8000-%012d", i) }
	app := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Content-Type", "application/json")
		switch r.URL.Path {
		case "/agentcc/api-keys/bulk/":
			fmt.Fprintf(w, `{"status":true,"result":[{"id":"key-synced","name":"synced","key_hash":%q,"metadata":{"org_id":%q,"user_id":"user-r"}}],"snapshot":{"complete":true,"issued_ever":1},"retired":[],"config_conflicts":[]}`,
				auth.HashKey(syncedTestKey), orgID(orgs))
		case "/agentcc/org-configs/bulk/":
			if pages.Add(1) == 1 {
				w.WriteHeader(http.StatusServiceUnavailable)
				return
			}
			limit, first := orgs, 1
			if v := r.URL.Query().Get("limit"); v != "" {
				limit, _ = strconv.Atoi(v)
			}
			if after := r.URL.Query().Get("after_id"); after != "" {
				n, _ := strconv.Atoi(after[len(after)-12:])
				first = n + 1
			}
			last := min(first+limit-1, orgs)
			select {
			case <-time.After(time.Duration(last-first+1) * perOrg):
			case <-r.Context().Done():
				return
			}
			result := make(map[string]any, limit)
			for i := first; i <= last; i++ {
				result[orgID(i)] = map[string]any{"routing": map[string]any{}}
			}
			if last == orgs {
				result[orgID(orgs)] = map[string]any{"providers": map[string]any{
					"openai": map[string]any{"enabled": true, "api_key": "org-key", "models": []string{"gpt-4o"}}}}
			}
			body := map[string]any{"status": true, "result": result, "unbuilt_org_ids": []string{}}
			if last < orgs {
				body["next_after_id"] = orgID(last)
			}
			json.NewEncoder(w).Encode(body)
		default:
			fmt.Fprint(w, `{}`)
		}
	}))
	t.Cleanup(app.Close)
	return app
}

// A gateway of 5,000 orgs reports ready once every page of their configs has
// loaded, and from then on serves the key of the last org. One answer with
// all of them would take a minute at the app's pace, longer than any one
// request may.
//
// The app takes 0.2 ms for each org here. AGENTCC_TEST_ORG_BUILD_TIME=12ms
// is the app's measured pace.
func TestReadiness_WaitsForTheOrgConfigsOfManyOrgs(t *testing.T) {
	const orgs = 5000
	perOrg := 200 * time.Microsecond
	if v := os.Getenv("AGENTCC_TEST_ORG_BUILD_TIME"); v != "" {
		var err error
		if perOrg, err = time.ParseDuration(v); err != nil {
			t.Fatal(err)
		}
	}
	var pages atomic.Int32
	app := startManyOrgsApp(t, orgs, perOrg, &pages)
	g := startReadinessGateway(t, orgReadinessConfig(startChatProvider(t).URL, app.URL))

	took := g.waitReady(30*time.Second + 2*orgs*perOrg)
	if status, body := g.chatAs(syncedTestKey); status != http.StatusOK {
		t.Fatalf("/readyz answered 200 after %d org config requests, and the key of an org then got %d: %s", pages.Load(), status, body)
	}
	// The first request is refused, and a page holds 100 orgs.
	if n := pages.Load(); n < 1+orgs/100 {
		t.Errorf("the configs of %d orgs were loaded in %d requests, want pages of 100", orgs, n)
	}
	t.Logf("%d orgs at %v each: ready after %v and %d org config requests", orgs, perOrg, took.Round(10*time.Millisecond), pages.Load())
}

// A gateway whose control plane is the scenario mock gets ready once the
// scenario has registered its org configs, here none, and keeps serving a
// registered org's config.
func TestReadiness_TheMockControlPlaneGetsReady(t *testing.T) {
	fixtures, err := mock.LoadFixtures("")
	if err != nil {
		t.Fatal(err)
	}
	m := httptest.NewServer(mock.New(fixtures))
	t.Cleanup(m.Close)
	register := func(path, body string) {
		t.Helper()
		resp, err := http.Post(m.URL+path, "application/json", strings.NewReader(body))
		if err != nil {
			t.Fatal(err)
		}
		resp.Body.Close()
		if resp.StatusCode != http.StatusOK {
			t.Fatalf("POST %s = %d", path, resp.StatusCode)
		}
	}
	register("/__control-plane/keys", `{"keys":[{"id":"key-synced","key":"`+syncedTestKey+`","metadata":{"org_id":"org-r","user_id":"user-r"}}]}`)
	g := startReadinessGateway(t, orgReadinessConfig(startChatProvider(t).URL, m.URL))

	// Past the nonce epoch and with the key list loaded, it still waits.
	for deadline := time.Now().Add(30 * time.Second); ; time.Sleep(20 * time.Millisecond) {
		resp, err := http.Get(g.url + "/readyz")
		if err != nil {
			t.Fatal(err)
		}
		body, _ := io.ReadAll(resp.Body)
		resp.Body.Close()
		if resp.StatusCode == http.StatusOK {
			t.Fatal("/readyz answered 200 before the mock listed org configs")
		}
		if strings.Contains(string(body), "first org config load") {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("/readyz = %d %s, want it to name the org config load", resp.StatusCode, body)
		}
	}
	register("/__control-plane/org-configs", `{"org_configs":{"org-r":{"providers":{"openai":{"enabled":true,"api_key":"org-key","models":["gpt-4o"]}}}}}`)
	g.waitReady(45 * time.Second)
	if status, body := g.chatAs(syncedTestKey); status != http.StatusOK {
		t.Fatalf("the registered org's key got %d: %s", status, body)
	}
}
