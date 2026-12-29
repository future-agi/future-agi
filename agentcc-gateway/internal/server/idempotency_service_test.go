package server

import (
	"bytes"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// Existing service-auth fixtures now supply a fresh key unless testing reuse.
func nextInternalServiceTestKey() string { return "dsx:" + middleware.NewID() }

func idemServiceCall(g *managedTestGateway, path, body, key, org string) *httptest.ResponseRecorder {
	r := httptest.NewRequest(http.MethodPost, path, strings.NewReader(body))
	r.Header.Set("Authorization", "Bearer "+identTestBearer)
	r.Header.Set("X-Org-Id", org)
	r.Header.Set("x-agentcc-billing-mode", "managed")
	r.Header.Set("Content-Type", "application/json")
	if key != "" {
		r.Header.Set("Idempotency-Key", key)
	}
	w := httptest.NewRecorder()
	g.srv.internalServer.Handler.ServeHTTP(w, r)
	return w
}

func idemPaths() []struct{ path, body string } {
	return []struct{ path, body string }{
		{"/v1/chat/completions", chatBody(identTestModel)},
		{"/v1/messages", managedMessagesBody(identTestModel, false, "")},
	}
}

func TestServiceIdempotencyReplayDoesNotExecuteHoldOrSettle(t *testing.T) {
	for _, tc := range idemPaths() {
		t.Run(tc.path, func(t *testing.T) {
			g, probe := identGateway(t, nil)
			first := idemServiceCall(g, tc.path, tc.body, "dsx:replay", "org-named")
			if first.Code != http.StatusOK {
				t.Fatalf("first response: %d %s", first.Code, first.Body.String())
			}
			account := g.account(t, "org-named")
			// FA retries resend the identical bytes; the fingerprint binds exact bytes.
			second := idemServiceCall(g, tc.path, tc.body, "dsx:replay", "org-named")
			if second.Code != first.Code || !bytes.Equal(first.Body.Bytes(), second.Body.Bytes()) || second.Header().Get("x-agentcc-idempotent-replay") != "true" {
				t.Fatalf("not an exact replay: %d %s", second.Code, second.Body.String())
			}
			for _, name := range []string{"Content-Type", "x-agentcc-request-id", "x-agentcc-charge", "x-agentcc-charge-known", "x-agentcc-billing-mode"} {
				if first.Header().Get(name) != second.Header().Get(name) {
					t.Errorf("replay changed %s", name)
				}
			}
			probe.mu.Lock()
			calls := probe.calls
			probe.mu.Unlock()
			if g.managed.calls() != 1 || calls != 1 || len(g.outbox("org-named")) != 1 || g.account(t, "org-named").SpentMicros != account.SpentMicros || g.account(t, "org-named").HeldMicros != 0 {
				t.Fatal("replay executed, held or settled again")
			}
			if g.outbox("org-named")[0]["idempotency_key"] != "dsx:replay" {
				t.Fatal("settlement omitted validated idempotency_key")
			}
			// The same key with any byte change (here only whitespace) is a different request: 422, nothing runs.
			changed := idemServiceCall(g, tc.path, " \n"+tc.body+"\n", "dsx:replay", "org-named")
			if changed.Code != http.StatusUnprocessableEntity || !strings.Contains(changed.Body.String(), "idempotency_key_reused") || g.managed.calls() != 1 {
				t.Fatalf("changed bytes under the same key: %d %s", changed.Code, changed.Body.String())
			}
		})
	}
}

func TestServiceIdempotencyConcurrentClaimAndBodyConflict(t *testing.T) {
	g, probe := identGateway(t, nil)
	entered, release := make(chan struct{}), make(chan struct{}, 1)
	defer close(release)
	respond := upstreamStream(func(w http.ResponseWriter, r *http.Request, model string) {
		close(entered)
		select {
		case <-release:
		case <-r.Context().Done():
			return
		}
		fmt.Fprintf(w, `{"id":"one","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":1,"completion_tokens":1,"total_tokens":2,"cost":0.007}}`, model)
	})
	g.managed.responseWith.Store(&respond)
	first := make(chan *httptest.ResponseRecorder, 1)
	go func() {
		first <- idemServiceCall(g, "/v1/chat/completions", chatBody(identTestModel), "dsx:concurrent", "org-named")
	}()
	select {
	case <-entered:
	case <-time.After(5 * time.Second):
		t.Fatal("first call did not dispatch")
	}
	second := idemServiceCall(g, "/v1/chat/completions", chatBody(identTestModel), "dsx:concurrent", "org-named")
	if second.Code != http.StatusConflict || second.Header().Get("Retry-After") != "1" || !strings.Contains(second.Body.String(), "idempotency_in_progress") {
		t.Fatalf("duplicate was not refused: %d %s", second.Code, second.Body.String())
	}
	changed := strings.Replace(chatBody(identTestModel), `"hi"`, `"different"`, 1)
	conflict := idemServiceCall(g, "/v1/chat/completions", changed, "dsx:concurrent", "org-named")
	if conflict.Code != http.StatusUnprocessableEntity || !strings.Contains(conflict.Body.String(), "idempotency_key_reused") {
		t.Fatalf("different body returned %d %s", conflict.Code, conflict.Body.String())
	}
	// Let the first complete without closing release twice in failure cleanup.
	release <- struct{}{}
	select {
	case w := <-first:
		if w.Code != http.StatusOK {
			t.Fatalf("first call failed: %d %s", w.Code, w.Body.String())
		}
	case <-time.After(5 * time.Second):
		t.Fatal("first call did not finish")
	}
	probe.mu.Lock()
	calls := probe.calls
	probe.mu.Unlock()
	if g.managed.calls() != 1 || calls != 1 || len(g.outbox("org-named")) != 1 {
		t.Fatal("concurrent calls duplicated execution or settlement")
	}
	conflict = idemServiceCall(g, "/v1/chat/completions", changed, "dsx:concurrent", "org-named")
	if conflict.Code != http.StatusUnprocessableEntity {
		t.Fatal("finished key accepted a different body")
	}
}

func TestServiceIdempotencyPreDispatchReleaseAndUpstreamErrorReplay(t *testing.T) {
	for _, tc := range idemPaths() {
		t.Run(tc.path, func(t *testing.T) {
			g, _ := identGateway(t, nil)
			g.ledger.SetMicros("org-named", 0)
			refused := idemServiceCall(g, tc.path, tc.body, "dsx:retry", "org-named")
			if refused.Code != http.StatusPaymentRequired || refused.Header().Get(models.HeaderDispatched) != "false" {
				t.Fatalf("not a pre-dispatch refusal: %d %s", refused.Code, refused.Body.String())
			}
			g.ledger.SetMicros("org-named", 10_000_000)
			accepted := idemServiceCall(g, tc.path, tc.body, "dsx:retry", "org-named")
			if accepted.Code != http.StatusOK || g.managed.calls() != 1 {
				t.Fatalf("claim was not released: %d %s", accepted.Code, accepted.Body.String())
			}
			g.managed.status.Store(http.StatusBadRequest)
			failed := idemServiceCall(g, tc.path, tc.body, "dsx:upstream-error", "org-named")
			calls, settlements := g.managed.calls(), len(g.outbox("org-named"))
			if failed.Code < 400 || failed.Header().Get(models.HeaderDispatched) == "false" {
				t.Fatal("fixture did not produce a dispatched failure")
			}
			replay := idemServiceCall(g, tc.path, tc.body, "dsx:upstream-error", "org-named")
			if replay.Code != failed.Code || replay.Body.String() != failed.Body.String() || replay.Header().Get(models.HeaderDispatched) == "false" || replay.Header().Get("x-agentcc-idempotent-replay") != "true" || g.managed.calls() != calls || len(g.outbox("org-named")) != settlements {
				t.Fatal("dispatched failure was re-executed or lost its outcome")
			}
			// The repeat of a call that got no answer says what the first answer said of
			// its charge, not that this request is free.
			drop := upstreamStream(noAnswer)
			g.managed.status.Store(0)
			g.managed.responseWith.Store(&drop)
			before := g.account(t, "org-named").SpentMicros
			lost := idemServiceCall(g, tc.path, tc.body, "dsx:no-answer", "org-named")
			spent := g.account(t, "org-named").SpentMicros
			again := idemServiceCall(g, tc.path, tc.body, "dsx:no-answer", "org-named")
			if spent == before || again.Header().Get("x-agentcc-idempotent-replay") != "true" || g.account(t, "org-named").SpentMicros != spent {
				t.Fatalf("spent %d, then %d, then %d; the repeat is %v", before, spent, g.account(t, "org-named").SpentMicros, again.Header())
			}
			for _, name := range []string{"x-agentcc-charge", "x-agentcc-charge-known", "x-agentcc-charge-billable", "x-agentcc-cost-source"} {
				if lost.Header().Get(name) != again.Header().Get(name) || lost.Header().Get(name) == "" {
					t.Errorf("%s: %q, and for the repeat %q", name, lost.Header().Get(name), again.Header().Get(name))
				}
			}
		})
	}
}

func TestServiceIdempotencyValidationAndOrdinaryRequests(t *testing.T) {
	g, _ := identGateway(t, nil)
	for _, tc := range idemPaths() {
		for _, key := range []string{"", " ", "bad/key", "bad,key", "bad\tkey", "nonascii-é", strings.Repeat("x", 129)} {
			w := idemServiceCall(g, tc.path, tc.body, key, "org-named")
			if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "idempotency_key_required") {
				t.Fatalf("invalid key accepted: status %d", w.Code)
			}
		}
	}
	if g.managed.calls() != 0 || len(g.outbox("org-named")) != 0 {
		t.Fatal("invalid key caused side effects")
	}
	for _, key := range []string{"", "not/a/valid/key", "dsx:ordinary", "dsx:ordinary"} {
		w := g.chat(t, chatBody(identTestModel), map[string]string{"Idempotency-Key": key})
		if w.Code != http.StatusOK || w.Header().Get("x-agentcc-idempotent-replay") != "" {
			t.Fatal("ordinary request behavior changed")
		}
	}
	if g.managed.calls() != 4 || len(g.outbox("org-m")) != 4 {
		t.Fatal("ordinary requests were deduplicated")
	}
	for _, row := range g.outbox("org-m") {
		if _, exists := row["idempotency_key"]; exists {
			t.Fatal("ordinary settlement acquired a service-only field")
		}
	}
}

