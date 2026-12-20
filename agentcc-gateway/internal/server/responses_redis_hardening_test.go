package server

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"os"
	"strconv"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
	"github.com/futureagi/agentcc-gateway/internal/responses"
)

func TestResponses_StoreFalseNeverSavedAcrossProviderFlags(t *testing.T) {
	cases := []struct {
		name     string
		id       string
		respBody string
	}{
		{
			name:     "provider omits store",
			id:       "resp-optout-omitted",
			respBody: `{"id":"resp-optout-omitted","object":"response","status":"completed","output":[]}`,
		},
		{
			name:     "provider echoes store true",
			id:       "resp-optout-true",
			respBody: `{"id":"resp-optout-true","object":"response","status":"completed","store":true,"output":[]}`,
		},
		{
			name:     "provider echoes store false",
			id:       "resp-optout-false",
			respBody: `{"id":"resp-optout-false","object":"response","status":"completed","store":false,"output":[]}`,
		},
	}

	var redisClient *redisstate.Client
	var redisPrefix string
	if addr := os.Getenv("TEST_REDIS_ADDR"); addr != "" {
		redisClient, redisPrefix = batchtest.RedisNamespace(t, addr)
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			upstream := &stubResponsesProvider{
				id:       "openai",
				host:     "api.openai.com",
				respBody: []byte(tc.respBody),
			}
			h, orgAKey, _ := newResponsesTestHandlers(t, upstream, "gpt-4o-mini")
			if redisClient != nil {
				h.h.responsesStore = responses.NewRedisStore(redisClient, redisPrefix+"resp-optout:v1:", time.Hour)
			}

			req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"gpt-4o-mini","input":"secret","store":false}`))
			req.Header.Set("Authorization", "Bearer "+orgAKey)
			rec := httptest.NewRecorder()
			h.serve(h.h.CreateResponse, rec, req)
			if rec.Code != http.StatusOK {
				t.Fatalf("create status = %d, want 200; body=%s", rec.Code, rec.Body.String())
			}

			getReq := httptest.NewRequest(http.MethodGet, "/v1/responses/"+tc.id+"?id="+tc.id, nil)
			getReq.Header.Set("Authorization", "Bearer "+orgAKey)
			getRec := httptest.NewRecorder()
			h.serve(h.h.GetResponse, getRec, getReq)
			if getRec.Code != http.StatusNotFound {
				t.Fatalf("GET after store:false returned %d, want 404", getRec.Code)
			}
		})
	}
}

func TestResponses_PersistentStoreWriteFailureSignalsNotStored(t *testing.T) {
	upstream := &stubResponsesProvider{
		id:       "openai",
		host:     "api.openai.com",
		respBody: []byte(`{"id":"resp-store-fail-1","object":"response","status":"completed","store":true,"output":[]}`),
	}
	h, orgAKey, _ := newResponsesTestHandlers(t, upstream, "gpt-4o-mini")
	// Nil client forces every Redis put to fail with *responses.StoreError.
	h.h.responsesStore = responses.NewRedisStore(nil, "test:resp-fail:", time.Hour)

	req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"gpt-4o-mini","input":"hello"}`))
	req.Header.Set("Authorization", "Bearer "+orgAKey)
	rec := httptest.NewRecorder()
	start := time.Now()
	h.serve(h.h.CreateResponse, rec, req)
	elapsed := time.Since(start)

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200; body=%s", rec.Code, rec.Body.String())
	}
	if upstream.calls != 1 {
		t.Fatalf("upstream calls = %d, want 1 (retries must target store only)", upstream.calls)
	}
	if elapsed > 2*time.Second {
		t.Fatalf("bounded store retry took too long: %v", elapsed)
	}
	if got := rec.Header().Get("X-AgentCC-Response-Stored"); got != "false" {
		t.Fatalf("X-AgentCC-Response-Stored = %q, want %q", got, "false")
	}
	var payload map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &payload); err != nil {
		t.Fatalf("invalid JSON response: %v", err)
	}
	if storeVal, ok := payload["store"].(bool); !ok || storeVal {
		t.Fatalf("payload store = %#v, want false", payload["store"])
	}
}

