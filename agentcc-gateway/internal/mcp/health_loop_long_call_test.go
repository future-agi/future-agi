package mcp

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"sync"
	"sync/atomic"
	"syscall"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/wire"
)

// fakeBusySSEServer serves the 2024-11-05 HTTP+SSE transport and lets a test
// block pings while a tool call is running, or emit notifications/progress.
type fakeBusySSEServer struct {
	*httptest.Server
	sessions  atomic.Int32
	callBusy  atomic.Bool
	blockPing bool
	onCall    func(req Message, emit func(any)) (any, *RPCError)
}

func newFakeBusySSEServer(t *testing.T, blockPing bool, onCall func(req Message, emit func(any)) (any, *RPCError)) *fakeBusySSEServer {
	t.Helper()
	s := &fakeBusySSEServer{blockPing: blockPing, onCall: onCall}
	var (
		chMu sync.Mutex
		cur  chan []byte
	)
	send := func(msg any) {
		raw, _ := json.Marshal(msg)
		chMu.Lock()
		c := cur
		chMu.Unlock()
		if c != nil {
			select {
			case c <- raw:
			default:
			}
		}
	}
	s.Server = httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		switch r.URL.Path {
		case "/sse":
			s.sessions.Add(1)
			ch := make(chan []byte, 64)
			chMu.Lock()
			cur = ch
			chMu.Unlock()
			flusher, _ := w.(http.Flusher)
			w.Header().Set("Content-Type", "text/event-stream")
			w.WriteHeader(http.StatusOK)
			fmt.Fprintf(w, "event: endpoint\ndata: /messages\n\n")
			flusher.Flush()
			defer func() {
				chMu.Lock()
				if cur == ch {
					cur = nil
				}
				chMu.Unlock()
			}()
			for {
				select {
				case <-r.Context().Done():
					return
				case raw := <-ch:
					fmt.Fprintf(w, "event: message\ndata: %s\n\n", raw)
					flusher.Flush()
				}
			}
		case "/messages":
			var msg Message
			if err := json.NewDecoder(r.Body).Decode(&msg); err != nil {
				w.WriteHeader(http.StatusBadRequest)
				return
			}
			w.WriteHeader(http.StatusAccepted)
			if msg.IsNotification() {
				return
			}
			go func(m Message) {
				switch m.Method {
				case MethodInitialize:
					resp, _ := NewResponse(m.ID, map[string]any{
						"protocolVersion": "2024-11-05",
						"capabilities":    map[string]any{"tools": map[string]any{}},
						"serverInfo":      map[string]string{"name": "sse-fake", "version": "1"},
					})
					send(resp)
				case MethodToolsList:
					resp, _ := NewResponse(m.ID, ListToolsResult{Tools: []Tool{{Name: "work", InputSchema: json.RawMessage(`{"type":"object"}`)}}})
					send(resp)
				case MethodResourcesList:
					resp, _ := NewResponse(m.ID, ListResourcesResult{Resources: []Resource{}})
					send(resp)
				case MethodPromptsList:
					resp, _ := NewResponse(m.ID, ListPromptsResult{Prompts: []Prompt{}})
					send(resp)
				case MethodPing:
					if s.blockPing && s.callBusy.Load() {
						return // single-worker SSE server cannot answer ping while busy
					}
					resp, _ := NewResponse(m.ID, struct{}{})
					send(resp)
				case MethodToolsCall:
					s.callBusy.Store(true)
					defer s.callBusy.Store(false)
					res, rpcErr := s.onCall(m, send)
					if rpcErr != nil {
						send(NewErrorResponse(m.ID, rpcErr.Code, rpcErr.Message))
						return
					}
					resp, _ := NewResponse(m.ID, res)
					send(resp)
				}
			}(msg)
		default:
			w.WriteHeader(http.StatusNotFound)
		}
	}))
	t.Cleanup(s.Close)
	return s
}

