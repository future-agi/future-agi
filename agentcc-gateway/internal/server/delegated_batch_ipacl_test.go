package server

// The delegated batch routes (GET /-/batches/{id}, POST
// /-/batches/{id}/cancel, GET /-/batches, POST /-/batches) and the admin
// bearer's GET /-/batches apply the gateway's ip_acl, as the batch routes
// did before delegation, and a delegated call also its principal org's
// ip_acl. A refused source learns no batch id or result and cancels nothing;
// an allowed source is answered as before.
import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The address httptest gives every request, and one no rule allows.
const (
	ipaclAllowedSource = "192.0.2.1"
	ipaclDeniedSource  = "192.0.2.99"
)

// newIPACLBatchRig is newRunning733Rig on a gateway with the given ip_acl:
// one batch per org that stays processing until cleanup, submitted from
// ipaclAllowedSource.
func newIPACLBatchRig(t *testing.T, global config.IPACLConfig) *running733Rig {
	t.Helper()
	srv := newDelegated733Server(t, func(cfg *config.Config) { cfg.IPACL = global })
	srv.delegated = auth.NewEnvelopeVerifier(delegated733Secret, time.Now().Add(-10*time.Minute))
	srv.TenantStore.Set(list733OrgB, &tenant.OrgConfig{Providers: map[string]*tenant.ProviderConfig{
		"openai": {Enabled: true, APIKey: "test-only-org-b-provider", Models: []string{"gpt-4o-mini"}},
	}})
	srv.keyStore.SyncDelegations(&auth.DelegationSnapshot{Complete: true, Members: []auth.DelegatedMember{
		{Org: delegated733Org, User: delegated733User, Workspace: "-"},
		{Org: list733OrgB, User: list733UserB, Workspace: "-"},
	}}, time.Now())
	release := make(chan struct{})
	var once sync.Once
	p := batch.NewProcessor(func(ctx context.Context, _ *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		select {
		case <-release:
		case <-ctx.Done():
		}
		return &models.ChatCompletionResponse{}, nil, nil
	}, batch.WithKeyStore(srv.keyStore, true))
	srv.batchProcessor = p
	t.Cleanup(p.Stop)
	t.Cleanup(func() { once.Do(func() { close(release) }) })
	rig := &running733Rig{srv: srv}
	rig.a = rig.submit(t, delegated733Org, delegated733User)
	rig.b = rig.submit(t, list733OrgB, list733UserB)
	return rig
}

