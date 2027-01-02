package mcp

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/mcp/upstream/wire"
)

func TestProgressNotificationExtendsToolCallTimeout_HTTP_SSE_Stdio(t *testing.T) {
	for _, mode := range []struct {
		name      string
		callerTok string
	}{
		{"with_caller_token", `"caller-tok"`},
	} {
		t.Run(mode.name, func(t *testing.T) {
			t.Run("http", func(t *testing.T) {
				f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
					f.sse = true
					f.onCall = func(req fakeRequest, send func(any)) (any, *RPCError) {
						tok := wire.MetaOf(req.Params)[wire.MetaProgressToken]
						for i := 1; i <= 5; i++ {
							time.Sleep(80 * time.Millisecond)
							send(map[string]any{
								"jsonrpc": "2.0",
								"method":  MethodProgress,
								"params": map[string]any{
									"progressToken": tok,
									"progress":      i,
									"total":         5,
								},
							})
						}
						return map[string]any{"content": []any{map[string]any{"type": "text", "text": "http-progress-ok"}}}, nil
					}
				})
				c := connectFake(t, f, ClientConfig{Call: CallSettings{Timeout: 200 * time.Millisecond}})
				var (
					mu    sync.Mutex
					notes []string
				)
				ctx := WithUpstreamNotifications(context.Background(), func(m *Message) {
					mu.Lock()
					notes = append(notes, string(m.Params))
					mu.Unlock()
				})
				raw, err := c.CallToolRaw(ctx, "echo", nil, CallOptions{ProgressToken: mode.callerTok})
				if err != nil {
					t.Fatalf("HTTP call with progress timed out/failed: %v", err)
				}
				if !resultHas(raw, "http-progress-ok") {
					t.Fatalf("result = %s", raw)
				}
				assertProgressDelivery(t, mode.callerTok, notes)
			})

			t.Run("sse", func(t *testing.T) {
				srv := newFakeBusySSEServer(t, false, func(req Message, emit func(any)) (any, *RPCError) {
					tok := wire.MetaOf(req.Params)[wire.MetaProgressToken]
					for i := 1; i <= 5; i++ {
						time.Sleep(80 * time.Millisecond)
						emit(map[string]any{
							"jsonrpc": "2.0",
							"method":  MethodProgress,
							"params": map[string]any{
								"progressToken": tok,
								"progress":      i,
								"total":         5,
							},
						})
					}
					return ToolCallResult{Content: []ContentPart{{Type: "text", Text: "sse-progress-ok"}}}, nil
				})
				c := NewClient(ClientConfig{
					ServerID:      "sse-progress",
					URL:           srv.URL + "/sse",
					TransportType: "sse",
					PingInterval:  time.Hour,
					Call:          CallSettings{Timeout: 200 * time.Millisecond},
				})
				t.Cleanup(func() { _ = c.Close() })
				if err := c.Connect(context.Background()); err != nil {
					t.Fatalf("Connect: %v", err)
				}
				var (
					mu    sync.Mutex
					notes []string
				)
				ctx := WithUpstreamNotifications(context.Background(), func(m *Message) {
					mu.Lock()
					notes = append(notes, string(m.Params))
					mu.Unlock()
				})
				raw, err := c.CallToolRaw(ctx, "work", json.RawMessage(`{}`), CallOptions{ProgressToken: mode.callerTok})
				if err != nil {
					t.Fatalf("SSE call with progress timed out/failed: %v", err)
				}
				if !resultHas(raw, "sse-progress-ok") {
					t.Fatalf("result = %s", raw)
				}
				assertProgressDelivery(t, mode.callerTok, notes)
			})

			t.Run("stdio", func(t *testing.T) {
				c := connectStdioHelper(t, ClientConfig{
					ServerID:     "stdio-progress",
					PingInterval: time.Hour,
					Call:         CallSettings{Timeout: 200 * time.Millisecond},
				})
				var (
					mu    sync.Mutex
					notes []string
				)
				ctx := WithUpstreamNotifications(context.Background(), func(m *Message) {
					mu.Lock()
					notes = append(notes, string(m.Params))
					mu.Unlock()
				})
				raw, err := c.CallToolRaw(ctx, "progress_work",
					json.RawMessage(`{"steps":5,"interval_ms":80,"text":"stdio-progress-ok"}`),
					CallOptions{ProgressToken: mode.callerTok})
				if err != nil {
					t.Fatalf("stdio call with progress timed out/failed: %v", err)
				}
				if !resultHas(raw, "stdio-progress-ok") {
					t.Fatalf("result = %s", raw)
				}
				assertProgressDelivery(t, mode.callerTok, notes)
			})
		})
	}
}