func TestHealthLoopDoesNotKillBusyStdioServer(t *testing.T) {
	cmd, args := stdioHelperCommand("--sequential")
	c := NewClient(ClientConfig{
		ServerID:      "busy-stdio",
		TransportType: "stdio",
		Command:       cmd,
		Args:          args,
		PingInterval:  30 * time.Millisecond,
	})
	c.pingTimeout = 40 * time.Millisecond
	c.reconnectBase = 20 * time.Millisecond
	t.Cleanup(func() { _ = c.Close() })

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := c.Connect(ctx); err != nil {
		t.Fatalf("Connect: %v", err)
	}
	pidBefore := stdioPid(t, c)

	// 400ms > 3 * (PingInterval + pingTimeout) = 210ms; without in-flight
	// awareness, healthLoop kills the single-threaded stdio subprocess mid-call.
	raw, err := c.CallToolRaw(ctx, "echo", json.RawMessage(`{"text":"busy-stdio-ok","delay_ms":400}`), CallOptions{})
	if err != nil {
		t.Fatalf("long stdio call failed: %v", err)
	}
	if string(raw) == "" || !resultHas(raw, "busy-stdio-ok") {
		t.Fatalf("unexpected result: %s", raw)
	}
	if pidAfter := stdioPid(t, c); pidAfter != pidBefore {
		t.Fatalf("stdio child restarted during active call: pid %d -> %d", pidBefore, pidAfter)
	}
	if !c.Healthy() {
		t.Fatal("client marked unhealthy while executing a healthy long call")
	}
}

func TestHealthLoopDoesNotKillBusySSEServer(t *testing.T) {
	srv := newFakeBusySSEServer(t, true, func(_ Message, _ func(any)) (any, *RPCError) {
		time.Sleep(350 * time.Millisecond)
		return ToolCallResult{Content: []ContentPart{{Type: "text", Text: "busy-sse-ok"}}}, nil
	})
	c := NewClient(ClientConfig{
		ServerID:      "busy-sse",
		URL:           srv.URL + "/sse",
		TransportType: "sse",
		PingInterval:  30 * time.Millisecond,
	})
	c.pingTimeout = 40 * time.Millisecond
	c.reconnectBase = 20 * time.Millisecond
	t.Cleanup(func() { _ = c.Close() })

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := c.Connect(ctx); err != nil {
		t.Fatalf("Connect: %v", err)
	}
	raw, err := c.CallToolRaw(ctx, "work", json.RawMessage(`{}`), CallOptions{})
	if err != nil {
		t.Fatalf("long SSE call failed: %v", err)
	}
	if !resultHas(raw, "busy-sse-ok") {
		t.Fatalf("unexpected result: %s", raw)
	}
	if got := srv.sessions.Load(); got != 1 {
		t.Fatalf("SSE sessions opened = %d, want 1 (no spurious reconnect)", got)
	}
	if !c.Healthy() {
		t.Fatal("SSE client marked unhealthy during active call")
	}
}

func TestHealthLoopDoesNotKillBusyHTTPServerOnPingTimeout(t *testing.T) {
	var pingBusy atomic.Bool
	f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.onCall = func(fakeRequest, func(any)) (any, *RPCError) {
			pingBusy.Store(true)
			defer pingBusy.Store(false)
			time.Sleep(350 * time.Millisecond)
			return map[string]any{"content": []any{map[string]any{"type": "text", "text": "busy-http-ok"}}}, nil
		}
	})
	stallPing := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost && pingBusy.Load() {
			var body []byte
			buf := make([]byte, 4096)
			for {
				n, err := r.Body.Read(buf)
				body = append(body, buf[:n]...)
				if err != nil {
					break
				}
			}
			var msg Message
			if json.Unmarshal(body, &msg) == nil && msg.Method == MethodPing {
				<-r.Context().Done()
				return
			}
		}
		f.Config.Handler.ServeHTTP(w, r)
	}))
	t.Cleanup(stallPing.Close)

	c := NewClient(ClientConfig{
		ServerID:      "busy-http",
		URL:           stallPing.URL + "/mcp",
		TransportType: "http",
		PingInterval:  30 * time.Millisecond,
	})
	c.pingTimeout = 40 * time.Millisecond
	c.reconnectBase = 20 * time.Millisecond
	t.Cleanup(func() { _ = c.Close() })

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := c.Connect(ctx); err != nil {
		t.Fatalf("Connect: %v", err)
	}
	raw, err := c.CallToolRaw(ctx, "echo", nil, CallOptions{})
	if err != nil {
		t.Fatalf("long HTTP call failed: %v", err)
	}
	if !resultHas(raw, "busy-http-ok") || !c.Healthy() {
		t.Fatalf("result=%s healthy=%t, want busy-http-ok and healthy", raw, c.Healthy())
	}
}