// ipaclBatchCall sends method path with body from source, signed for org's
// person when org is set, with the admin bearer when bearer is set.
func ipaclBatchCall(srv *Server, method, path, body, source, org, user, bearer string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	r.RemoteAddr = source + ":1234"
	if body != "" {
		r.Header.Set("Content-Type", "application/json")
	}
	if org != "" {
		env, grant, _ := signedAs733(method, path, body, "batch", org, user, delegated733Secret, time.Now().Unix())
		r.Header.Set(auth.EnvelopeHeader, env)
		r.Header.Set(auth.GrantHeader, grant)
	}
	if bearer != "" {
		r.Header.Set("Authorization", "Bearer "+bearer)
	}
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

// ipaclSignedCall sends method path from source with the given envelope and
// grant, and no body.
func ipaclSignedCall(srv *Server, method, path, source, env, grant string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(method, path, nil)
	r.RemoteAddr = source + ":1234"
	r.Header.Set(auth.EnvelopeHeader, env)
	r.Header.Set(auth.GrantHeader, grant)
	w := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(w, r)
	return w
}

// ipaclRoute is one batch route a caller reaches: a delegated call as org's
// person, or the admin bearer's listing when admin is set.
type ipaclRoute struct {
	name, method, path, body string
	admin                    bool
}

func ipaclRoutes(id string) []ipaclRoute {
	return []ipaclRoute{
		{name: "delegated get", method: http.MethodGet, path: getPath733(id)},
		{name: "delegated cancel", method: http.MethodPost, path: cancelPath733(id)},
		{name: "delegated list", method: http.MethodGet, path: "/-/batches"},
		{name: "delegated submit", method: http.MethodPost, path: "/-/batches", body: list733BatchBody},
		{name: "admin-bearer list", method: http.MethodGet, path: "/-/batches", admin: true},
	}
}

func (rt ipaclRoute) call(srv *Server, source, org, user string) *httptest.ResponseRecorder {
	if rt.admin {
		return ipaclBatchCall(srv, rt.method, rt.path, rt.body, source, "", "", delegated733Secret)
	}
	return ipaclBatchCall(srv, rt.method, rt.path, rt.body, source, org, user, "")
}

// ipaclRefused fails unless w is a 403 naming none of ids and carrying no
// batch id or results.
func ipaclRefused(t *testing.T, name string, w *httptest.ResponseRecorder, ids ...string) {
	t.Helper()
	if w.Code != http.StatusForbidden {
		t.Errorf("%s: %d %s, want 403", name, w.Code, w.Body.String())
		return
	}
	for _, leak := range append([]string{"batch_id", "results", "batches", "batch-"}, ids...) {
		if strings.Contains(w.Body.String(), leak) {
			t.Errorf("%s: refusal leaks %q: %s", name, leak, w.Body.String())
		}
	}
}

func ipaclBatchCount(t *testing.T, srv *Server) int {
	t.Helper()
	rows, err := srv.batchProcessor.ClusterInventory()
	if err != nil {
		t.Fatal(err)
	}
	return len(rows)
}

// A source the gateway's ip_acl refuses gets 403 on every batch route, with a
// valid envelope or the admin bearer, learns no batch, submits nothing and
// cancels nothing; an allowed source on the same gateway is answered as before.
func TestDelegatedBatchRoutesRefuseGloballyDeniedSource(t *testing.T) {
	for _, global := range []struct {
		name string
		acl  config.IPACLConfig
	}{
		{"outside the allow list", config.IPACLConfig{Enabled: true, Allow: []string{ipaclAllowedSource}}},
		{"on the deny list", config.IPACLConfig{Enabled: true, Deny: []string{ipaclDeniedSource}}},
	} {
		t.Run(global.name, func(t *testing.T) {
			rig := newIPACLBatchRig(t, global.acl)
			before := ipaclBatchCount(t, rig.srv)
			for _, rt := range ipaclRoutes(rig.a) {
				w := rt.call(rig.srv, ipaclDeniedSource, delegated733Org, delegated733User)
				ipaclRefused(t, rt.name+" from a denied source", w, rig.a, rig.b)
			}
			if got := rig.status(t, rig.a); got != "processing" {
				t.Errorf("a refused cancel changed the batch: status %q", got)
			}
			if got := ipaclBatchCount(t, rig.srv); got != before {
				t.Errorf("a refused submit stored a batch: %d batches, want %d", got, before)
			}
			// The source is refused before the envelope is read: a forged
			// envelope gets the same 403, and a refused envelope's nonce is
			// still unspent for the same call from an allowed source.
			forged := func(method, path string) *httptest.ResponseRecorder {
				env, grant, _ := signedAs733(method, path, "", "batch", delegated733Org, delegated733User, forged733Secret, time.Now().Unix())
				return ipaclSignedCall(rig.srv, method, path, ipaclDeniedSource, env, grant)
			}
			ipaclRefused(t, "forged get from a denied source", forged(http.MethodGet, getPath733(rig.a)), rig.a, rig.b)
			ipaclRefused(t, "forged cancel from a denied source", forged(http.MethodPost, cancelPath733(rig.a)), rig.a, rig.b)
			ipaclRefused(t, "forged list from a denied source", forged(http.MethodGet, "/-/batches"), rig.a, rig.b)
			env, grant, _ := signedAs733(http.MethodGet, getPath733(rig.a), "", "batch", delegated733Org, delegated733User, delegated733Secret, time.Now().Unix())
			ipaclRefused(t, "get from a denied source", ipaclSignedCall(rig.srv, http.MethodGet, getPath733(rig.a), ipaclDeniedSource, env, grant), rig.a, rig.b)
			if w := ipaclSignedCall(rig.srv, http.MethodGet, getPath733(rig.a), ipaclAllowedSource, env, grant); w.Code != http.StatusOK {
				t.Errorf("the refused envelope from an allowed source: %d %s, want 200", w.Code, w.Body.String())
			}
			ipaclServeAllowedSource(t, rig)
		})
	}
}

// ipaclServeAllowedSource checks that every batch route answers a source the
// rules allow as before, cancelling rig.a last.
func ipaclServeAllowedSource(t *testing.T, rig *running733Rig) {
	t.Helper()
	want := map[string]int{
		"delegated get":     http.StatusOK,
		"delegated cancel":  http.StatusOK,
		"delegated list":    http.StatusOK,
		"delegated submit":  http.StatusAccepted,
		"admin-bearer list": http.StatusOK,
	}
	for _, rt := range ipaclRoutes(rig.a) {
		w := rt.call(rig.srv, ipaclAllowedSource, delegated733Org, delegated733User)
		if w.Code != want[rt.name] {
			t.Errorf("%s from an allowed source: %d %s, want %d", rt.name, w.Code, w.Body.String(), want[rt.name])
			continue
		}
		switch rt.name {
		case "delegated get", "delegated cancel":
			var out map[string]any
			if err := json.Unmarshal(w.Body.Bytes(), &out); err != nil || out["batch_id"] != rig.a || out["org_id"] != delegated733Org {
				t.Errorf("%s: %s", rt.name, w.Body.String())
			}
		case "delegated list":
			if !strings.Contains(w.Body.String(), rig.a) || strings.Contains(w.Body.String(), rig.b) {
				t.Errorf("%s: %s, want org A's batches only", rt.name, w.Body.String())
			}
		case "admin-bearer list":
			if !strings.Contains(w.Body.String(), rig.a) || !strings.Contains(w.Body.String(), rig.b) {
				t.Errorf("%s: %s, want every batch", rt.name, w.Body.String())
			}
		}
	}
	if got := rig.status(t, rig.a); got != "cancelled" {
		t.Errorf("an allowed cancel: status %q, want cancelled", got)
	}
}

// Where the gateway's ip_acl allows the source but the principal org's ip_acl
// refuses it, the org's delegated calls get 403 and cancel nothing; another
// org's person from the same source, and the org's person from a source its
// rule allows, are answered as before.
func TestDelegatedBatchRoutesRefuseOrgDeniedSource(t *testing.T) {
	for _, org := range []struct {
		name string
		acl  *tenant.IPACLConfig
	}{
		{"on the org's deny list", &tenant.IPACLConfig{Enabled: true, Deny: []string{ipaclDeniedSource}}},
		{"outside the org's allow list", &tenant.IPACLConfig{Enabled: true, Allow: []string{ipaclAllowedSource}}},
	} {
		t.Run(org.name, func(t *testing.T) {
			rig := newIPACLBatchRig(t, config.IPACLConfig{Enabled: true, Allow: []string{"192.0.2.0/24"}})
			rig.srv.TenantStore.Set(delegated733Org, &tenant.OrgConfig{IPACL: org.acl, Providers: map[string]*tenant.ProviderConfig{
				"openai": {Enabled: true, APIKey: "test-only-org-provider", Models: []string{"gpt-4o-mini"}},
			}})
			before := ipaclBatchCount(t, rig.srv)
			for _, rt := range ipaclRoutes(rig.a) {
				if rt.admin {
					continue
				}
				w := rt.call(rig.srv, ipaclDeniedSource, delegated733Org, delegated733User)
				ipaclRefused(t, rt.name+" from a source the org denies", w, rig.a, rig.b)
			}
			if got := rig.status(t, rig.a); got != "processing" {
				t.Errorf("a refused cancel changed the batch: status %q", got)
			}
			if got := ipaclBatchCount(t, rig.srv); got != before {
				t.Errorf("a refused submit stored a batch: %d batches, want %d", got, before)
			}
			// Org B has no rule: the same source reads its own batch.
			if w := ipaclBatchCall(rig.srv, http.MethodGet, getPath733(rig.b), "", ipaclDeniedSource, list733OrgB, list733UserB, ""); w.Code != http.StatusOK {
				t.Errorf("another org's get from that source: %d %s, want 200", w.Code, w.Body.String())
			}
			// The admin bearer's listing has no principal org: the global rule decides.
			if w := ipaclBatchCall(rig.srv, http.MethodGet, "/-/batches", "", ipaclDeniedSource, "", "", delegated733Secret); w.Code != http.StatusOK {
				t.Errorf("admin-bearer list from that source: %d %s, want 200", w.Code, w.Body.String())
			}
			// The org's own allowed source is answered as before.
			if w := ipaclBatchCall(rig.srv, http.MethodGet, getPath733(rig.a), "", ipaclAllowedSource, delegated733Org, delegated733User, ""); w.Code != http.StatusOK {
				t.Errorf("org get from its allowed source: %d %s, want 200", w.Code, w.Body.String())
			}
		})
	}
}
