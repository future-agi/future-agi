package mcp

import (
	"bytes"
	"encoding/json"
	"io"
	"net"
	"net/http"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp/protocol"
	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/wire"
)

func startHTTPServerWithWriteTimeout(t *testing.T, handler http.Handler, writeTimeout time.Duration) string {
	t.Helper()
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatalf("listen: %v", err)
	}
	srv := &http.Server{
		Handler:      handler,
		WriteTimeout: writeTimeout,
	}
	go func() { _ = srv.Serve(ln) }()
	t.Cleanup(func() { _ = srv.Close() })
	return "http://" + ln.Addr().String()
}

func postRawNoAccept(t *testing.T, hc *http.Client, url string, session string, msg *Message) (*http.Response, []byte) {
	t.Helper()
	body, err := json.Marshal(msg)
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	req, err := http.NewRequest(http.MethodPost, url, bytes.NewReader(body))
	if err != nil {
		t.Fatalf("new request: %v", err)
	}
	req.Header.Set("Content-Type", "application/json")
	req.Header.Del("Accept")
	if session != "" {
		req.Header.Set("MCP-Session-Id", session)
	}
	resp, err := hc.Do(req)
	if err != nil {
		t.Fatalf("POST /mcp failed (likely write-timeout ECONNRESET/EOF): %v", err)
	}
	defer resp.Body.Close()
	data, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("read response body: %v", err)
	}
	return resp, data
}

func TestNoAcceptHeaderExceedsServerWriteTimeout(t *testing.T) {
	prevGrace := mcpWriteGrace
	mcpWriteGrace = 40 * time.Millisecond
	t.Cleanup(func() { mcpWriteGrace = prevGrace })

	var callCount atomic.Int32
	f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.onCall = func(fakeRequest, func(any)) (any, *RPCError) {
			if callCount.Add(1) == 1 {
				time.Sleep(300 * time.Millisecond)
				return map[string]any{"content": []any{map[string]any{"type": "text", "text": "past-write-timeout"}}}, nil
			}
			return map[string]any{"content": []any{map[string]any{"type": "text", "text": "keepalive-second"}}}, nil
		}
	})
	s, session := gatewayWith(t, "long", f, ClientConfig{Call: CallSettings{Timeout: 600 * time.Millisecond}}, 600*time.Millisecond)
	baseURL := startHTTPServerWithWriteTimeout(t, http.HandlerFunc(s.HandlePost), 150*time.Millisecond)

	tr := &http.Transport{MaxIdleConnsPerHost: 1}
	t.Cleanup(tr.CloseIdleConnections)
	hc := &http.Client{Transport: tr}

	resp, data := postRawNoAccept(t, hc, baseURL+"/mcp", session, &Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  MethodToolsCall,
		Params:  json.RawMessage(`{"name":"long_echo","arguments":{}}`),
	})
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(data), "past-write-timeout") {
		t.Fatalf("call 1: status=%d body=%s", resp.StatusCode, data)
	}

	resp2, data2 := postRawNoAccept(t, hc, baseURL+"/mcp", session, &Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`2`),
		Method:  MethodToolsCall,
		Params:  json.RawMessage(`{"name":"long_echo","arguments":{}}`),
	})
	if resp2.StatusCode != http.StatusOK || !strings.Contains(string(data2), "keepalive-second") {
		t.Fatalf("call 2 on keep-alive: status=%d body=%s", resp2.StatusCode, data2)
	}
}

func TestNoAcceptHeaderProgressExtendsWriteDeadline(t *testing.T) {
	prevGrace := mcpWriteGrace
	mcpWriteGrace = 40 * time.Millisecond
	t.Cleanup(func() { mcpWriteGrace = prevGrace })

	f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.sse = true
		f.onCall = func(req fakeRequest, send func(any)) (any, *RPCError) {
			tok := wire.MetaOf(req.Params)[wire.MetaProgressToken]
			for i := 1; i <= 6; i++ {
				time.Sleep(65 * time.Millisecond)
				send(map[string]any{
					"jsonrpc": "2.0",
					"method":  MethodProgress,
					"params": map[string]any{
						"progressToken": tok,
						"progress":      i,
					},
				})
			}
			return map[string]any{"content": []any{map[string]any{"type": "text", "text": "progress-write-deadline-ok"}}}, nil
		}
	})
	s, session := gatewayWith(t, "prog", f, ClientConfig{Call: CallSettings{Timeout: 140 * time.Millisecond}}, 140*time.Millisecond)
	baseURL := startHTTPServerWithWriteTimeout(t, http.HandlerFunc(s.HandlePost), 150*time.Millisecond)

	hc := &http.Client{}
	resp, data := postRawNoAccept(t, hc, baseURL+"/mcp", session, &Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  MethodToolsCall,
		Params:  json.RawMessage(`{"name":"prog_echo","arguments":{},"_meta":{"progressToken":"p1"}}`),
	})
	if resp.StatusCode != http.StatusOK || !strings.Contains(string(data), "progress-write-deadline-ok") {
		t.Fatalf("status=%d body=%s", resp.StatusCode, data)
	}
}