func TestBusyStdioCrashStillTriggersImmediateReconnect(t *testing.T) {
	cmd, args := stdioHelperCommand("--sequential")
	c := NewClient(ClientConfig{
		ServerID:      "crash-stdio",
		TransportType: "stdio",
		Command:       cmd,
		Args:          args,
		PingInterval:  30 * time.Millisecond,
		StdioGrace:    200 * time.Millisecond,
	})
	c.pingTimeout = 40 * time.Millisecond
	c.reconnectBase = 20 * time.Millisecond
	t.Cleanup(func() { _ = c.Close() })

	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if err := c.Connect(ctx); err != nil {
		t.Fatalf("Connect: %v", err)
	}
	firstPID := stdioPid(t, c)

	callErr := make(chan error, 1)
	started := time.Now()
	go func() {
		_, err := c.CallToolRaw(ctx, "echo", json.RawMessage(`{"text":"never","delay_ms":4000}`), CallOptions{})
		callErr <- err
	}()
	for deadline := time.Now().Add(3 * time.Second); c.inFlight.Load() == 0; time.Sleep(5 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("in-flight call never started")
		}
	}
	time.Sleep(30 * time.Millisecond)
	if err := syscall.Kill(firstPID, syscall.SIGKILL); err != nil {
		t.Fatalf("SIGKILL child: %v", err)
	}
	err := <-callErr
	if err == nil {
		t.Fatal("call succeeded after child SIGKILL")
	}
	if elapsed := time.Since(started); elapsed > 2*time.Second {
		t.Fatalf("call took %s after child crash, want immediate failure", elapsed)
	}
	secondPID := waitReconnected(t, c, firstPID, 10*time.Second)
	if secondPID == firstPID {
		t.Fatalf("expected new child PID after crash, still %d", secondPID)
	}
}

func TestHungServerStillDetectedAfterCallTimeout(t *testing.T) {
	cmd, args := stdioHelperCommand("--sequential")
	c := NewClient(ClientConfig{
		ServerID:      "hung-stdio",
		TransportType: "stdio",
		Command:       cmd,
		Args:          args,
		PingInterval:  30 * time.Millisecond,
		StdioGrace:    200 * time.Millisecond,
		Call:          CallSettings{Timeout: 120 * time.Millisecond},
	})
	c.pingTimeout = 40 * time.Millisecond
	c.reconnectBase = 20 * time.Millisecond
	t.Cleanup(func() { _ = c.Close() })

	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if err := c.Connect(ctx); err != nil {
		t.Fatalf("Connect: %v", err)
	}
	firstPID := stdioPid(t, c)

	// Single-threaded server blocks for 5s; call times out at 120ms, inFlight
	// returns to 0, and healthLoop subsequently detects the wedged server and
	// reconnects a fresh child.
	_, err := c.CallToolRaw(ctx, "echo", json.RawMessage(`{"text":"late","delay_ms":5000}`), CallOptions{})
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("hung call err = %v, want DeadlineExceeded", err)
	}
	if got := c.inFlight.Load(); got != 0 {
		t.Fatalf("inFlight = %d after timed-out call, want 0", got)
	}
	secondPID := waitReconnected(t, c, firstPID, 10*time.Second)
	if secondPID == firstPID {
		t.Fatalf("wedged stdio server was not reconnected after call timed out")
	}
}