func assertProgressDelivery(t *testing.T, callerTok string, notes []string) {
	t.Helper()
	if callerTok == "" {
		if len(notes) != 0 {
			t.Fatalf("internal progress token leaked %d notifications downstream: %v", len(notes), notes)
		}
		return
	}
	if len(notes) < 3 {
		t.Fatalf("relayed %d progress notifications, want at least 3", len(notes))
	}
	for _, n := range notes {
		if !strings.Contains(n, `"progressToken":`+callerTok) {
			t.Errorf("relayed notification did not restore caller token %s: %s", callerTok, n)
		}
	}
}

func TestProgressNotificationRespectsHardCeiling(t *testing.T) {
	cases := []struct {
		name        string
		idle        time.Duration
		maxTimeout  time.Duration
		minDuration time.Duration
		maxDuration time.Duration
	}{
		{"explicit_max_timeout", 80 * time.Millisecond, 260 * time.Millisecond, 200 * time.Millisecond, 900 * time.Millisecond},
		{"default_3x_ceiling", 80 * time.Millisecond, 0, 190 * time.Millisecond, 900 * time.Millisecond},
	}
	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			done := make(chan struct{})
			f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
				f.sse = true
				f.onCall = func(req fakeRequest, send func(any)) (any, *RPCError) {
					tok := wire.MetaOf(req.Params)[wire.MetaProgressToken]
					for i := 1; i <= 40; i++ {
						select {
						case <-done:
							return nil, &RPCError{Code: -32000, Message: "cancelled"}
						case <-time.After(30 * time.Millisecond):
						}
						send(map[string]any{
							"jsonrpc": "2.0",
							"method":  MethodProgress,
							"params": map[string]any{
								"progressToken": tok,
								"progress":      i,
							},
						})
					}
					return map[string]any{"content": []any{}}, nil
				}
			})
			defer close(done)
			c := connectFake(t, f, ClientConfig{Call: CallSettings{Timeout: tc.idle}})
			start := time.Now()
			_, err := c.CallToolRaw(context.Background(), "echo", nil, CallOptions{ProgressToken: `"cap-tok"`, MaxTimeout: tc.maxTimeout})
			elapsed := time.Since(start)
			if !errors.Is(err, context.DeadlineExceeded) {
				t.Fatalf("err = %v, want DeadlineExceeded at hard ceiling", err)
			}
			if elapsed < tc.minDuration || elapsed > tc.maxDuration {
				t.Fatalf("hard ceiling fired after %s, want between %s and %s", elapsed, tc.minDuration, tc.maxDuration)
			}
		})
	}
}

