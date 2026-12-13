package mcp

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
)

func TestRedisSessions_StoreUnavailableReturns503(t *testing.T) {
	srv := NewServer(ServerConfig{
		SessionTTL:  time.Minute,
		RedisPrefix: "test:mcp:unavail:",
	})
	defer srv.Close()

	// Initialize fails with 503 when Redis is unavailable.
	initParams, _ := json.Marshal(InitializeParams{
		ProtocolVersion: ProtocolVersion,
		ClientInfo:      Implementation{Name: "client", Version: "1.0"},
	})
	initBody, _ := json.Marshal(Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  MethodInitialize,
		Params:  initParams,
	})
	req := httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewReader(initBody))
	req.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	srv.HandlePost(w, req)
	if w.Code != http.StatusServiceUnavailable {
		t.Fatalf("initialize status = %d, want 503; body=%s", w.Code, w.Body.String())
	}

	// Follow-up tools/list fails with 503 (never false 404).
	listBody, _ := json.Marshal(Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`2`),
		Method:  MethodToolsList,
	})
	req2 := httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewReader(listBody))
	req2.Header.Set("Content-Type", "application/json")
	req2.Header.Set("MCP-Session-Id", "sess-1")
	w2 := httptest.NewRecorder()
	srv.HandlePost(w2, req2)
	if w2.Code != http.StatusServiceUnavailable {
		t.Fatalf("tools/list status = %d, want 503; body=%s", w2.Code, w2.Body.String())
	}

	// GET SSE fails with 503 (never false 404).
	req3 := httptest.NewRequest(http.MethodGet, "/mcp", nil)
	req3.Header.Set("MCP-Session-Id", "sess-1")
	w3 := httptest.NewRecorder()
	srv.HandleSSE(w3, req3)
	if w3.Code != http.StatusServiceUnavailable {
		t.Fatalf("SSE status = %d, want 503; body=%s", w3.Code, w3.Body.String())
	}
	if !strings.Contains(w3.Body.String(), "session store unavailable, try again") {
		t.Errorf("SSE body = %q, want fixed unavailable message", w3.Body.String())
	}
}