func TestHungStdioServerRecoveredUnderSteadyOverlappingTraffic(t *testing.T) {
	cmd, args := stdioHelperCommand("--sequential")
	c := NewClient(ClientConfig{
		ServerID:      "hung-stdio-overlap",
		TransportType: "stdio",
		Command:       cmd,
		Args:          args,
		PingInterval:  30 * time.Millisecond,
		StdioGrace:    200 * time.Millisecond,
		Call:          CallSettings{Timeout: 120 * time.Millisecond},
	})
	c.pingTimeout = 40 * time.Millisecond
	c.reconnectBase = 20 * time.Millisecond
	t.Cleanup(func() { _ = c.Close() })

	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if err := c.Connect(ctx); err != nil {
		t.Fatalf("Connect: %v", err)
	}
	firstPID := stdioPid(t, c)

	loadCtx, stopLoad := context.WithCancel(ctx)
	var loadWG sync.WaitGroup
	loadWG.Add(1)
	go func() {
		defer loadWG.Done()
		ticker := time.NewTicker(35 * time.Millisecond)
		defer ticker.Stop()
		for {
			loadWG.Add(1)
			go func() {
				defer loadWG.Done()
				_, _ = c.CallToolRaw(loadCtx, "echo", json.RawMessage(`{"text":"wedged","delay_ms":10000}`), CallOptions{})
			}()
			select {
			case <-loadCtx.Done():
				return
			case <-ticker.C:
			}
		}
	}()
	defer func() {
		stopLoad()
		loadWG.Wait()
	}()

	var sawUnhealthyOrRestart bool
	for deadline := time.Now().Add(2500 * time.Millisecond); time.Now().Before(deadline); time.Sleep(15 * time.Millisecond) {
		if !c.Healthy() {
			sawUnhealthyOrRestart = true
			break
		}
		if st, ok := c.currentTransport().(*StdioTransport); ok && st.proc != nil && st.proc.Pid() != firstPID {
			sawUnhealthyOrRestart = true
			break
		}
	}
	stopLoad()
	loadWG.Wait()
	if !sawUnhealthyOrRestart {
		t.Fatalf("wedged stdio server under steady overlapping traffic was never marked unhealthy or restarted (pid=%d healthy=%t inFlight=%d)", firstPID, c.Healthy(), c.inFlight.Load())
	}
	secondPID := waitReconnected(t, c, firstPID, 10*time.Second)
	if secondPID == firstPID {
		t.Fatalf("expected fresh stdio child PID after overlap hang recovery, still %d", secondPID)
	}
	raw, err := c.CallToolRaw(ctx, "echo", json.RawMessage(`{"text":"recovered-stdio","delay_ms":5}`), CallOptions{})
	if err != nil || !resultHas(raw, "recovered-stdio") {
		t.Fatalf("post-recovery stdio call = (%s, %v), want recovered-stdio", raw, err)
	}
}