func TestProgressNotificationIgnoresNonAdvancingSpam(t *testing.T) {
	done := make(chan struct{})
	f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.sse = true
		f.onCall = func(req fakeRequest, send func(any)) (any, *RPCError) {
			tok := wire.MetaOf(req.Params)[wire.MetaProgressToken]
			for i := 0; i < 20; i++ {
				select {
				case <-done:
					return nil, &RPCError{Code: -32000, Message: "cancelled"}
				case <-time.After(35 * time.Millisecond):
				}
				send(map[string]any{
					"jsonrpc": "2.0",
					"method":  MethodProgress,
					"params": map[string]any{
						"progressToken": tok,
						"progress":      1,
					},
				})
			}
			return map[string]any{"content": []any{map[string]any{"type": "text", "text": "spam-ok"}}}, nil
		}
	})
	defer close(done)
	c := connectFake(t, f, ClientConfig{Call: CallSettings{Timeout: 100 * time.Millisecond}})
	start := time.Now()
	_, err := c.CallToolRaw(context.Background(), "echo", nil, CallOptions{ProgressToken: `"spam-tok"`, MaxTimeout: 800 * time.Millisecond})
	elapsed := time.Since(start)
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("err = %v, want DeadlineExceeded on duplicate non-advancing progress", err)
	}
	if elapsed > 450*time.Millisecond {
		t.Fatalf("non-advancing spam extended call to %s, want < 450ms", elapsed)
	}
}

func TestProgressNotificationRespectsLongCallsSlotCap(t *testing.T) {
	const limit = 150 * time.Millisecond
	holdSlot := make(chan struct{})
	doneSpam := make(chan struct{})
	var callNum atomic.Int32
	f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.sse = true
		f.onCall = func(req fakeRequest, send func(any)) (any, *RPCError) {
			if callNum.Add(1) == 1 {
				<-holdSlot
				return map[string]any{"content": []any{map[string]any{"type": "text", "text": "slot-holder"}}}, nil
			}
			tok := wire.MetaOf(req.Params)[wire.MetaProgressToken]
			for i := 1; i <= 20; i++ {
				select {
				case <-doneSpam:
					return nil, &RPCError{Code: -32000, Message: "cancelled"}
				case <-time.After(40 * time.Millisecond):
				}
				send(map[string]any{
					"jsonrpc": "2.0",
					"method":  MethodProgress,
					"params": map[string]any{
						"progressToken": tok,
						"progress":      i,
					},
				})
			}
			return map[string]any{"content": []any{map[string]any{"type": "text", "text": "bypassed"}}}, nil
		}
	})
	defer close(doneSpam)
	s, session := gatewayWith(t, "slow", f, ClientConfig{Call: CallSettings{Timeout: limit, TimeoutDefault: true}}, limit)
	s.long = newLongCalls(1, 1)

	first := make(chan *Message, 1)
	go func() { first <- callGateway(t, s, session, "slow_echo", "", nil) }()
	for deadline := time.Now().Add(5 * time.Second); ; time.Sleep(5 * time.Millisecond) {
		s.long.mu.Lock()
		running := s.long.running
		s.long.mu.Unlock()
		if running == 1 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("first call never acquired slow-call slot")
		}
	}

	var secondResp Message
	w2 := postMCP(t, s, &Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`99`),
		Method:  MethodToolsCall,
		Params:  json.RawMessage(`{"name":"slow_echo","arguments":{},"_meta":{"progressToken":"slot-2"}}`),
	}, map[string]string{"MCP-Session-Id": session})
	if err := json.Unmarshal(w2.Body.Bytes(), &secondResp); err != nil {
		t.Fatalf("decode second call: %v body=%q", err, w2.Body.String())
	}
	_, obj := denialOf(t, &secondResp)
	if obj.Metadata.(map[string]any)["attribution"] != "timeout" || !strings.Contains(obj.Message, "one tool call of an organization") {
		t.Fatalf("second call = %+v, want timeout naming slow-call slot cap", obj)
	}
	close(holdSlot)
	if resp := <-first; resp.Error != nil || !resultHas(resp.Result, "slot-holder") {
		t.Fatalf("first call = %s %+v, want slot-holder", resp.Result, resp.Error)
	}
}