func TestServiceIdempotencyStreamTombstoneAndOrgIsolation(t *testing.T) {
	for _, tc := range idemPaths() {
		t.Run(tc.path, func(t *testing.T) {
			g, _ := identGateway(t, nil)
			body := strings.TrimSuffix(tc.body, "}") + `,"stream":true}`
			first := idemServiceCall(g, tc.path, body, "dsx:stream", "org-named")
			if first.Code != http.StatusOK || !first.Flushed {
				t.Fatalf("stream did not start: %d %s", first.Code, first.Body.String())
			}
			spent := g.account(t, "org-named").SpentMicros
			replay := idemServiceCall(g, tc.path, body, "dsx:stream", "org-named")
			if replay.Code != http.StatusConflict || !strings.Contains(replay.Body.String(), "idempotency_stream_not_replayable") || g.managed.calls() != 1 || g.account(t, "org-named").SpentMicros != spent || len(g.outbox("org-named")) != 1 {
				t.Fatal("finished stream was re-executed")
			}
			// The original stream dispatched and was charged: the replay refusal must
			// not read as a free refusal before dispatch.
			if h := replay.Header(); h.Get("x-agentcc-charge-known") != "false" || h.Get("x-agentcc-charge") != "" ||
				h.Get("x-agentcc-charge-billable") != "true" || h.Get(models.HeaderDispatched) == "false" || h.Get("x-agentcc-idempotent-replay") != "true" {
				t.Fatalf("stream tombstone replay misreports charge or dispatch: known=%q charge=%q billable=%q dispatched=%q",
					h.Get("x-agentcc-charge-known"), h.Get("x-agentcc-charge"), h.Get("x-agentcc-charge-billable"), h.Get(models.HeaderDispatched))
			}
			other := idemServiceCall(g, tc.path, body, "dsx:stream", "org-m")
			if other.Code != http.StatusOK || g.managed.calls() != 2 || len(g.outbox("org-m")) != 1 {
				t.Fatal("different org collided with the first org")
			}
		})
	}
}

func TestServiceIdempotencyTTLAndUnavailableStore(t *testing.T) {
	g, _ := identGateway(t, nil)
	now := time.Now()
	g.srv.handlers.idempotencyStore = redisstate.NewMemoryIdempotencyStore(8, func() time.Time { return now })
	body := chatBody(identTestModel)
	first := idemServiceCall(g, "/v1/chat/completions", body, "dsx:ttl", "org-named")
	now = now.Add(24 * time.Hour)
	second := idemServiceCall(g, "/v1/chat/completions", body, "dsx:ttl", "org-named")
	if first.Code != http.StatusOK || second.Code != http.StatusOK || g.managed.calls() != 2 {
		t.Fatal("24-hour expiry did not allow a new execution")
	}
	g.srv.handlers.idempotencyStore = redisstate.NewRedisIdempotencyStore(nil, "test:unavailable:")
	blocked := idemServiceCall(g, "/v1/chat/completions", body, "dsx:fail-closed", "org-named")
	if blocked.Code != http.StatusServiceUnavailable || g.managed.calls() != 2 {
		t.Fatal("unavailable shared store fell back to unsafe execution")
	}
}