func TestHungHTTPServerRecoveredUnderSteadyOverlappingTraffic(t *testing.T) {
	var wedged atomic.Bool
	var initCount atomic.Int32
	f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.onCall = func(fakeRequest, func(any)) (any, *RPCError) {
			return map[string]any{"content": []any{map[string]any{"type": "text", "text": "recovered-http"}}}, nil
		}
	})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			body, _ := io.ReadAll(r.Body)
			var msg Message
			if json.Unmarshal(body, &msg) == nil {
				if msg.Method == MethodInitialize {
					initCount.Add(1)
				}
				if wedged.Load() && (msg.Method == MethodToolsCall || msg.Method == MethodPing) {
					<-r.Context().Done()
					return
				}
			}
			r.Body = io.NopCloser(bytes.NewReader(body))
		}
		f.Config.Handler.ServeHTTP(w, r)
	}))
	t.Cleanup(srv.Close)

	c := NewClient(ClientConfig{
		ServerID:      "hung-http-overlap",
		URL:           srv.URL + "/mcp",
		TransportType: "http",
		PingInterval:  30 * time.Millisecond,
		Call:          CallSettings{Timeout: 120 * time.Millisecond},
	})
	c.pingTimeout = 40 * time.Millisecond
	c.reconnectBase = 20 * time.Millisecond
	t.Cleanup(func() { _ = c.Close() })

	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if err := c.Connect(ctx); err != nil {
		t.Fatalf("Connect: %v", err)
	}
	if initCount.Load() != 1 {
		t.Fatalf("initial initCount = %d, want 1", initCount.Load())
	}

	wedged.Store(true)
	loadCtx, stopLoad := context.WithCancel(ctx)
	var loadWG sync.WaitGroup
	var fastUnhealthy atomic.Int32
	loadWG.Add(1)
	go func() {
		defer loadWG.Done()
		ticker := time.NewTicker(35 * time.Millisecond)
		defer ticker.Stop()
		for {
			loadWG.Add(1)
			go func() {
				defer loadWG.Done()
				_, err := c.CallToolRaw(loadCtx, "echo", nil, CallOptions{})
				if err != nil && !errors.Is(err, context.DeadlineExceeded) && !errors.Is(err, context.Canceled) {
					fastUnhealthy.Add(1)
				}
			}()
			select {
			case <-loadCtx.Done():
				return
			case <-ticker.C:
			}
		}
	}()
	defer func() {
		stopLoad()
		loadWG.Wait()
	}()

	var sawUnhealthy bool
	for deadline := time.Now().Add(2500 * time.Millisecond); time.Now().Before(deadline); time.Sleep(15 * time.Millisecond) {
		if !c.Healthy() || fastUnhealthy.Load() > 0 {
			sawUnhealthy = true
			break
		}
	}
	stopLoad()
	loadWG.Wait()
	if !sawUnhealthy {
		t.Fatalf("wedged HTTP server under steady overlapping traffic was never marked unhealthy (healthy=%t inFlight=%d)", c.Healthy(), c.inFlight.Load())
	}

	wedged.Store(false)
	for deadline := time.Now().Add(5 * time.Second); !(c.Healthy() && initCount.Load() >= 2); time.Sleep(15 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("HTTP client did not reconnect after un-wedging (healthy=%t initCount=%d)", c.Healthy(), initCount.Load())
		}
	}
	raw, err := c.CallToolRaw(ctx, "echo", nil, CallOptions{})
	if err != nil || !resultHas(raw, "recovered-http") {
		t.Fatalf("post-recovery HTTP call = (%s, %v), want recovered-http", raw, err)
	}
}