func TestProgressNotificationRelaysThroughServerAndFencesRevocation(t *testing.T) {
	f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.sse = true
		f.onCall = func(req fakeRequest, send func(any)) (any, *RPCError) {
			tok := wire.MetaOf(req.Params)[wire.MetaProgressToken]
			for i := 1; i <= 4; i++ {
				time.Sleep(70 * time.Millisecond)
				send(map[string]any{
					"jsonrpc": "2.0",
					"method":  MethodProgress,
					"params": map[string]any{
						"progressToken": tok,
						"progress":      i,
						"message":       fmt.Sprintf("step-%d", i),
					},
				})
			}
			return map[string]any{"content": []any{map[string]any{"type": "text", "text": "relayed-ok"}}}, nil
		}
	})
	s, session := gatewayWith(t, "prog", f, ClientConfig{Call: CallSettings{Timeout: 160 * time.Millisecond}}, 160*time.Millisecond)
	params := json.RawMessage(`{"name":"prog_echo","arguments":{},"_meta":{"progressToken":"srv-tok"}}`)
	w := postMCP(t, s, &Message{JSONRPC: "2.0", ID: json.RawMessage(`1`), Method: MethodToolsCall, Params: params},
		map[string]string{"MCP-Session-Id": session, "Accept": "application/json, text/event-stream"})
	if w.Code != http.StatusOK || !strings.Contains(w.Header().Get("Content-Type"), "text/event-stream") {
		t.Fatalf("status=%d ct=%q body=%q", w.Code, w.Header().Get("Content-Type"), w.Body.String())
	}
	body := w.Body.String()
	if !strings.Contains(body, `"method":"notifications/progress"`) || !strings.Contains(body, `"progressToken":"srv-tok"`) {
		t.Fatalf("expected relayed progress with restored token in SSE stream, got:\n%s", body)
	}
	if !strings.Contains(body, "relayed-ok") {
		t.Fatalf("expected final result in SSE stream, got:\n%s", body)
	}

	var revoked atomic.Bool
	var seenAfterRevoke atomic.Int32
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	ctx = WithUpstreamNotifications(ctx, func(m *Message) {
		if revoked.Load() {
			seenAfterRevoke.Add(1)
		}
	})
	ctx = GuardUpstreamNotifications(ctx, func() error {
		if revoked.Load() {
			return CredentialRequired("prog", "revoked")
		}
		return nil
	})
	revoked.Store(true)
	sink := ctx.Value(notificationSinkKey{}).(func(*Message))
	sink(&Message{JSONRPC: "2.0", Method: MethodProgress, Params: json.RawMessage(`{"progressToken":"srv-tok","progress":99}`)})
	if seenAfterRevoke.Load() != 0 {
		t.Fatalf("progress notification escaped GuardUpstreamNotifications after revocation")
	}
}

func TestProgressNotificationAfterGoOnDoesNotShrinkDeadline(t *testing.T) {
	// Server waits past initial timeout (80ms) so goOn grants +300ms (total 380ms),
	// then emits a single progress notification at 120ms and sleeps another 140ms
	// (260ms total > 120ms + 80ms idle, but < 380ms goOn grant). The progress
	// notification must NOT shrink the already-granted goOn deadline.
	f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.sse = true
		f.onCall = func(req fakeRequest, send func(any)) (any, *RPCError) {
			tok := wire.MetaOf(req.Params)[wire.MetaProgressToken]
			time.Sleep(120 * time.Millisecond)
			send(map[string]any{
				"jsonrpc": "2.0",
				"method":  MethodProgress,
				"params": map[string]any{
					"progressToken": tok,
					"progress":      1,
					"message":       "after-goon",
				},
			})
			time.Sleep(140 * time.Millisecond)
			return map[string]any{"content": []any{map[string]any{"type": "text", "text": "kept-goon"}}}, nil
		}
	})
	c := connectFake(t, f, ClientConfig{
		Call: CallSettings{Timeout: 80 * time.Millisecond, TimeoutDefault: true},
	})
	raw, err := c.CallToolRaw(context.Background(), "echo", json.RawMessage(`{}`), CallOptions{
		Timeout:       80 * time.Millisecond,
		ProgressToken: `"goon-tok"`,
		GoOn:          func() (time.Duration, func(), string) { return 300 * time.Millisecond, func() {}, "" },
	})
	if err != nil {
		t.Fatalf("expected call to keep goOn deadline after late progress, got: %v", err)
	}
	if !resultHas(raw, "kept-goon") {
		t.Fatalf("unexpected result: %s", string(raw))
	}
}