func TestSSEResponseUnaffectedByPlainJSONWriteDeadline(t *testing.T) {
	prevGrace := mcpWriteGrace
	mcpWriteGrace = 40 * time.Millisecond
	t.Cleanup(func() { mcpWriteGrace = prevGrace })

	f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.sse = true
		f.onCall = func(req fakeRequest, send func(any)) (any, *RPCError) {
			tok := wire.MetaOf(req.Params)[wire.MetaProgressToken]
			for i := 1; i <= 4; i++ {
				time.Sleep(75 * time.Millisecond)
				send(map[string]any{
					"jsonrpc": "2.0",
					"method":  MethodProgress,
					"params": map[string]any{
						"progressToken": tok,
						"progress":      i,
					},
				})
			}
			return map[string]any{"content": []any{map[string]any{"type": "text", "text": "sse-streaming-ok"}}}, nil
		}
	})
	s, session := gatewayWith(t, "stream", f, ClientConfig{Call: CallSettings{Timeout: 200 * time.Millisecond}}, 200*time.Millisecond)
	set := protocol.Settings{StreamAfter: 30 * time.Millisecond, KeepAlive: 50 * time.Millisecond}.WithDefaults()
	s.SetProtocol(set)
	baseURL := startHTTPServerWithWriteTimeout(t, http.HandlerFunc(s.HandlePost), 150*time.Millisecond)

	payload, _ := json.Marshal(&Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  MethodToolsCall,
		Params:  json.RawMessage(`{"name":"stream_echo","arguments":{},"_meta":{"progressToken":"s1"}}`),
	})
	req, _ := http.NewRequest(http.MethodPost, baseURL+"/mcp", bytes.NewReader(payload))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/event-stream")
	req.Header.Set("MCP-Session-Id", session)
	resp, err := (&http.Client{}).Do(req)
	if err != nil {
		t.Fatalf("SSE POST failed: %v", err)
	}
	defer resp.Body.Close()
	body, err := io.ReadAll(resp.Body)
	if err != nil {
		t.Fatalf("read SSE body: %v", err)
	}
	if resp.StatusCode != http.StatusOK || !strings.Contains(resp.Header.Get("Content-Type"), "text/event-stream") || !strings.Contains(string(body), "sse-streaming-ok") {
		t.Fatalf("status=%d ct=%q body=%s", resp.StatusCode, resp.Header.Get("Content-Type"), body)
	}
}

func TestKeepAliveConnectionUnaffectedWhenServerWriteTimeoutZero(t *testing.T) {
	prevGrace := mcpWriteGrace
	mcpWriteGrace = 50 * time.Millisecond
	t.Cleanup(func() { mcpWriteGrace = prevGrace })

	f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.onCall = func(fakeRequest, func(any)) (any, *RPCError) {
			return map[string]any{"content": []any{map[string]any{"type": "text", "text": "fast-ok"}}}, nil
		}
	})
	s, session := gatewayWith(t, "ka", f, ClientConfig{Call: CallSettings{Timeout: 500 * time.Millisecond}}, 500*time.Millisecond)
	baseURL := startHTTPServerWithWriteTimeout(t, http.HandlerFunc(s.HandlePost), 0)

	tr := &http.Transport{MaxIdleConnsPerHost: 1}
	t.Cleanup(tr.CloseIdleConnections)
	hc := &http.Client{Transport: tr}

	resp1, data1 := postRawNoAccept(t, hc, baseURL+"/mcp", session, &Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`1`),
		Method:  MethodToolsCall,
		Params:  json.RawMessage(`{"name":"ka_echo","arguments":{}}`),
	})
	if resp1.StatusCode != http.StatusOK || !strings.Contains(string(data1), "fast-ok") {
		t.Fatalf("req1: status=%d body=%s", resp1.StatusCode, data1)
	}
	// Sleep longer than mcpWriteGrace (50ms) so any uncleared write deadline
	// from req1 would expire before req2 reuses the kept-alive TCP connection.
	time.Sleep(100 * time.Millisecond)

	resp2, data2 := postRawNoAccept(t, hc, baseURL+"/mcp", session, &Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`2`),
		Method:  MethodToolsList,
	})
	if resp2.StatusCode != http.StatusOK || !strings.Contains(string(data2), "ka_echo") {
		t.Fatalf("req2 on kept-alive connection failed: status=%d body=%s", resp2.StatusCode, data2)
	}
}

type writeDeadlineSpy struct {
	http.ResponseWriter
	mu        sync.Mutex
	deadlines []time.Time
}

func (w *writeDeadlineSpy) Unwrap() http.ResponseWriter { return w.ResponseWriter }