func TestHungStdioServerRecoveredUnderOverlappingCallerCancels(t *testing.T) {
	cmd, args := stdioHelperCommand("--sequential")
	c := NewClient(ClientConfig{
		ServerID:      "hung-stdio-cancel-overlap",
		TransportType: "stdio",
		Command:       cmd,
		Args:          args,
		PingInterval:  30 * time.Millisecond,
		StdioGrace:    200 * time.Millisecond,
		Call:          CallSettings{Timeout: 180 * time.Millisecond},
	})
	c.pingTimeout = 40 * time.Millisecond
	c.reconnectBase = 20 * time.Millisecond
	t.Cleanup(func() { _ = c.Close() })

	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if err := c.Connect(ctx); err != nil {
		t.Fatalf("Connect: %v", err)
	}
	firstPID := stdioPid(t, c)

	loadCtx, stopLoad := context.WithCancel(ctx)
	var loadWG sync.WaitGroup
	var canceledCalls atomic.Int32
	var deadlineCalls atomic.Int32
	loadWG.Add(1)
	go func() {
		defer loadWG.Done()
		ticker := time.NewTicker(30 * time.Millisecond)
		defer ticker.Stop()
		for {
			loadWG.Add(1)
			go func() {
				defer loadWG.Done()
				// Cancel well before the 180ms gateway timeout so every failed call
				// returns context.Canceled (never context.DeadlineExceeded) and
				// silentTimeouts stays 0 while inFlight stays > 0.
				callCtx, callCancel := context.WithCancel(loadCtx)
				timer := time.AfterFunc(65*time.Millisecond, callCancel)
				_, err := c.CallToolRaw(callCtx, "echo", json.RawMessage(`{"text":"wedged","delay_ms":10000}`), CallOptions{})
				timer.Stop()
				callCancel()
				if errors.Is(err, context.Canceled) {
					canceledCalls.Add(1)
				}
				if errors.Is(err, context.DeadlineExceeded) {
					deadlineCalls.Add(1)
				}
			}()
			select {
			case <-loadCtx.Done():
				return
			case <-ticker.C:
			}
		}
	}()
	defer func() {
		stopLoad()
		loadWG.Wait()
	}()

	var sawUnhealthyOrRestart bool
	for deadline := time.Now().Add(2000 * time.Millisecond); time.Now().Before(deadline); time.Sleep(15 * time.Millisecond) {
		if !c.Healthy() {
			sawUnhealthyOrRestart = true
			break
		}
		if st, ok := c.currentTransport().(*StdioTransport); ok && st.proc != nil && st.proc.Pid() != firstPID {
			sawUnhealthyOrRestart = true
			break
		}
	}
	stopLoad()
	loadWG.Wait()
	if !sawUnhealthyOrRestart {
		t.Fatalf("wedged stdio server under overlapping caller cancels was never marked unhealthy or restarted (pid=%d healthy=%t inFlight=%d canceled=%d deadline=%d silentTimeouts=%d)",
			firstPID, c.Healthy(), c.inFlight.Load(), canceledCalls.Load(), deadlineCalls.Load(), c.silentTimeouts.Load())
	}
	if deadlineCalls.Load() != 0 {
		t.Fatalf("expected 0 DeadlineExceeded calls during early-cancel loop, got %d (canceled=%d)", deadlineCalls.Load(), canceledCalls.Load())
	}
	if canceledCalls.Load() == 0 {
		t.Fatalf("expected early-canceled calls before recovery, got 0")
	}
	secondPID := waitReconnected(t, c, firstPID, 10*time.Second)
	if secondPID == firstPID {
		t.Fatalf("expected fresh stdio child PID after early-cancel hang recovery, still %d", secondPID)
	}
	raw, err := c.CallToolRaw(ctx, "echo", json.RawMessage(`{"text":"recovered-stdio-cancel","delay_ms":5}`), CallOptions{})
	if err != nil || !resultHas(raw, "recovered-stdio-cancel") {
		t.Fatalf("post-recovery stdio call = (%s, %v), want recovered-stdio-cancel", raw, err)
	}
}

