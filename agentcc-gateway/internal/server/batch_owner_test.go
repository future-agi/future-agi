package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

const (
	batchOwnerOrgA = "11111111-1111-4111-8111-111111111111"
	batchOwnerOrgB = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
)

type batchRouteCaller struct {
	s                  *Server
	token, addr, owner string
}

func newBatchRouteCaller(t *testing.T) batchRouteCaller {
	t.Helper()
	return newBatchRouteReplica(t, nil)
}

func newBatchRouteReplica(t *testing.T, store batch.ReplicatedStore) batchRouteCaller {
	t.Helper()
	s := asyncNetworkTestServer(t, config.IPACLConfig{Enabled: true, Allow: []string{"192.0.2.10"}}, nil, nil, false)
	// Hold items in flight so a refused cancel and a successful one can be
	// distinguished without racing a completed batch.
	release := make(chan struct{})
	s.batchProcessor.Stop()
	handler := func(ctx context.Context, _ *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		select {
		case <-release:
			return &models.ChatCompletionResponse{}, nil, nil
		case <-ctx.Done():
			return nil, nil, ctx.Err()
		}
	}
	if store == nil {
		s.batchProcessor = batch.NewProcessor(handler, batch.WithKeyStore(s.keyStore, true))
	} else {
		s.batchProcessor = batch.NewSharedProcessor(handler, store, batch.WithKeyStore(s.keyStore, true))
	}
	if len(s.cfg.Admin.Token) < 32 {
		s.cfg.Admin.Token = delegated733Secret
	}
	s.delegated = auth.NewEnvelopeVerifier(s.cfg.Admin.Token, time.Now().Add(-time.Minute))
	s.keyStore.SyncDelegations(&auth.DelegationSnapshot{Complete: true, Members: []auth.DelegatedMember{
		{Org: batchOwnerOrgA, User: delegated733User, Workspace: "-"},
		{Org: batchOwnerOrgB, User: delegated733User, Workspace: "-"},
	}}, time.Now())
	t.Cleanup(s.batchProcessor.Stop)
	t.Cleanup(func() { close(release) })
	return batchRouteCaller{s: s, token: s.cfg.Admin.Token, addr: "192.0.2.10:1234"}
}

func signBatchForOrg(s *Server, r *http.Request, org, body string) {
	if org == "" {
		org = batchOwnerOrgA
	}
	at := time.Now().Unix()
	id := nonce733()
	grant := wire733([]string{"fe1", "grant", "k1", "fa", "fa-eval-grant", "-", "-", fmt.Sprint(at), fmt.Sprint(at + 600), id, "batch", org, "-", delegated733User, "person", "batch:33333333-3333-4333-8333-333333333333", "eval", "-", "-"}, "test-only-fa-secret-unavailable-to-gateway")
	fields := []string{"fe1", "request", "k1", "fa", "gw-delegated", r.Method, r.URL.Path, fmt.Sprint(at), fmt.Sprint(at + 60), nonce733(), "-", org, "-", delegated733User, "grant:" + id, "-", "batch", digest733(body), digest733(grant)}
	r.Header.Del("Authorization")
	r.Header.Set(auth.EnvelopeHeader, wire733(fields, s.cfg.Admin.Token))
	r.Header.Set(auth.GrantHeader, grant)
}

func (c batchRouteCaller) call(method, path, key string) *httptest.ResponseRecorder {
	var body string
	if path == "/-/batches" && method == http.MethodPost {
		body = `{"requests":[{"model":"no-such-model"}]}`
	}
	target := path
	if path != "/-/batches" && c.owner != "" {
		target = path + "?org_id=" + c.owner
	}
	r := httptest.NewRequest(method, target, strings.NewReader(body))
	r.RemoteAddr = c.addr
	r.Header.Set("Content-Type", "application/json")
	if path == "/-/batches" && method == http.MethodPost {
		signBatchForOrg(c.s, r, c.owner, body)
	} else {
		r.Header.Set("Authorization", "Bearer "+c.token)
	}
	if key != "" {
		r.Header.Set(batchIdempotencyKeyHeader, key)
	}
	w := httptest.NewRecorder()
	c.s.httpServer.Handler.ServeHTTP(w, r)
	return w
}