func TestNoUnsolicitedProgressTokenInjectedWhenCallerOmitsIt(t *testing.T) {
	var seenMeta map[string]json.RawMessage
	f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.onCall = func(req fakeRequest, _ func(any)) (any, *RPCError) {
			seenMeta = wire.MetaOf(req.Params)
			return map[string]any{"content": []any{map[string]any{"type": "text", "text": "clean-meta"}}}, nil
		}
	})
	c := connectFake(t, f, ClientConfig{Call: CallSettings{Timeout: 500 * time.Millisecond}})
	raw, err := c.CallToolRaw(context.Background(), "echo", json.RawMessage(`{}`), CallOptions{})
	if err != nil {
		t.Fatalf("CallToolRaw: %v", err)
	}
	if !resultHas(raw, "clean-meta") {
		t.Fatalf("unexpected result: %s", raw)
	}
	if _, injected := seenMeta[wire.MetaProgressToken]; injected {
		t.Fatalf("unexpected unsolicited progressToken injected into upstream _meta: %v", seenMeta)
	}
}

func TestPlainCallWithoutProgressTokenPreservesLongest(t *testing.T) {
	// when caller omits progressToken, CallOptions.Longest
	// must NOT be widened to 3x timeout or DefaultMaxProgressCeiling.
	// Pause the call's streamLimit (simulating answer memory wait) so only
	// whole (opts.Longest) cuts the call.
	done := make(chan struct{})
	f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.onCall = func(req fakeRequest, _ func(any)) (any, *RPCError) {
			<-done
			return map[string]any{"content": []any{}}, nil
		}
	})
	defer close(done)
	c := connectFake(t, f, ClientConfig{
		Call: CallSettings{Timeout: 80 * time.Millisecond, TimeoutDefault: true},
	})
	// Use a paused parent streamLimit (or wrap send via Longest=150ms, Timeout=80ms, GoOn=+500ms)
	// so GoOn extends streamLimit past 150ms while whole MUST cut at Longest=150ms.
	start := time.Now()
	_, err := c.CallToolRaw(context.Background(), "echo", json.RawMessage(`{}`), CallOptions{
		Timeout: 80 * time.Millisecond,
		Longest: 150 * time.Millisecond,
		GoOn:    func() (time.Duration, func(), string) { return 500 * time.Millisecond, func() {}, "" },
	})
	elapsed := time.Since(start)
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("err = %v, want DeadlineExceeded at Longest", err)
	}
	if elapsed > 300*time.Millisecond {
		t.Fatalf("plain call without progressToken outlived Longest (150ms): elapsed=%s", elapsed)
	}
}

func TestFastProgressCallDoesNotConsumeLongCallSlot(t *testing.T) {
	// a fast (< timeout) call that emits progress must NOT
	// call opts.GoOn / grab a longCalls slot before defaultToolTimeout elapses.
	var goOnCalls atomic.Int32
	f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.sse = true
		f.onCall = func(req fakeRequest, send func(any)) (any, *RPCError) {
			tok := wire.MetaOf(req.Params)[wire.MetaProgressToken]
			for i := 1; i <= 3; i++ {
				time.Sleep(15 * time.Millisecond)
				send(map[string]any{
					"jsonrpc": "2.0",
					"method":  MethodProgress,
					"params":  map[string]any{"progressToken": tok, "progress": i},
				})
			}
			time.Sleep(15 * time.Millisecond)
			if got := goOnCalls.Load(); got != 0 {
				return nil, &RPCError{Code: -32000, Message: fmt.Sprintf("GoOn called %d times before timeout", got)}
			}
			return map[string]any{"content": []any{map[string]any{"type": "text", "text": "fast-progress-ok"}}}, nil
		}
	})
	c := connectFake(t, f, ClientConfig{
		Call: CallSettings{Timeout: 300 * time.Millisecond, TimeoutDefault: true},
	})
	raw, err := c.CallToolRaw(context.Background(), "echo", json.RawMessage(`{}`), CallOptions{
		Timeout:       300 * time.Millisecond,
		ProgressToken: `"fast-tok"`,
		GoOn: func() (time.Duration, func(), string) {
			goOnCalls.Add(1)
			return 500 * time.Millisecond, func() {}, ""
		},
	})
	if err != nil {
		t.Fatalf("fast progress call failed: %v", err)
	}
	if !resultHas(raw, "fast-progress-ok") {
		t.Fatalf("unexpected result: %s", raw)
	}
	if got := goOnCalls.Load(); got != 0 {
		t.Fatalf("fast progress call (<timeout) called GoOn %d times, want 0", got)
	}
}

