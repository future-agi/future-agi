package server

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

type batchRouteCaller struct {
	s                  *Server
	token, addr, owner string
}

func newBatchRouteCaller(t *testing.T) batchRouteCaller {
	t.Helper()
	return newBatchRouteReplica(t, nil)
}

func newBatchRouteReplica(t *testing.T, store batch.SharedStore) batchRouteCaller {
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
		s.batchProcessor = batch.NewProcessor(handler)
	} else {
		s.batchProcessor = batch.NewSharedProcessor(handler, store)
	}
	t.Cleanup(s.batchProcessor.Stop)
	t.Cleanup(func() { close(release) })
	return batchRouteCaller{s: s, token: s.cfg.Admin.Token, addr: "192.0.2.10:1234"}
}

func (c batchRouteCaller) call(method, path, key string) *httptest.ResponseRecorder {
	var body string
	if path == "/-/batches" && method == http.MethodPost {
		body = `{"requests":[{"model":"no-such-model"}]}`
	}
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	r.RemoteAddr = c.addr
	r.Header.Set("Authorization", "Bearer "+c.token)
	r.Header.Set("Content-Type", "application/json")
	if c.owner != "" {
		r.Header.Set(batchOwnerHeader, c.owner)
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
	a.owner, b.owner = "org-a", "org-b"
	id := a.submit(t, "")
	b.checkAccess(t, id, http.StatusNotFound)
	admin.checkAccess(t, id, http.StatusNotFound)
	a.checkAccess(t, id, http.StatusOK)
}

func TestBatchRoutesDefaultToTheAuthenticatedCredential(t *testing.T) {
	a := newBatchRouteCaller(t)
	id := a.submit(t, "")
	stored, ok := a.s.batchProcessor.Get(id)
	if !ok || stored.Owner == "" || strings.Contains(stored.Owner, a.token) {
		t.Fatal("a headerless submit must record an owner, not the bearer itself")
	}
	if again := a.submit(t, ""); again == id {
		t.Fatal("two submits without an Idempotency-Key must create two batches")
	}
	keyed := a.submit(t, "order-1")
	if again := a.submit(t, "order-1"); again != keyed {
		t.Fatal("a headerless caller's keyed retry must return its first batch")
	}
	// Even an explicit header naming the printable fingerprint is not the
	// credential principal, for either access or keyed submissions.
	explicit := a
	explicit.owner = strings.TrimPrefix(stored.Owner, "\x00")
	explicit.checkAccess(t, id, http.StatusNotFound)
	if explicit.submit(t, "order-1") == keyed {
		t.Fatal("an explicit owner must not alias the credential's key scope")
	}

	// These routes admit only one admin bearer at a time. Rotate it against the
	// same store: B must be authenticated, not merely rejected with a 401.
	b := a
	b.token = "synthetic-second-admin"
	a.s.cfg.Admin.Token = b.token
	b.checkAccess(t, id, http.StatusNotFound)
	if b.submit(t, "order-1") == keyed {
		t.Fatal("the same key under another credential must name a different batch")
	}
	a.s.cfg.Admin.Token = a.token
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
	id := a.submit(t, "")

	// Authenticate a different administrator on B; a 401 wouldn't test ownership.
	other := b
	other.token = "synthetic-other-admin"
	b.s.cfg.Admin.Token = other.token
	other.checkAccess(t, id, http.StatusNotFound)
	b.s.cfg.Admin.Token = b.token
	// The foreign cancel left the batch processing. The original bearer can
	// both read and cancel it through B without sending an owner header.
	b.checkAccess(t, id, http.StatusOK)
}

func TestLegacyBatchRoutesKeepAdminAndNetworkAdmission(t *testing.T) {
	admin := newBatchRouteCaller(t)
	for _, owner := range []string{"", "org-a"} { // the old gateway ignored this header
		// Seed the old in-memory Submit path, which never recorded an owner.
		legacy := admin.s.batchProcessor.Submit([]*models.ChatCompletionRequest{{Model: "no-such-model"}}, 1)
		if legacy.Owner != "" {
			t.Fatal("fixture must have no recorded owner")
		}
		admin.owner = owner
		key, deniedIP := admin, admin
		key.token = asyncNetworkKey
		deniedIP.addr = "192.0.2.11:1234"
		key.checkAccess(t, legacy.ID, http.StatusUnauthorized)
		deniedIP.checkAccess(t, legacy.ID, http.StatusForbidden)
		admin.checkAccess(t, legacy.ID, http.StatusOK)
	}
}