func TestHungHTTPServerRecoveredUnderOverlappingCallerCancels(t *testing.T) {
	var wedged atomic.Bool
	var initCount atomic.Int32
	f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.onCall = func(fakeRequest, func(any)) (any, *RPCError) {
			return map[string]any{"content": []any{map[string]any{"type": "text", "text": "recovered-http-cancel"}}}, nil
		}
	})
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			body, _ := io.ReadAll(r.Body)
			var msg Message
			if json.Unmarshal(body, &msg) == nil {
				if msg.Method == MethodInitialize {
					initCount.Add(1)
				}
				if wedged.Load() && (msg.Method == MethodToolsCall || msg.Method == MethodPing) {
					<-r.Context().Done()
					return
				}
			}
			r.Body = io.NopCloser(bytes.NewReader(body))
		}
		f.Config.Handler.ServeHTTP(w, r)
	}))
	t.Cleanup(srv.Close)

	c := NewClient(ClientConfig{
		ServerID:      "hung-http-cancel-overlap",
		URL:           srv.URL + "/mcp",
		TransportType: "http",
		PingInterval:  30 * time.Millisecond,
		Call:          CallSettings{Timeout: 180 * time.Millisecond},
	})
	c.pingTimeout = 40 * time.Millisecond
	c.reconnectBase = 20 * time.Millisecond
	t.Cleanup(func() { _ = c.Close() })

	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	if err := c.Connect(ctx); err != nil {
		t.Fatalf("Connect: %v", err)
	}
	if initCount.Load() != 1 {
		t.Fatalf("initial initCount = %d, want 1", initCount.Load())
	}

	wedged.Store(true)
	loadCtx, stopLoad := context.WithCancel(ctx)
	var loadWG sync.WaitGroup
	var fastUnhealthy atomic.Int32
	var canceledCalls atomic.Int32
	var deadlineCalls atomic.Int32
	loadWG.Add(1)
	go func() {
		defer loadWG.Done()
		ticker := time.NewTicker(30 * time.Millisecond)
		defer ticker.Stop()
		for {
			loadWG.Add(1)
			go func() {
				defer loadWG.Done()
				callCtx, callCancel := context.WithCancel(loadCtx)
				timer := time.AfterFunc(65*time.Millisecond, callCancel)
				_, err := c.CallToolRaw(callCtx, "echo", nil, CallOptions{})
				timer.Stop()
				callCancel()
				if errors.Is(err, context.Canceled) {
					canceledCalls.Add(1)
				} else if errors.Is(err, context.DeadlineExceeded) {
					deadlineCalls.Add(1)
				} else if err != nil {
					fastUnhealthy.Add(1)
				}
			}()
			select {
			case <-loadCtx.Done():
				return
			case <-ticker.C:
			}
		}
	}()
	defer func() {
		stopLoad()
		loadWG.Wait()
	}()

	var sawUnhealthy bool
	for deadline := time.Now().Add(2000 * time.Millisecond); time.Now().Before(deadline); time.Sleep(15 * time.Millisecond) {
		if !c.Healthy() || fastUnhealthy.Load() > 0 {
			sawUnhealthy = true
			break
		}
	}
	stopLoad()
	loadWG.Wait()
	if !sawUnhealthy {
		t.Fatalf("wedged HTTP server under overlapping caller cancels was never marked unhealthy (healthy=%t inFlight=%d canceled=%d deadline=%d silentTimeouts=%d)",
			c.Healthy(), c.inFlight.Load(), canceledCalls.Load(), deadlineCalls.Load(), c.silentTimeouts.Load())
	}
	if deadlineCalls.Load() != 0 {
		t.Fatalf("expected 0 DeadlineExceeded calls during early-cancel loop, got %d (canceled=%d)", deadlineCalls.Load(), canceledCalls.Load())
	}
	if canceledCalls.Load() == 0 {
		t.Fatalf("expected early-canceled calls before recovery, got 0")
	}

	wedged.Store(false)
	for deadline := time.Now().Add(5 * time.Second); !(c.Healthy() && initCount.Load() >= 2); time.Sleep(15 * time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatalf("HTTP client did not reconnect after un-wedging (healthy=%t initCount=%d)", c.Healthy(), initCount.Load())
		}
	}
	raw, err := c.CallToolRaw(ctx, "echo", nil, CallOptions{})
	if err != nil || !resultHas(raw, "recovered-http-cancel") {
		t.Fatalf("post-recovery HTTP call = (%s, %v), want recovered-http-cancel", raw, err)
	}
}