func TestTransientSlotContentionBeforeTimeoutDoesNotPoisonProgressCall(t *testing.T) {
	// if longCalls slots are transiently full when an early
	// progress notification arrives at t < timeout, and free up before t = timeout,
	// goOn at t = timeout must still acquire a slot and let the call succeed.
	const limit = 200 * time.Millisecond
	holdSlot := make(chan struct{})
	slotReleased := make(chan struct{})
	var callNum atomic.Int32
	f := newFakeUpstream(t, "/mcp", func(f *fakeUpstream) {
		f.sse = true
		f.onCall = func(req fakeRequest, send func(any)) (any, *RPCError) {
			if callNum.Add(1) == 1 {
				<-holdSlot
				return map[string]any{"content": []any{map[string]any{"type": "text", "text": "first-ok"}}}, nil
			}
			tok := wire.MetaOf(req.Params)[wire.MetaProgressToken]
			// Emit progress while slot is still occupied (t = 30ms < 200ms).
			time.Sleep(30 * time.Millisecond)
			send(map[string]any{
				"jsonrpc": "2.0",
				"method":  MethodProgress,
				"params":  map[string]any{"progressToken": tok, "progress": 1},
			})
			// Release slot holder well before t = 200ms timeout.
			close(holdSlot)
			<-slotReleased
			// Keep emitting progress past the 200ms initial timeout.
			for i := 2; i <= 5; i++ {
				time.Sleep(60 * time.Millisecond)
				send(map[string]any{
					"jsonrpc": "2.0",
					"method":  MethodProgress,
					"params":  map[string]any{"progressToken": tok, "progress": i},
				})
			}
			return map[string]any{"content": []any{map[string]any{"type": "text", "text": "recovered-after-transient-contention"}}}, nil
		}
	})
	s, session := gatewayWith(t, "slow", f, ClientConfig{Call: CallSettings{Timeout: limit, TimeoutDefault: true}}, limit)
	s.long = newLongCalls(1, 1)

	first := make(chan *Message, 1)
	go func() {
		first <- callGateway(t, s, session, "slow_echo", "", nil)
		close(slotReleased)
	}()
	for deadline := time.Now().Add(5 * time.Second); ; time.Sleep(5 * time.Millisecond) {
		s.long.mu.Lock()
		running := s.long.running
		s.long.mu.Unlock()
		if running == 1 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("first call never acquired slow-call slot")
		}
	}

	w2 := postMCP(t, s, &Message{
		JSONRPC: "2.0",
		ID:      json.RawMessage(`42`),
		Method:  MethodToolsCall,
		Params:  json.RawMessage(`{"name":"slow_echo","arguments":{},"_meta":{"progressToken":"transient-tok"}}`),
	}, map[string]string{"MCP-Session-Id": session})
	if w2.Code != http.StatusOK || !strings.Contains(w2.Body.String(), "recovered-after-transient-contention") {
		t.Fatalf("second call failed despite slot freeing before timeout: status=%d body=%s", w2.Code, w2.Body.String())
	}
	if resp := <-first; resp.Error != nil || !resultHas(resp.Result, "first-ok") {
		t.Fatalf("first call failed: %s %+v", resp.Result, resp.Error)
	}
}