func TestResponses_TransientStoreWriteRetriesAndSucceeds(t *testing.T) {
	// Minimal RESP stub that fails the first 2 EVAL/EVALSHA writes and accepts the 3rd.
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()

	var evalAttempts atomic.Int32
	go func() {
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			go func(c net.Conn) {
				defer c.Close()
				r := bufio.NewReader(c)
				for {
					args, err := readRESPCommand(r)
					if err != nil {
						return
					}
					if len(args) == 0 {
						continue
					}
					cmd := strings.ToUpper(args[0])
					switch cmd {
					case "HELLO":
						_, _ = io.WriteString(c, "-ERR unknown command HELLO\r\n")
					case "CLIENT", "PING":
						_, _ = io.WriteString(c, "+OK\r\n")
					case "EVALSHA":
						_, _ = io.WriteString(c, "-NOSCRIPT No matching script\r\n")
					case "EVAL":
						if evalAttempts.Add(1) <= 2 {
							_, _ = io.WriteString(c, "-ERR transient write error\r\n")
						} else {
							_, _ = io.WriteString(c, ":1\r\n")
						}
					default:
						_, _ = io.WriteString(c, "+OK\r\n")
					}
				}
			}(conn)
		}
	}()

	client, err := redisstate.NewClient(redisstate.Config{
		Address:  ln.Addr().String(),
		Timeout:  time.Second,
		PoolSize: 2,
	})
	if err != nil {
		t.Fatalf("NewClient: %v", err)
	}
	defer client.Close()

	upstream := &stubResponsesProvider{
		id:       "openai",
		host:     "api.openai.com",
		respBody: []byte(`{"id":"resp-retry-ok","object":"response","status":"completed","store":true,"output":[]}`),
	}
	h, orgAKey, _ := newResponsesTestHandlers(t, upstream, "gpt-4o-mini")
	h.h.responsesStore = responses.NewRedisStore(client, "test:resp-retry:", time.Hour)

	req := httptest.NewRequest(http.MethodPost, "/v1/responses", bytes.NewBufferString(`{"model":"gpt-4o-mini","input":"hello"}`))
	req.Header.Set("Authorization", "Bearer "+orgAKey)
	rec := httptest.NewRecorder()
	h.serve(h.h.CreateResponse, rec, req)

	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200; body=%s", rec.Code, rec.Body.String())
	}
	if upstream.calls != 1 {
		t.Fatalf("upstream calls = %d, want 1", upstream.calls)
	}
	if evalAttempts.Load() != 3 {
		t.Fatalf("store write attempts = %d, want 3", evalAttempts.Load())
	}
	if got := rec.Header().Get("X-AgentCC-Response-Stored"); got != "" {
		t.Fatalf("unexpected X-AgentCC-Response-Stored header %q on retry success", got)
	}
	var payload map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &payload); err != nil {
		t.Fatalf("invalid JSON response: %v", err)
	}
	if storeVal, ok := payload["store"].(bool); !ok || !storeVal {
		t.Fatalf("payload store = %#v, want true after retry success", payload["store"])
	}
}

func readRESPCommand(r *bufio.Reader) ([]string, error) {
	line, err := r.ReadString('\n')
	if err != nil {
		return nil, err
	}
	line = strings.TrimRight(line, "\r\n")
	if !strings.HasPrefix(line, "*") {
		return strings.Fields(line), nil
	}
	count, err := strconv.Atoi(line[1:])
	if err != nil {
		return nil, fmt.Errorf("bad array count: %w", err)
	}
	args := make([]string, 0, count)
	for i := 0; i < count; i++ {
		sizeLine, err := r.ReadString('\n')
		if err != nil {
			return nil, err
		}
		sizeLine = strings.TrimRight(sizeLine, "\r\n")
		if !strings.HasPrefix(sizeLine, "$") {
			return nil, fmt.Errorf("expected bulk string, got %q", sizeLine)
		}
		n, err := strconv.Atoi(sizeLine[1:])
		if err != nil {
			return nil, err
		}
		buf := make([]byte, n+2)
		if _, err := io.ReadFull(r, buf); err != nil {
			return nil, err
		}
		args = append(args, string(buf[:n]))
	}
	return args, nil
}
