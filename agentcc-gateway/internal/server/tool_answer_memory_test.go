package server

import (
	"context"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// waitingAnswer needs more for the work on it than what other callers leave for a new one.
var waitingAnswer = strings.Repeat("long answer ", 140_000)

// waitingToolRoutes are those of toolRoutes whose answer takes its part of the memory.
func waitingToolRoutes() (routes []toolRoute) {
	for _, route := range toolRoutes {
		switch route.name {
		case "tools/call", "tools/call on a stream of the upstream", "tools/call on a stream to the client", "resources/read", "prompts/get":
			routes = append(routes, route)
		}
	}
	return routes
}

// limitCalls gives srv's tool calls limit, and at most longest with the waits for memory.
func limitCalls(limit, longest time.Duration) func(*config.Config) {
	return func(cfg *config.Config) {
		cfg.MCP.ToolCallTimeout = limit
		cfg.Server.MaxRequestTimeout = longest
	}
}

func startLimited(t *testing.T, route toolRoute, up *toolUpstream, limit func(*config.Config)) *Server {
	t.Helper()
	if route.name == "tools/call on a stream of the upstream" {
		up.streams = true
	}
	srv := toolGateway(limit)(t, up)
	if route.name == "tools/call on a stream to the client" {
		srv.MCP().SetProtocol(streamAtOnce)
	}
	return srv
}

// toolRecords keeps the last record of a tool call, and counts the usage events.
type toolRecords struct {
	last  atomic.Pointer[mcp.ToolCallRecord]
	usage atomic.Int32
}

func (r *toolRecords) watch(srv *Server) {
	srv.MCP().SetDeps(mcp.Deps{
		Events: func(_ string, event any) {
			if rec, ok := event.(mcp.ToolCallRecord); ok {
				r.last.Store(&rec)
			}
		},
		UsageEvents: func(string, any) { r.usage.Add(1) },
	})
}

// memoryIsFree fails when something still holds a part of m.
func memoryIsFree(t *testing.T, m *answer.Memory) {
	t.Helper()
	fillTexts(t, m)()
	fillWork(t, m)()
}

// The tool has answered in time. For how long its answer then waits is no fault of it.
func TestAToolAnswerMayWaitForMemoryLongerThanItsLimit(t *testing.T) {
	routes := waitingToolRoutes()
	// Measure an uncontended read on this machine so limit and wait stay above
	// reading time under -race or CPU load while wait still exceeds limit.
	baseSrv := startLimited(t, routes[0], &toolUpstream{text: waitingAnswer}, limitCalls(time.Minute, time.Minute))
	baseMem := answer.NewMemory(1)
	baseReq, baseRR, baseStart := routes[0].request(t, baseSrv, t.Context()), httptest.NewRecorder(), time.Now()
	answersTakeMemory(baseMem)(handlerOf(baseSrv, baseReq)).ServeHTTP(baseRR, baseReq)
	baseTook := time.Since(baseStart)
	checkToolAnswer(t, baseRR, waitingAnswer)
	memoryIsFree(t, baseMem)

	limit := max(2*time.Second, 2*baseTook)
	wait := limit + max(500*time.Millisecond, 2*baseTook)
	longest := max(time.Minute, 3*wait)

	for _, route := range routes {
		for name, fill := range map[string]func(*testing.T, *answer.Memory) func(){"text": fillTexts, "work": fillWork} {
			if name == "text" && route.name != "tools/call" {
				continue // each case takes the whole wait
			}
			t.Run(route.name+", "+name, func(t *testing.T) {
				srv := startLimited(t, route, &toolUpstream{text: waitingAnswer}, limitCalls(limit, longest))
				var records toolRecords
				records.watch(srv)
				memory := answer.NewMemory(1)
				r, rr, start := route.request(t, srv, t.Context()), httptest.NewRecorder(), time.Now()
				free := fill(t, memory)
				timer := time.AfterFunc(wait, free)
				defer func() {
					timer.Stop()
					free()
				}()
				var waited time.Duration
				next := http.HandlerFunc(func(w http.ResponseWriter, req *http.Request) {
					handlerOf(srv, req).ServeHTTP(w, req)
					waited = answer.Waited(req.Context(), start)
				})
				answersTakeMemory(memory)(next).ServeHTTP(rr, r)
				took := time.Since(start)
				if took < wait {
					t.Errorf("the answer took no part of the memory: it came after %v", took)
				}
				checkToolAnswer(t, rr, waitingAnswer)
				memoryIsFree(t, memory)
				if !route.unbilled {
					rec := records.last.Load()
					if rec == nil || rec.Outcome != mcp.OutcomeSuccess || records.usage.Load() != 1 {
						t.Errorf("record %+v, %d usage events", rec, records.usage.Load())
					} else if waited <= 0 || rec.LatencyMs-rec.UpstreamLatencyMs < waited.Milliseconds() {
						t.Errorf("record %+v counted memory wait %v as upstream latency (took %v)", rec, waited, took)
					}
				}
			})
		}
	}
}

// slowTool answers a call with the first part of a large answer and then sends nothing.
type slowTool struct {
	*toolUpstream
	ends bool // it closes the connection instead, when gone is closed
	gone chan struct{}
}

func (s *slowTool) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	body, _ := io.ReadAll(r.Body)
	r.Body = io.NopCloser(strings.NewReader(string(body)))
	if !strings.Contains(string(body), `"tools/call"`) {
		s.toolUpstream.ServeHTTP(w, r)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_, _ = io.WriteString(w, `{"jsonrpc":"2.0","id":9,"result":{"content":[{"type":"text","text":"`+largeAnswer)
	w.(http.Flusher).Flush()
	if s.ends {
		<-s.gone
		panic(http.ErrAbortHandler)
	}
	<-r.Context().Done()
}

// toolCalls is what the statistics of the tool count.
func toolCalls(t *testing.T, srv *Server) (calls, failed int64) {
	t.Helper()
	tool, ok := srv.MCP().Registry().ResolveTool("up_get")
	if !ok {
		t.Fatal("no tool")
	}
	return tool.Stats.CallCount.Load(), tool.Stats.ErrorCount.Load()
}

func slowToolGateway(t *testing.T, tool *slowTool, limit func(*config.Config)) *Server {
	t.Helper()
	upstream := httptest.NewServer(tool)
	t.Cleanup(upstream.Close)
	return newMCPTestServer(t, true, func(cfg *config.Config) {
		cfg.MCP.Servers = map[string]config.MCPServerConfig{"up": {Transport: "http", URL: upstream.URL}}
		limit(cfg)
	})
}

// A tool that is slow by itself has its limit, and no more, also when a part of its answer
// has waited.
func TestASlowToolKeepsItsLimit(t *testing.T) {
	const limit, wait = 700 * time.Millisecond, 500 * time.Millisecond
	for name, waits := range map[string]time.Duration{"no wait": 0, "a wait": wait} {
		t.Run(name, func(t *testing.T) {
			srv := slowToolGateway(t, &slowTool{toolUpstream: &toolUpstream{}}, limitCalls(limit, time.Minute))
			memory := answer.NewMemory(1)
			r, rr := mcpRequest(callTool)(t, srv, t.Context()), httptest.NewRecorder()
			start := time.Now()
			if waits > 0 {
				time.AfterFunc(waits, fillTexts(t, memory))
			}
			answersTakeMemory(memory)(handlerOf(srv, r)).ServeHTTP(rr, r)
			if took := time.Since(start); took < limit+waits/2 || took > limit+waits+2*time.Second {
				t.Errorf("the call ended after %v", took)
			}
			if body := rr.Body.String(); strings.Contains(body, "long answer") || !strings.Contains(body, `"upstream_error"`) || strings.Contains(body, `"attribution":"gateway"`) {
				t.Errorf("answer = %.500s", body)
			}
			if calls, failed := toolCalls(t, srv); calls != 1 || failed != 1 {
				t.Errorf("%d calls of the tool, %d failed", calls, failed)
			}
			memoryIsFree(t, memory)
		})
	}
}

// An answer that the gateway has lost is the gateway's failure: the caller can tell it from
// one of the tool, and the call is recorded and charged as one that has reached the tool.
func TestAToolAnswerLostInTheWaitForMemoryIsNoFailureOfTheTool(t *testing.T) {
	for name, test := range map[string]struct {
		longest time.Duration
		waits   time.Duration // 0: until the call ends
		ends    bool
	}{
		"the longest time of a request":               {longest: 12 * time.Second},
		"the longest time of a request, after a wait": {longest: 12 * time.Second, waits: 1500 * time.Millisecond},
		"the server closes":                           {longest: time.Minute, waits: 1500 * time.Millisecond, ends: true},
	} {
		t.Run(name, func(t *testing.T) {
			tool := &slowTool{toolUpstream: &toolUpstream{}, ends: test.ends, gone: make(chan struct{})}
			srv := slowToolGateway(t, tool, limitCalls(time.Second, test.longest))
			var records toolRecords
			records.watch(srv)
			memory := answer.NewMemory(1)
			r, rr, start := mcpRequest(callTool)(t, srv, t.Context()), httptest.NewRecorder(), time.Now()
			free := fillTexts(t, memory)
			if test.waits > 0 {
				time.AfterFunc(test.waits, func() { close(tool.gone); free() })
			}
			ended := make(chan struct{})
			go func() {
				defer close(ended)
				answersTakeMemory(memory)(handlerOf(srv, r)).ServeHTTP(rr, r)
			}()
			waitFor(t, "the call", ended)
			free()
			if took := time.Since(start); took > 7*time.Second {
				t.Errorf("the call ended after %v", took)
			}
			if body := rr.Body.String(); !strings.Contains(body, `"attribution":"gateway"`) || !strings.Contains(body, "may have done") {
				t.Errorf("answer = %d: %.500s", rr.Code, body)
			}
			rec := records.last.Load()
			if rec == nil || rec.Outcome != mcp.OutcomeError || rec.ErrorOrigin != models.OriginGateway || !rec.Dispatched || records.usage.Load() != 1 {
				t.Errorf("record %+v, %d usage events", rec, records.usage.Load())
			}
			if calls, _ := toolCalls(t, srv); calls != 0 {
				t.Error("the statistics of the tool have the call")
			}
			memoryIsFree(t, memory)
		})
	}
}

func TestAWaitingToolCallEndsWithItsCaller(t *testing.T) {
	for _, route := range waitingToolRoutes() {
		for name, fill := range map[string]func(*testing.T, *answer.Memory) func(){"text": fillTexts, "work": fillWork} {
			t.Run(route.name+", "+name, func(t *testing.T) {
				srv := startLimited(t, route, &toolUpstream{text: waitingAnswer}, limitCalls(time.Minute, time.Minute))
				memory := answer.NewMemory(1)
				free := fill(t, memory)
				ctx, leave := context.WithCancel(t.Context())
				r, rr := route.request(t, srv, ctx), httptest.NewRecorder()
				ended := make(chan struct{})
				go func() {
					defer close(ended)
					answersTakeMemory(memory)(handlerOf(srv, r)).ServeHTTP(rr, r)
				}()
				time.Sleep(300 * time.Millisecond) // the answer begins to wait
				leave()
				waitFor(t, "the call whose caller has left", ended)
				if strings.Contains(rr.Body.String(), "long answer") {
					t.Error("the answer did not wait")
				}
				free()
				memoryIsFree(t, memory)
			})
		}
	}
}