func (c batchRouteCaller) submit(t *testing.T, key string) string {
	t.Helper()
	w := c.call("POST", "/-/batches", key)
	var result struct {
		ID string `json:"batch_id"`
	}
	if w.Code != http.StatusAccepted || json.Unmarshal(w.Body.Bytes(), &result) != nil || result.ID == "" {
		t.Fatalf("submit = %d %s, want 202 and a batch id", w.Code, w.Body.String())
	}
	return result.ID
}

func (c batchRouteCaller) checkAccess(t *testing.T, id string, want int) {
	t.Helper()
	for _, route := range []struct{ method, suffix, status string }{{"GET", "", "processing"}, {"POST", "/cancel", "cancelled"}} {
		w := c.call(route.method, "/-/batches/"+id+route.suffix, "")
		if w.Code != want {
			t.Fatalf("%s %s: status %d, want %d: %s", route.method, route.suffix, w.Code, want, w.Body.String())
		}
		if want == http.StatusOK {
			var result struct {
				ID     string `json:"batch_id"`
				Status string `json:"status"`
			}
			if json.Unmarshal(w.Body.Bytes(), &result) != nil || result.ID != id || result.Status != route.status {
				t.Fatalf("%s returned %s; want batch %s with status %s", route.method, w.Body.String(), id, route.status)
			}
		}
		if want == http.StatusNotFound {
			unknown := c.call(route.method, "/-/batches/batch-unknown"+route.suffix, "")
			if unknown.Code != w.Code || unknown.Body.String() != w.Body.String() {
				t.Fatal("a foreign batch must answer exactly as an unknown batch")
			}
		}
	}
}

func TestBatchRoutesCheckTheOwner(t *testing.T) {
	admin := newBatchRouteCaller(t)
	a, b := admin, admin
	a.owner, b.owner = batchOwnerOrgA, batchOwnerOrgB
	id := a.submit(t, "")
	b.checkAccess(t, id, http.StatusNotFound)
	admin.checkAccess(t, id, http.StatusNotFound)
	a.checkAccess(t, id, http.StatusOK)
}

func TestBatchRoutesDefaultToTheAuthenticatedCredential(t *testing.T) {
	a := newBatchRouteCaller(t)
	a.owner = batchOwnerOrgA
	id := a.submit(t, "")
	stored, ok := a.s.batchProcessor.Get(id)
	if !ok || stored.OrgID != batchOwnerOrgA || strings.Contains(stored.OrgID, a.token) {
		t.Fatal("a delegated submit must record the verified org, not the bearer itself")
	}
	if again := a.submit(t, ""); again == id {
		t.Fatal("two submits without an Idempotency-Key must create two batches")
	}
	keyed := a.submit(t, "order-1")
	if again := a.submit(t, "order-1"); again != keyed {
		t.Fatal("the same org's keyed retry must return its first batch")
	}
	b := a
	b.owner = batchOwnerOrgB
	b.checkAccess(t, id, http.StatusNotFound)
	if b.submit(t, "order-1") == keyed {
		t.Fatal("the same key under another org must name a different batch")
	}
	a.checkAccess(t, id, http.StatusOK)
}

func TestHeaderlessBatchAccessAcrossReplicas(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR unset")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	a := newBatchRouteReplica(t, batch.NewRedisStore(client, prefix))
	b := newBatchRouteReplica(t, batch.NewRedisStore(client, prefix))
	a.owner = batchOwnerOrgA
	b.owner = batchOwnerOrgA
	id := a.submit(t, "")

	other := b
	other.owner = batchOwnerOrgB
	other.checkAccess(t, id, http.StatusNotFound)
	b.checkAccess(t, id, http.StatusOK)
}

func TestLegacyBatchRoutesKeepAdminAndNetworkAdmission(t *testing.T) {
	admin := newBatchRouteCaller(t)
	// Seed the old in-memory Submit path, which never recorded an org/owner.
	legacy := admin.s.batchProcessor.Submit([]*models.ChatCompletionRequest{{Model: "no-such-model"}}, 1)
	if legacy.Owner != "" {
		t.Fatal("fixture must have no recorded owner")
	}
	key, deniedIP := admin, admin
	key.token = asyncNetworkKey
	deniedIP.addr = "192.0.2.11:1234"
	key.checkAccess(t, legacy.ID, http.StatusUnauthorized)
	deniedIP.checkAccess(t, legacy.ID, http.StatusForbidden)
	admin.checkAccess(t, legacy.ID, http.StatusOK)
}