type blockingFlushWriter struct {
	*httptest.ResponseRecorder
	mu           sync.Mutex
	flushCount   int
	firstFlushed chan struct{}
	unblock      chan struct{}
}

func (w *blockingFlushWriter) Flush() {
	w.ResponseRecorder.Flush()
	w.mu.Lock()
	w.flushCount++
	n := w.flushCount
	w.mu.Unlock()
	if n == 1 {
		close(w.firstFlushed)
		<-w.unblock
	}
}

func TestStalledCallerSSEProgressDoesNotBlockSharedStdioReader(t *testing.T) {
	cmd, args := stdioHelperCommand()
	c := NewClient(ClientConfig{
		ServerID:      "shared-stdio",
		TransportType: "stdio",
		Command:       cmd,
		Args:          args,
		PingInterval:  time.Hour,
		Call:          CallSettings{Timeout: 5 * time.Second},
	})
	t.Cleanup(func() { _ = c.Close() })

	ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
	defer cancel()
	if err := c.Connect(ctx); err != nil {
		t.Fatalf("Connect: %v", err)
	}

	s := NewServer(ServerConfig{ToolCallTimeout: 5 * time.Second})
	s.RegisterClient(c)
	session := initializeSession(t, s)

	// Caller A accepts SSE and blocks inside Flush() on the first progress write
	// while the upstream emits > maxQueuedUpstreamNotifications (24) updates.
	recA := &blockingFlushWriter{
		ResponseRecorder: httptest.NewRecorder(),
		firstFlushed:     make(chan struct{}),
		unblock:          make(chan struct{}),
	}
	doneA := make(chan struct{})
	go func() {
		defer close(doneA)
		body, _ := json.Marshal(&Message{
			JSONRPC: "2.0",
			ID:      json.RawMessage(`101`),
			Method:  MethodToolsCall,
			Params:  json.RawMessage(`{"name":"shared-stdio_echo","arguments":{"steps":24,"interval_ms":5,"text":"caller-a-done"},"_meta":{"progressToken":"stall-A"}}`),
		})
		req := httptest.NewRequest(http.MethodPost, "/mcp", strings.NewReader(string(body)))
		req.Header.Set("Content-Type", "application/json")
		req.Header.Set("Accept", "application/json, text/event-stream")
		req.Header.Set("MCP-Session-Id", session)
		s.HandlePost(recA, req)
	}()

	select {
	case <-recA.firstFlushed:
	case <-time.After(3 * time.Second):
		close(recA.unblock)
		t.Fatal("caller A never reached first SSE flush")
	}

	// While caller A's SSE Flush is stalled and upstream continues emitting
	// progress for caller A, caller B on the same shared stdio server MUST
	// complete promptly (shared stdio readLoop is never blocked).
	doneB := make(chan *httptest.ResponseRecorder, 1)
	go func() {
		doneB <- postMCP(t, s, &Message{
			JSONRPC: "2.0",
			ID:      json.RawMessage(`202`),
			Method:  MethodToolsCall,
			Params:  json.RawMessage(`{"name":"shared-stdio_echo","arguments":{"text":"caller-b-ok"}}`),
		}, map[string]string{"MCP-Session-Id": session})
	}()

	select {
	case wB := <-doneB:
		if wB.Code != http.StatusOK || !strings.Contains(wB.Body.String(), "caller-b-ok") {
			close(recA.unblock)
			t.Fatalf("caller B: status=%d body=%q", wB.Code, wB.Body.String())
		}
	case <-time.After(2 * time.Second):
		close(recA.unblock)
		t.Fatal("caller B blocked on shared stdio reader while caller A SSE stream stalled")
	}

	close(recA.unblock)
	select {
	case <-doneA:
	case <-time.After(3 * time.Second):
		t.Fatal("caller A did not finish cleanly after unblocking SSE flush")
	}
	if recA.Code != http.StatusOK || !strings.Contains(recA.Body.String(), "caller-a-done") {
		t.Fatalf("caller A: status=%d body=%q", recA.Code, recA.Body.String())
	}
}