func TestSlowWorkingAndProgressingToolsUndisturbedBySilenceLimit(t *testing.T) {
	t.Run("slow_tool_within_timeout", func(t *testing.T) {
		cmd, args := stdioHelperCommand("--sequential")
		c := NewClient(ClientConfig{
			ServerID:      "slow-within-timeout",
			TransportType: "stdio",
			Command:       cmd,
			Args:          args,
			PingInterval:  30 * time.Millisecond,
			Call:          CallSettings{Timeout: 450 * time.Millisecond},
		})
		c.pingTimeout = 40 * time.Millisecond
		c.reconnectBase = 20 * time.Millisecond
		t.Cleanup(func() { _ = c.Close() })

		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		if err := c.Connect(ctx); err != nil {
			t.Fatalf("Connect: %v", err)
		}
		pidBefore := stdioPid(t, c)
		// Start near the end of an idle ping interval to ensure idle age before
		// call start never causes premature staleness.
		time.Sleep(25 * time.Millisecond)

		raw, err := c.CallToolRaw(ctx, "echo", json.RawMessage(`{"text":"slow-ok","delay_ms":350}`), CallOptions{})
		if err != nil || !resultHas(raw, "slow-ok") {
			t.Fatalf("slow stdio call within timeout = (%s, %v), want slow-ok", raw, err)
		}
		if pidAfter := stdioPid(t, c); pidAfter != pidBefore {
			t.Fatalf("stdio child restarted during slow tool within timeout: pid %d -> %d", pidBefore, pidAfter)
		}
		if !c.Healthy() {
			t.Fatal("client marked unhealthy during slow tool within timeout")
		}
	})

	t.Run("slow_tool_with_long_call_goon_slot", func(t *testing.T) {
		cmd, args := stdioHelperCommand("--sequential")
		c := NewClient(ClientConfig{
			ServerID:      "slow-goon-slot",
			TransportType: "stdio",
			Command:       cmd,
			Args:          args,
			PingInterval:  30 * time.Millisecond,
			Call:          CallSettings{TimeoutDefault: true},
		})
		c.pingTimeout = 40 * time.Millisecond
		c.reconnectBase = 20 * time.Millisecond
		t.Cleanup(func() { _ = c.Close() })

		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		if err := c.Connect(ctx); err != nil {
			t.Fatalf("Connect: %v", err)
		}
		pidBefore := stdioPid(t, c)
		var goOnCalled atomic.Int32
		raw, err := c.CallToolRaw(ctx, "echo", json.RawMessage(`{"text":"slow-goon-ok","delay_ms":340}`), CallOptions{
			Timeout: 100 * time.Millisecond,
			GoOn: func() (time.Duration, func(), string) {
				goOnCalled.Add(1)
				return 350 * time.Millisecond, func() {}, ""
			},
		})
		if err != nil || !resultHas(raw, "slow-goon-ok") {
			t.Fatalf("slow goOn call = (%s, %v), want slow-goon-ok", raw, err)
		}
		if goOnCalled.Load() != 1 {
			t.Fatalf("GoOn called %d times, want 1", goOnCalled.Load())
		}
		if pidAfter := stdioPid(t, c); pidAfter != pidBefore {
			t.Fatalf("stdio child restarted during granted long call: pid %d -> %d", pidBefore, pidAfter)
		}
		if !c.Healthy() {
			t.Fatal("client marked unhealthy during granted long call")
		}
	})

	t.Run("progressing_tool_refreshes_silence", func(t *testing.T) {
		srv := newFakeBusySSEServer(t, true, func(req Message, emit func(any)) (any, *RPCError) {
			tok := wire.MetaOf(req.Params)[wire.MetaProgressToken]
			for i := 1; i <= 6; i++ {
				time.Sleep(70 * time.Millisecond)
				emit(map[string]any{
					"jsonrpc": "2.0",
					"method":  MethodProgress,
					"params": map[string]any{
						"progressToken": tok,
						"progress":      i,
						"total":         6,
					},
				})
			}
			return ToolCallResult{Content: []ContentPart{{Type: "text", Text: "progress-silence-ok"}}}, nil
		})
		c := NewClient(ClientConfig{
			ServerID:      "sse-progress-silence",
			URL:           srv.URL + "/sse",
			TransportType: "sse",
			PingInterval:  30 * time.Millisecond,
			Call:          CallSettings{Timeout: 160 * time.Millisecond},
		})
		c.pingTimeout = 40 * time.Millisecond
		c.reconnectBase = 20 * time.Millisecond
		t.Cleanup(func() { _ = c.Close() })

		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		if err := c.Connect(ctx); err != nil {
			t.Fatalf("Connect: %v", err)
		}
		raw, err := c.CallToolRaw(ctx, "work", json.RawMessage(`{}`), CallOptions{
			ProgressToken: "p-silence",
			MaxTimeout:    2 * time.Second,
		})
		if err != nil || !resultHas(raw, "progress-silence-ok") {
			t.Fatalf("progressing SSE call = (%s, %v), want progress-silence-ok", raw, err)
		}
		if got := srv.sessions.Load(); got != 1 {
			t.Fatalf("SSE sessions opened = %d, want 1", got)
		}
		if !c.Healthy() {
			t.Fatal("client marked unhealthy during progressing tool call")
		}
	})
}