func (w *writeDeadlineSpy) SetWriteDeadline(d time.Time) error {
	w.mu.Lock()
	w.deadlines = append(w.deadlines, d)
	w.mu.Unlock()
	return http.NewResponseController(w.ResponseWriter).SetWriteDeadline(d)
}

func (w *writeDeadlineSpy) snapshot() []time.Time {
	w.mu.Lock()
	defer w.mu.Unlock()
	return append([]time.Time(nil), w.deadlines...)
}

func TestPlainJSONWriteHeaderDoesNotShrinkRemainingServerWriteTimeout(t *testing.T) {
	prevGrace := mcpWriteGrace
	mcpWriteGrace = 40 * time.Millisecond
	t.Cleanup(func() { mcpWriteGrace = prevGrace })

	f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.onCall = func(fakeRequest, func(any)) (any, *RPCError) {
			time.Sleep(20 * time.Millisecond)
			return map[string]any{"content": []any{map[string]any{"type": "text", "text": "large-json-ok"}}}, nil
		}
	})

	// Case 1: server.write_timeout=500ms, call timeout=1000ms (> write_timeout),
	// tool finishes in 20ms (~480ms still left on write_timeout). writeHeaderLocked
	// must NOT shrink the write deadline down to mcpWriteGrace (40ms).
	t.Run("preserves_remaining_write_timeout_when_extended", func(t *testing.T) {
		s, session := gatewayWith(t, "shrink", f, ClientConfig{Call: CallSettings{Timeout: time.Second}}, time.Second)
		var spy *writeDeadlineSpy
		var spyMu sync.Mutex
		handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			ws := &writeDeadlineSpy{ResponseWriter: w}
			spyMu.Lock()
			spy = ws
			spyMu.Unlock()
			s.HandlePost(ws, r)
		})
		baseURL := startHTTPServerWithWriteTimeout(t, handler, 500*time.Millisecond)
		start := time.Now()
		resp, data := postRawNoAccept(t, &http.Client{}, baseURL+"/mcp", session, &Message{
			JSONRPC: "2.0",
			ID:      json.RawMessage(`1`),
			Method:  MethodToolsCall,
			Params:  json.RawMessage(`{"name":"shrink_echo","arguments":{}}`),
		})
		if resp.StatusCode != http.StatusOK || !strings.Contains(string(data), "large-json-ok") {
			t.Fatalf("status=%d body=%s", resp.StatusCode, data)
		}
		spyMu.Lock()
		dls := spy.snapshot()
		spyMu.Unlock()
		// Expect: [extend (~+1040ms), tighten (>= start+450ms, NOT ~+60ms), clear (zero)].
		if len(dls) < 3 {
			t.Fatalf("expected extend, tighten, clear deadlines; got %v", dls)
		}
		tightened := dls[len(dls)-2]
		if tightened.IsZero() {
			t.Fatalf("expected non-zero tightened deadline before finish clear, got %v", dls)
		}
		if rem := tightened.Sub(start); rem < 400*time.Millisecond {
			t.Fatalf("writeHeaderLocked shrank write deadline to +%s (< 400ms), want remaining server.write_timeout (~500ms); all=%v", rem, dls)
		}
		if !dls[len(dls)-1].IsZero() {
			t.Fatalf("expected final clear SetWriteDeadline(zero), got %v", dls[len(dls)-1])
		}
	})

	// Case 2: server.write_timeout=500ms, call timeout=100ms (fits inside write_timeout).
	// Neither extendWriteDeadline nor writeHeaderLocked may shrink below 500ms.
	t.Run("does_not_shrink_when_call_fits_in_write_timeout", func(t *testing.T) {
		s, session := gatewayWith(t, "short", f, ClientConfig{Call: CallSettings{Timeout: 100 * time.Millisecond}}, 100*time.Millisecond)
		var spy *writeDeadlineSpy
		var spyMu sync.Mutex
		handler := http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
			ws := &writeDeadlineSpy{ResponseWriter: w}
			spyMu.Lock()
			spy = ws
			spyMu.Unlock()
			s.HandlePost(ws, r)
		})
		baseURL := startHTTPServerWithWriteTimeout(t, handler, 500*time.Millisecond)
		resp, data := postRawNoAccept(t, &http.Client{}, baseURL+"/mcp", session, &Message{
			JSONRPC: "2.0",
			ID:      json.RawMessage(`2`),
			Method:  MethodToolsCall,
			Params:  json.RawMessage(`{"name":"short_echo","arguments":{}}`),
		})
		if resp.StatusCode != http.StatusOK || !strings.Contains(string(data), "large-json-ok") {
			t.Fatalf("status=%d body=%s", resp.StatusCode, data)
		}
		spyMu.Lock()
		dls := spy.snapshot()
		spyMu.Unlock()
		if len(dls) != 0 {
			t.Fatalf("expected zero SetWriteDeadline calls when call fits in server.write_timeout, got %v", dls)
		}
	})
}