func TestRedisSessions_CrossReplicaContinueRestartAndTTL(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}

	client, prefix := batchtest.RedisNamespace(t, addr)
	mcpPrefix := prefix + "mcp:v1:"

	replicaA := NewServer(ServerConfig{
		SessionTTL:  time.Minute,
		RedisClient: client,
		RedisPrefix: mcpPrefix,
	})
	replicaB := NewServer(ServerConfig{
		SessionTTL:  time.Minute,
		RedisClient: client,
		RedisPrefix: mcpPrefix,
	})
	defer replicaB.Close()

	// Initialize session on replica A.
	initParams, _ := json.Marshal(InitializeParams{
		ProtocolVersion: ProtocolVersion,
		ClientInfo:      Implementation{Name: "agent-client", Version: "2.0"},
	})
	initBody, _ := json.Marshal(Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  MethodInitialize,
		Params:  initParams,
	})
	wInit := httptest.NewRecorder()
	initReq := httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewReader(initBody))
	initReq.Header.Set("Content-Type", "application/json")
	replicaA.HandlePost(wInit, initReq)
	if wInit.Code != http.StatusOK {
		t.Fatalf("initialize on A: status = %d, body = %s", wInit.Code, wInit.Body.String())
	}
	sessionID := wInit.Header().Get("MCP-Session-Id")
	if sessionID == "" {
		t.Fatal("expected MCP-Session-Id header from replica A")
	}

	// Continue session on replica B via tools/list.
	listBody, _ := json.Marshal(Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`2`),
		Method:  MethodToolsList,
	})
	reqB := httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewReader(listBody))
	reqB.Header.Set("Content-Type", "application/json")
	reqB.Header.Set("MCP-Session-Id", sessionID)
	wB := httptest.NewRecorder()
	replicaB.HandlePost(wB, reqB)
	if wB.Code != http.StatusOK {
		t.Fatalf("tools/list on B: status = %d, body = %s", wB.Code, wB.Body.String())
	}
	if replicaB.SessionCount() != 1 {
		t.Fatalf("replica B SessionCount = %d, want 1", replicaB.SessionCount())
	}

	// Restart replica A -> fresh replica C continues session and opens SSE.
	replicaA.Close()
	replicaC := NewServer(ServerConfig{
		SessionTTL:  time.Minute,
		RedisClient: client,
		RedisPrefix: mcpPrefix,
	})
	defer replicaC.Close()

	reqC := httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewReader(listBody))
	reqC.Header.Set("Content-Type", "application/json")
	reqC.Header.Set("MCP-Session-Id", sessionID)
	wC := httptest.NewRecorder()
	replicaC.HandlePost(wC, reqC)
	if wC.Code != http.StatusOK {
		t.Fatalf("tools/list on C after restart: status = %d, body = %s", wC.Code, wC.Body.String())
	}

	sseCtx, sseCancel := context.WithCancel(context.Background())
	sseCancel()
	sseReq := httptest.NewRequest(http.MethodGet, "/mcp", nil).WithContext(sseCtx)
	sseReq.Header.Set("MCP-Session-Id", sessionID)
	wSSE := httptest.NewRecorder()
	replicaC.HandleSSE(wSSE, sseReq)
	if wSSE.Code != http.StatusOK {
		t.Fatalf("SSE on C after restart: status = %d, body = %s", wSSE.Code, wSSE.Body.String())
	}

	// Unknown session returns fixed-text 404.
	wMissing := httptest.NewRecorder()
	missingReq := httptest.NewRequest(http.MethodGet, "/mcp", nil)
	missingReq.Header.Set("MCP-Session-Id", "missing-session-probe")
	replicaC.HandleSSE(wMissing, missingReq)
	if wMissing.Code != http.StatusNotFound || strings.Contains(wMissing.Body.String(), "missing-session-probe") {
		t.Fatalf("missing SSE = (%d, %q), want fixed-text 404", wMissing.Code, wMissing.Body.String())
	}

	// Delete removes session on all replicas.
	replicaB.sessions.Delete(sessionID)
	reqAfter := httptest.NewRequest(http.MethodPost, "/mcp", bytes.NewReader(listBody))
	reqAfter.Header.Set("Content-Type", "application/json")
	reqAfter.Header.Set("MCP-Session-Id", sessionID)
	wAfter := httptest.NewRecorder()
	replicaC.HandlePost(wAfter, reqAfter)
	if wAfter.Code != http.StatusNotFound {
		t.Fatalf("tools/list after delete: status = %d, want 404", wAfter.Code)
	}

	// Short TTL expiry.
	shortSM := NewRedisSessionManager(client, prefix+"mcp-ttl:v1:", 40*time.Millisecond)
	defer shortSM.Close()
	expSess, err := shortSM.CreateErr(Implementation{Name: "short", Version: "1"}, ClientCapabilities{})
	if err != nil {
		t.Fatalf("CreateErr short TTL: %v", err)
	}
	time.Sleep(80 * time.Millisecond)
	if got, err := shortSM.GetErr(expSess.ID); err != nil || got != nil {
		t.Fatalf("expired GetErr = (%v, %v), want (nil, nil)", got, err)
	}
}

func TestRedisSessions_IndexBoundedAcrossTTLCyclesWithoutCount(t *testing.T) {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR not set")
	}

	client, prefix := batchtest.RedisNamespace(t, addr)
	sm := NewRedisSessionManager(client, prefix+"mcp-prune:v1:", 35*time.Millisecond)
	defer sm.Close()

	const cycles = 4
	const perCycle = 10
	for cycle := 0; cycle < cycles; cycle++ {
		for i := 0; i < perCycle; i++ {
			if _, err := sm.CreateErr(Implementation{Name: "client", Version: "1"}, ClientCapabilities{}); err != nil {
				t.Fatalf("CreateErr cycle %d/%d: %v", cycle, i, err)
			}
		}
		if cycle < cycles-1 {
			time.Sleep(60 * time.Millisecond)
		}
	}

	card, err := client.Redis().ZCard(context.Background(), sm.redis.indexKey()).Result()
	if err != nil {
		t.Fatalf("ZCard indexKey: %v", err)
	}
	if card > perCycle {
		t.Fatalf("mcp sessions index grew unbounded: ZCard=%d, want <= %d", card, perCycle)
	}
}
