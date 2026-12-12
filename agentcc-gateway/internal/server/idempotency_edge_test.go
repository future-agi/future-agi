package server

import (
	"context"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

func TestIdempotencyCanonicalFingerprintAndHeaderAllowlist(t *testing.T) {
	fingerprint := func(body, mode, endpoint string) string {
		t.Helper()
		value, err := idempotencyFingerprint([]byte(body), mode, endpoint, "ws-a")
		if err != nil {
			t.Fatal(err)
		}
		return value
	}
	const body = `{"b":2,"a":9007199254740992}`
	first := fingerprint(body, "managed", "chat")
	if first != fingerprint(body, "managed", "chat") {
		t.Fatal("identical bytes changed fingerprint")
	}
	// Exact bytes: any change is a different request, including duplicate members that a generic decoder would merge.
	for _, other := range []string{
		fingerprint(`{"b":2,"a":9007199254740993}`, "managed", "chat"),
		fingerprint(" { \"a\": 9007199254740992, \"b\": 2 } ", "managed", "chat"),
		fingerprint(`{"b":2,"a":9007199254740992,"a":1}`, "managed", "chat"),
		fingerprint(body, "byok", "chat"),
		fingerprint(body, "managed", "anthropic_messages"),
	} {
		if first == other {
			t.Fatal("fingerprint lost body bytes, billing mode or dialect")
		}
	}
	// One key reused with the same body in another workspace of the org is a
	// different request (422), never a replay of the first workspace's answer.
	for _, workspace := range []string{"ws-b", ""} {
		other, err := idempotencyFingerprint([]byte(body), "managed", "chat", workspace)
		if err != nil {
			t.Fatal(err)
		}
		if other == first {
			t.Fatalf("fingerprint ignores the workspace (%q)", workspace)
		}
	}
	if _, err := idempotencyFingerprint([]byte(`{"a":`), "managed", "chat", "ws-a"); err == nil {
		t.Fatal("invalid JSON produced a fingerprint")
	}
	headers := http.Header{}
	headers.Set("Content-Type", "application/json")
	headers.Set("Set-Cookie", "private")
	headers.Set("Authorization", "private")
	headers.Set("X-Arbitrary", "private")
	headers.Set("X-Agentcc-Model-Used", "vendor/model")
	got := idempotencyResponseHeaders(headers)
	if len(got) != 2 || got.Get("Content-Type") != "application/json" || got.Get("X-Agentcc-Model-Used") != "vendor/model" {
		t.Fatal("replay persisted a header outside the allowlist")
	}
}

func TestServiceIdempotencyDuplicateHeaderAndLengthBoundaries(t *testing.T) {
	g, _ := identGateway(t, nil)
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(chatBody(identTestModel)))
	r.Header.Set("Authorization", "Bearer "+identTestBearer)
	r.Header.Set("X-Org-Id", "org-named")
	r.Header.Set("x-agentcc-billing-mode", "managed")
	r.Header.Add("Idempotency-Key", "dsx:one")
	r.Header.Add("Idempotency-Key", "dsx:two")
	w := httptest.NewRecorder()
	g.srv.internalServer.Handler.ServeHTTP(w, r)
	if w.Code != http.StatusBadRequest || !strings.Contains(w.Body.String(), "idempotency_key_required") || g.managed.calls() != 0 {
		t.Fatal("ambiguous idempotency headers were accepted")
	}
	for _, key := range []string{"x", "dsx:AZaz09_.-", strings.Repeat("x", 128)} {
		w := idemServiceCall(g, "/v1/chat/completions", chatBody(identTestModel), key, "org-named")
		if w.Code != http.StatusOK {
			t.Fatalf("valid key refused: %d %s", w.Code, w.Body.String())
		}
	}
}

type idemLostResponseWriter struct{ *httptest.ResponseRecorder }

func (w *idemLostResponseWriter) Write([]byte) (int, error) { return 0, io.ErrClosedPipe }

func TestServiceIdempotencyLostResponseStillReplays(t *testing.T) {
	g, probe := identGateway(t, nil)
	r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(chatBody(identTestModel)))
	r.Header.Set("Authorization", "Bearer "+identTestBearer)
	r.Header.Set("X-Org-Id", "org-named")
	r.Header.Set("x-agentcc-billing-mode", "managed")
	r.Header.Set("Idempotency-Key", "dsx:lost-response")
	g.srv.internalServer.Handler.ServeHTTP(&idemLostResponseWriter{httptest.NewRecorder()}, r)
	var replayFlag bool
	g.srv.handlers.hookObserver = func(hook, _ string, rc *models.RequestContext) {
		if hook == hookIdempotencyFinish {
			replayFlag = rc.Billing.IdempotentReplay
		}
	}
	w := idemServiceCall(g, "/v1/chat/completions", chatBody(identTestModel), "dsx:lost-response", "org-named")
	probe.mu.Lock()
	defer probe.mu.Unlock()
	if w.Code != http.StatusOK || w.Body.Len() == 0 || !replayFlag || g.managed.calls() != 1 || probe.calls != 1 || len(g.outbox("org-named")) != 1 {
		t.Fatal("lost response retry executed or charged again")
	}
}

func TestServiceIdempotencyRedisAcrossHandlers(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR is not set")
	}
	db := 0
	if value := os.Getenv("TEST_REDIS_DB"); value != "" {
		var err error
		db, err = strconv.Atoi(value)
		if err != nil || db < 0 {
			t.Fatal("invalid test Redis database")
		}
	}
	client, err := redisstate.NewClient(redisstate.Config{Address: addr, DB: db, Timeout: time.Second})
	if err != nil {
		t.Fatal(err)
	}
	other, err := redisstate.NewClient(redisstate.Config{Address: addr, DB: db, Timeout: time.Second})
	if err != nil {
		client.Close()
		t.Fatal(err)
	}
	prefix := fmt.Sprintf("test:service-idem:%d:", time.Now().UnixNano())
	t.Cleanup(func() {
		ctx := context.Background()
		iter := client.Redis().Scan(ctx, 0, prefix+"*", 100).Iterator()
		for iter.Next(ctx) {
			client.Redis().Del(ctx, iter.Val())
		}
		client.Close()
		other.Close()
	})
	firstGateway, _ := identGateway(t, nil)
	secondGateway, probe := identGateway(t, nil)
	firstGateway.srv.handlers.idempotencyStore = redisstate.NewRedisIdempotencyStore(client, prefix)
	secondGateway.srv.handlers.idempotencyStore = redisstate.NewRedisIdempotencyStore(other, prefix)
	for _, tc := range idemPaths() {
		key := nextInternalServiceTestKey()
		first := idemServiceCall(firstGateway, tc.path, tc.body, key, "org-named")
		second := idemServiceCall(secondGateway, tc.path, tc.body, key, "org-named")
		if first.Code != http.StatusOK || second.Code != first.Code || second.Body.String() != first.Body.String() || second.Header().Get("x-agentcc-idempotent-replay") != "true" {
			t.Fatalf("cross-handler replay failed: %d %d", first.Code, second.Code)
		}
	}
	probe.mu.Lock()
	defer probe.mu.Unlock()
	if firstGateway.managed.calls() != 2 || secondGateway.managed.calls() != 0 || probe.calls != 0 || len(firstGateway.outbox("org-named")) != 2 || len(secondGateway.outbox("org-named")) != 0 || secondGateway.account(t, "org-named").SpentMicros != 0 {
		t.Fatal("shared Redis replay executed, held or settled on the second node")
	}
}
