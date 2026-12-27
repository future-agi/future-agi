package server

import (
	"bufio"
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	agentcca2a "github.com/futureagi/agentcc-gateway/internal/a2a"
	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/batch/batchtest"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/mcp"
	"github.com/futureagi/agentcc-gateway/internal/mcp/protocol"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// toolRoute is a way to a large answer of an MCP server that is worked on in turn, in
// so many steps. start is its gateway in front of up, and request a call to it.
type toolRoute struct {
	name     string
	steps    int
	start    func(t *testing.T, up *toolUpstream) *Server
	request  func(t *testing.T, srv *Server, ctx context.Context) *http.Request
	unbilled bool // no tool runs: the call has no budget and no record
	listed   bool // the gateway has the answer before the call
}

const callTool = `"method":"tools/call","params":{"name":"up_get","arguments":{}}`

// streamAtOnce answers each call on a stream.
var streamAtOnce = protocol.Settings{StreamAfter: time.Nanosecond}

var toolRoutes = []toolRoute{
	{name: "tools/call", steps: 5, start: toolGateway(nil), request: mcpRequest(callTool)},
	{name: "tools/call with a guard", steps: 6, start: toolGateway(func(cfg *config.Config) {
		cfg.MCP.Guardrails.Enabled, cfg.MCP.Guardrails.ValidateOutputs = true, true
	}), request: mcpRequest(callTool)},
	{name: "tools/call on a stream of the upstream", steps: 5, start: func(t *testing.T, up *toolUpstream) *Server {
		up.streams = true
		return toolGateway(nil)(t, up)
	}, request: mcpRequest(callTool)},
	{name: "tools/call on a stream to the client", steps: 6, start: func(t *testing.T, up *toolUpstream) *Server {
		srv := toolGateway(nil)(t, up)
		srv.MCP().SetProtocol(streamAtOnce)
		return srv
	}, request: mcpRequest(callTool)},
	{name: "tools/call over HTTP+SSE", steps: 4, start: toolGateway(func(cfg *config.Config) {
		cfg.MCP.Servers["up"] = config.MCPServerConfig{Transport: "sse", URL: cfg.MCP.Servers["up"].URL}
	}), request: mcpRequest(callTool)},
	{name: "tools/call over stdio", steps: 3, start: toolGateway(func(cfg *config.Config) {
		cfg.MCP.Servers["up"] = config.MCPServerConfig{Transport: "stdio", Command: os.Args[0],
			Args: []string{"-test.run=^TestToolOverStdioFixture$", "--", cfg.MCP.Servers["up"].URL}}
	}), request: mcpRequest(callTool)},
	{name: "resources/read", steps: 5, start: toolGateway(nil), unbilled: true,
		request: mcpRequest(`"method":"resources/read","params":{"uri":"file:///a"}`)},
	{name: "prompts/get", steps: 5, start: toolGateway(nil), unbilled: true,
		request: mcpRequest(`"method":"prompts/get","params":{"name":"up_p"}`)},
	{name: "tools/list", steps: 1, start: toolGateway(nil), unbilled: true, listed: true,
		request: mcpRequest(`"method":"tools/list"`)},
	{name: "the test of a tool", steps: 5, start: adminGateway(""), request: adminRequest},
	{name: "the test of a tool on the admin listener", steps: 5, start: adminGateway("127.0.0.1:0"), request: adminRequest},
	{name: "chat with an agent", steps: 6, start: agentGateway, unbilled: true, request: func(_ *testing.T, _ *Server, ctx context.Context) *http.Request {
		return jsonRequest(ctx, "/v1/chat/completions", `{"model":"a2a/up","messages":[{"role":"user","content":"hi"}]}`)
	}},
	{name: "chat with an agent on a stream", steps: 5, start: agentGateway, unbilled: true, request: func(_ *testing.T, _ *Server, ctx context.Context) *http.Request {
		return jsonRequest(ctx, "/v1/chat/completions", `{"model":"a2a/up","stream":true,"messages":[{"role":"user","content":"hi"}]}`)
	}},
	{name: "a task", steps: 7, start: agentGateway, unbilled: true, request: taskRequest},
	{name: "a task in Redis", steps: 8, start: agentGatewayWithRedis, unbilled: true, request: taskRequest},
	{name: "tasks/get", steps: 1, start: agentGateway, unbilled: true, listed: true, request: storedTaskRequest("tasks/get")},
	{name: "tasks/get from Redis", steps: 2, start: agentGatewayWithRedis, unbilled: true, listed: true, request: storedTaskRequest("tasks/get")},
	{name: "tasks/cancel in Redis", steps: 2, start: agentGatewayWithRedis, unbilled: true, listed: true, request: storedTaskRequest("tasks/cancel")},
}

func taskRequest(_ *testing.T, _ *Server, ctx context.Context) *http.Request {
	return jsonRequest(ctx, "/a2a", sendTask(""))
}

// storedTaskRequest is a call of method for a task that is done.
func storedTaskRequest(method string) func(*testing.T, *Server, context.Context) *http.Request {
	return func(t *testing.T, srv *Server, ctx context.Context) *http.Request {
		id := taskID(t, serve(srv, http.MethodPost, "/a2a", sendTask(""), ""))
		return jsonRequest(ctx, "/a2a", `{"jsonrpc":"2.0","id":2,"method":"`+method+`","params":{"taskId":"`+id+`"}}`)
	}
}

// toolUpstream is an MCP server that answers with text, as JSON, on a stream, or on the
// stream of an HTTP+SSE client. It calls begun when the gateway waits for the rest of the
// answer.
type toolUpstream struct {
	text    string
	streams bool
	begun   func()
	events  chan string // for the HTTP+SSE client
}

func (u *toolUpstream) ServeHTTP(w http.ResponseWriter, r *http.Request) {
	if strings.HasPrefix(r.URL.Path, "/v1/") {
		if r.Method == http.MethodPost && u.begun != nil {
			w.WriteHeader(http.StatusOK)
			w.(http.Flusher).Flush()
			u.begun()
		}
		(&dialectUpstream{reply: u.text}).ServeHTTP(w, r)
		return
	}
	if r.Method == http.MethodGet {
		if u.events == nil {
			w.WriteHeader(http.StatusMethodNotAllowed)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprint(w, "event: endpoint\ndata: /\n\n")
		for {
			w.(http.Flusher).Flush()
			select {
			case event := <-u.events:
				fmt.Fprint(w, event)
			case <-r.Context().Done():
				return
			}
		}
	}
	var call mcp.Message
	body, _ := io.ReadAll(r.Body)
	if json.Unmarshal(body, &call) != nil || call.IsNotification() {
		w.WriteHeader(http.StatusAccepted)
		return
	}
	result, large := `{}`, true
	switch call.Method {
	case mcp.MethodToolsCall:
		result = `{"content":[{"type":"text","text":"` + u.text + `"}]}`
		if bytes.Contains(call.Params, []byte(`"small"`)) {
			result = `{"content":[{"type":"text","text":"short"}]}`
		}
	case mcp.MethodResourcesRead:
		result = `{"contents":[{"uri":"file:///a","text":"` + u.text + `"}]}`
	case mcp.MethodPromptsGet:
		result = `{"messages":[{"role":"user","content":{"type":"text","text":"` + u.text + `"}}]}`
	case agentcca2a.MethodMessageSend:
		result = `{"id":"t","status":{"state":"completed"},"artifacts":[{"parts":[{"type":"text","text":"` + u.text + `"}]}]}`
	default:
		large = false
	}
	switch call.Method {
	case mcp.MethodInitialize:
		result = `{"protocolVersion":"2025-11-25","capabilities":{"tools":{},"resources":{},"prompts":{}},"serverInfo":{"name":"up","version":"1"}}`
	case mcp.MethodToolsList:
		result = `{"tools":[{"name":"get","description":"` + u.text + `","inputSchema":{"type":"object"}}]}`
	case mcp.MethodResourcesList:
		result = `{"resources":[{"uri":"file:///a","name":"a"}]}`
	case mcp.MethodPromptsList:
		result = `{"prompts":[{"name":"p"}]}`
	}
	message := fmt.Sprintf(`{"jsonrpc":"2.0","id":%s,"result":%s}`, call.ID, result)
	wait := func() {
		if large && u.begun != nil {
			w.(http.Flusher).Flush()
			u.begun()
		}
	}
	switch {
	case u.events != nil:
		w.WriteHeader(http.StatusAccepted)
		wait()
		u.events <- "data: " + message + "\n\n"
	case u.streams && large:
		w.Header().Set("Content-Type", "text/event-stream")
		wait()
		fmt.Fprintf(w, "data: %s\n\n", message)
	default:
		w.Header().Set("Content-Type", "application/json")
		wait()
		fmt.Fprint(w, message)
	}
}

// TestToolOverStdioFixture is the child of a stdio server. It passes each message on to
// the toolUpstream of its last argument.
func TestToolOverStdioFixture(t *testing.T) {
	if len(os.Args) < 2 || os.Args[len(os.Args)-2] != "--" {
		t.Skip("runs as a child only")
	}
	for in := bufio.NewScanner(os.Stdin); in.Scan(); {
		resp, err := http.Post(os.Args[len(os.Args)-1], "application/json", bytes.NewReader(in.Bytes()))
		if err != nil {
			os.Exit(2)
		}
		if line, _ := io.ReadAll(resp.Body); len(line) > 0 {
			fmt.Println(string(line))
		}
		resp.Body.Close()
	}
	os.Exit(0)
}

func toolGateway(change func(*config.Config)) func(*testing.T, *toolUpstream) *Server {
	return func(t *testing.T, up *toolUpstream) *Server {
		upstream := httptest.NewServer(up)
		t.Cleanup(upstream.Close)
		return keepPlaces(newMCPTestServer(t, true, func(cfg *config.Config) {
			cfg.MCP.Servers = map[string]config.MCPServerConfig{"up": {Transport: "http", URL: upstream.URL}}
			if change != nil {
				change(cfg)
			}
			if cfg.MCP.Servers["up"].Transport == "sse" {
				up.events = make(chan string, 16)
			}
		}))
	}
}

// agentGateway has up as the agent of chats, and as the provider of the model of tasks.
func agentGateway(t *testing.T, up *toolUpstream) *Server {
	return startAgentGateway(t, up, "")
}

// agentGatewayWithRedis keeps its tasks in Redis.
func agentGatewayWithRedis(t *testing.T, up *toolUpstream) *Server {
	addr := os.Getenv("TEST_REDIS_ADDR")
	if addr == "" {
		t.Skip("TEST_REDIS_ADDR required")
	}
	client, prefix := batchtest.RedisNamespace(t, addr)
	return startAgentGateway(t, up, prefix, client)
}

func startAgentGateway(t *testing.T, up *toolUpstream, prefix string, redis ...*redisstate.Client) *Server {
	upstream := httptest.NewServer(up)
	t.Cleanup(upstream.Close)
	return keepPlaces(newMCPTestServer(t, false, func(cfg *config.Config) {
		cfg.A2A.Enabled = true
		cfg.A2A.Agents = map[string]config.A2AAgentConfig{"up": {URL: upstream.URL}}
		cfg.Providers["openai"] = config.ProviderConfig{BaseURL: upstream.URL, APIFormat: "openai", Models: []string{"gpt-4o"}}
		if prefix != "" {
			cfg.Redis.Prefix = prefix
		}
	}, redis...))
}

// sendTask is a message/send with configuration.
func sendTask(configuration string) string {
	return `{"jsonrpc":"2.0","id":1,"method":"message/send","params":{"message":{"role":"user","parts":[{"type":"text","text":"hi"}]},"metadata":{"model":"gpt-4o"}` + configuration + `}}`
}

func taskID(t *testing.T, rr *httptest.ResponseRecorder) string {
	t.Helper()
	var task agentcca2a.Task
	if err := json.Unmarshal(a2aDecode(t, rr).Result, &task); err != nil || task.ID == "" {
		t.Fatalf("no task in %d %.300s", rr.Code, rr.Body)
	}
	return task.ID
}

func jsonRequest(ctx context.Context, path, body string) *http.Request {
	req := httptest.NewRequestWithContext(ctx, http.MethodPost, path, strings.NewReader(body))
	req.Header.Set("Content-Type", "application/json")
	return req
}

// adminGateway has the admin routes on a listener of their own when addr is not empty.
func adminGateway(addr string) func(*testing.T, *toolUpstream) *Server {
	return func(t *testing.T, up *toolUpstream) *Server {
		srv := toolGateway(func(cfg *config.Config) { cfg.Admin.ListenAddr = addr })(t, up)
		withMCPTestTenancy(t, srv)
		srv.MCP().Registry().SetStaticOrg(mcpTestStaticOrg)
		return srv
	}
}

func adminRequest(_ *testing.T, _ *Server, ctx context.Context) *http.Request {
	req := jsonRequest(ctx, "/-/mcp/test", `{"org_id":"`+mcpTestStaticOrg+`","name":"up_get","arguments":{}}`)
	req.Header.Set("Authorization", "Bearer mcp-admin")
	return req
}

// mcpRequest is a call of an MCP client that has a session and reads a stream too.
func mcpRequest(call string) func(*testing.T, *Server, context.Context) *http.Request {
	return func(t *testing.T, srv *Server, ctx context.Context) *http.Request {
		t.Helper()
		opened := serve(srv, http.MethodPost, "/mcp", `{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-11-25","capabilities":{},"clientInfo":{"name":"t","version":"1"}}}`, "")
		req := jsonRequest(ctx, "/mcp", `{"jsonrpc":"2.0","id":2,`+call+`}`)
		req.Header.Set("Accept", "application/json, text/event-stream")
		req.Header.Set("MCP-Session-Id", opened.Header().Get("MCP-Session-Id"))
		return req
	}
}

// handlerOf is the listener of srv for r.
func handlerOf(srv *Server, r *http.Request) http.Handler {
	if strings.HasPrefix(r.URL.Path, "/-/") {
		return srv.AdminHandler()
	}
	return srv.httpServer.Handler
}

// askedTurns returns ctx for a request to srv, and what gets a value each time that the
// request asks for a turn.
func askedTurns(ctx context.Context, srv *Server) (context.Context, <-chan struct{}) {
	asked, turn := make(chan struct{}, 64), srv.bodyLine.AnswerTurns(ctx)
	return answer.WithTurns(ctx, func(size int) func() {
		asked <- struct{}{}
		return turn(size)
	}), asked
}

// serveTool sends r to srv, and closes ended after the last byte of the answer.
func serveTool(srv *Server, w http.ResponseWriter, r *http.Request) (ended chan struct{}) {
	ended = make(chan struct{})
	go func() {
		defer close(ended)
		handlerOf(srv, r).ServeHTTP(w, r)
	}()
	return ended
}

func checkToolAnswer(t *testing.T, rr *httptest.ResponseRecorder, text string) {
	t.Helper()
	if rr.Code != http.StatusOK || !strings.Contains(rr.Body.String(), text) {
		t.Errorf("answer = %d, %d bytes: %.300s", rr.Code, rr.Body.Len(), rr.Body)
	}
}

// Without one of the steps the number of turns is lower. A small answer takes none.
func TestTheStepsOfALargeToolAnswer(t *testing.T) {
	for _, route := range toolRoutes {
		for text, want := range map[string]int{largeAnswer: route.steps, "short": 0} {
			t.Run(fmt.Sprintf("%s, %d turns", route.name, want), func(t *testing.T) {
				srv := route.start(t, &toolUpstream{text: text})
				var turns atomic.Int32
				rr := httptest.NewRecorder()
				r := route.request(t, srv, countTurns(t.Context(), &turns))
				handlerOf(srv, r).ServeHTTP(rr, r)
				checkToolAnswer(t, rr, text)
				if int(turns.Load()) != want {
					t.Errorf("%d turns, want %d", turns.Load(), want)
				}
			})
		}
	}
}

func TestLargeToolAnswersWaitForTheirTurn(t *testing.T) {
	oneAtATime(t)
	for _, route := range toolRoutes {
		t.Run(route.name, func(t *testing.T) {
			srv := route.start(t, &toolUpstream{text: largeAnswer})
			ctx, asked := askedTurns(t.Context(), srv)
			r, rr := route.request(t, srv, ctx), httptest.NewRecorder()
			leave := takeEveryPlace(t, srv)
			ended := serveTool(srv, rr, r)
			waitFor(t, "the answer that asks for its turn", asked)
			if strings.Contains(rr.Body.String(), "long answer") {
				t.Error("the client got the answer before its turn")
			}
			leave()
			waitFor(t, "the request", ended)
			checkToolAnswer(t, rr, largeAnswer)
		})
	}
}

// waitProbe is the client, the upstream, and all that the gateway calls beside a tool.
// It calls probe each time that the gateway waits for one of them.
type waitProbe struct {
	*httptest.ResponseRecorder
	probe            func()
	records, charges atomic.Int32
	mu               sync.Mutex
	waits            map[string]bool
}

func (p *waitProbe) wait(what string) {
	p.mu.Lock()
	defer p.mu.Unlock()
	if p.waits == nil {
		p.waits = map[string]bool{}
	}
	p.waits[what] = true
	if p.probe != nil {
		p.probe()
	}
}

func (p *waitProbe) Write(b []byte) (int, error) {
	p.wait("client")
	return p.ResponseRecorder.Write(b)
}

func (p *waitProbe) Hold(*mcp.CallContext, int64) (mcp.BudgetHold, *mcp.Denial) {
	p.wait("budget")
	return p, nil
}
func (p *waitProbe) Settle(int64) { p.wait("charge"); p.charges.Add(1) }
func (p *waitProbe) Void()        { p.wait("void") }

// Observe also reports a call whose listener gave it no turns.
func (p *waitProbe) Observe(cc *mcp.CallContext) {
	p.wait("stats")
	if answer.WithTurns(cc.Context(), nil) != cc.Context() {
		p.wait("a call without turns")
	}
}

func (p *waitProbe) record(kind string, _ any) {
	p.wait("record")
	if kind == mcp.EventKindToolCall {
		p.records.Add(1)
	}
}

// watch makes p what srv calls beside a tool.
func (p *waitProbe) watch(srv *Server) {
	if srv.MCP() == nil {
		return
	}
	srv.MCP().SetDeps(mcp.Deps{Events: p.record, ToolBudget: p, ToolStats: p})
}

// Nothing that the gateway waits for keeps a place, and no step takes a turn in the turn
// of another: with one place left, each gets its turn.
func TestNoPlaceIsHeldWhileAToolCallWaits(t *testing.T) {
	oneAtATime(t)
	for _, route := range toolRoutes {
		t.Run(route.name, func(t *testing.T) {
			up := &toolUpstream{text: largeAnswer}
			srv := route.start(t, up)
			probe := &waitProbe{ResponseRecorder: httptest.NewRecorder(), probe: func() { takeEveryPlace(t, srv)() }}
			probe.watch(srv)
			r := route.request(t, srv, t.Context())
			up.begun = func() { probe.wait("upstream") }
			waitFor(t, "the request", serveTool(srv, probe, r))
			checkToolAnswer(t, probe.ResponseRecorder, largeAnswer)
			for what, want := range map[string]bool{"client": true, "upstream": !route.listed, "budget": !route.unbilled, "charge": !route.unbilled,
				"record": !route.unbilled, "stats": !route.unbilled, "a call without turns": false} {
				if probe.waits[what] != want {
					t.Errorf("waited for: %s = %v, want %v", what, !want, want)
				}
			}

			up.begun, probe.probe, probe.ResponseRecorder = nil, nil, httptest.NewRecorder()
			leave := srv.bodyLine.AnswerTurns(t.Context())(1)
			defer leave()
			waitFor(t, "the request with one place", serveTool(srv, probe, route.request(t, srv, t.Context())))
			checkToolAnswer(t, probe.ResponseRecorder, largeAnswer)
		})
	}
}

// An answer whose caller leaves while it waits is worked on in its turn, recorded once
// and charged once.
func TestAToolAnswerIsChargedWhenItsCallerLeavesTheLine(t *testing.T) {
	oneAtATime(t)
	for _, route := range toolRoutes {
		t.Run(route.name, func(t *testing.T) {
			srv := route.start(t, &toolUpstream{text: largeAnswer})
			seen := &waitProbe{ResponseRecorder: httptest.NewRecorder()}
			seen.watch(srv)
			ctx, cancel := context.WithCancel(t.Context())
			ctx, asked := askedTurns(ctx, srv)
			r := route.request(t, srv, ctx)
			leave := takeEveryPlace(t, srv)
			ended := serveTool(srv, seen, r)
			waitFor(t, "the answer that asks for its turn", asked)
			cancel()
			if seen.records.Load()+seen.charges.Load() != 0 {
				t.Error("the call ended before the turn of its answer")
			}
			leave()
			waitFor(t, "the request", ended)
			want := int32(1)
			if route.unbilled {
				want = 0
			}
			if seen.records.Load() != want || seen.charges.Load() != want {
				t.Errorf("%d records and %d charges, want %d of each", seen.records.Load(), seen.charges.Load(), want)
			}
		})
	}
}

// The run of a task that outlives its request takes the turns of that request, and the
// answer to the request takes none.
func TestATaskThatRunsOnTakesTheTurnsOfItsRequest(t *testing.T) {
	srv := agentGateway(t, &toolUpstream{text: largeAnswer})
	var turns atomic.Int32
	ctx, cancel := context.WithCancel(countTurns(t.Context(), &turns))
	rr := httptest.NewRecorder()
	srv.httpServer.Handler.ServeHTTP(rr, jsonRequest(ctx, "/a2a", sendTask(`,"configuration":{"returnImmediately":true}`)))
	cancel()
	id := taskID(t, rr)
	if err := srv.a2aServer.Drain(t.Context()); err != nil {
		t.Fatal(err)
	}
	if turns.Load() != 6 {
		t.Errorf("%d turns, want 6", turns.Load())
	}
	done := serve(srv, http.MethodPost, "/a2a", `{"jsonrpc":"2.0","id":2,"method":"tasks/get","params":{"taskId":"`+id+`"}}`, "")
	checkToolAnswer(t, done, largeAnswer)
}

// A large answer that waits for its turn does not hold up a small one on the same
// connection.
func TestASmallToolAnswerPassesALargeOneThatWaits(t *testing.T) {
	oneAtATime(t)
	for _, route := range toolRoutes {
		if !strings.HasPrefix(route.name, "tools/call") {
			continue
		}
		t.Run(route.name, func(t *testing.T) {
			srv := route.start(t, &toolUpstream{text: largeAnswer})
			ctx, asked := askedTurns(t.Context(), srv)
			large := route.request(t, srv, ctx)
			small := mcpRequest(strings.Replace(callTool, "{}", `{"small":true}`, 1))(t, srv, t.Context())
			leave := takeEveryPlace(t, srv)
			ended := serveTool(srv, httptest.NewRecorder(), large)
			waitFor(t, "the large answer that asks for its turn", asked)
			rr := httptest.NewRecorder()
			waitFor(t, "the small call", serveTool(srv, rr, small))
			checkToolAnswer(t, rr, "short")
			leave()
			waitFor(t, "the large call", ended)
		})
	}
}
