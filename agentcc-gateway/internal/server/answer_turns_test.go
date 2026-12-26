package server

import (
	"context"
	"fmt"
	"net/http"
	"net/http/httptest"
	"runtime"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// answerRoute is a route whose large answers are worked on in turn.
type answerRoute struct{ name, path, body string }

// answerRoutes are the routes for streamingServer: native, and translated.
var answerRoutes = []answerRoute{
	{"chat", "/v1/chat/completions", `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`},
	{"chat over Anthropic", "/v1/chat/completions", `{"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"hi"}]}`},
	{"chat over Google", "/v1/chat/completions", `{"model":"gemini-3.7-flash","messages":[{"role":"user","content":"hi"}]}`},
	{"responses", "/v1/responses", `{"model":"gpt-4o","input":"hi"}`},
	{"messages", "/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":9,"messages":[{"role":"user","content":"hi"}]}`},
	{"messages, translated", "/v1/messages", `{"model":"gpt-4o","max_tokens":9,"messages":[{"role":"user","content":"hi"}]}`},
	{"google", "/v1beta/models/gemini-3.7-flash:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`},
	{"google, translated", "/v1beta/models/gpt-4o:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`},
}

func (r answerRoute) request(ctx context.Context) *http.Request {
	req := httptest.NewRequestWithContext(ctx, http.MethodPost, r.path, strings.NewReader(r.body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("anthropic-version", "2023-06-01")
	return req
}

var largeAnswer = strings.Repeat("long answer ", 10_000)

// otherAnswers are large answers of the routes for newHeldBodyServer, by path.
var otherAnswers = map[string]http.HandlerFunc{
	"/v1/completions": func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, `{"id":"c","object":"text_completion","model":"gpt-3.5-turbo-instruct","choices":[{"index":0,"text":"`+largeAnswer+`","finish_reason":"stop"}]}`)
	},
	"/v1/embeddings": func(w http.ResponseWriter, _ *http.Request) {
		fmt.Fprint(w, `{"object":"list","model":"text-embedding-3-small","data":[{"object":"embedding","index":0,"embedding":[`+strings.Repeat("0.123456789,", 12_000)+`0.1]}]}`)
	},
}

func otherRequest(path string) *http.Request {
	return heldBodyRequest(path, heldBodyKey, strings.NewReader(strings.Replace(lineRoutes[path], "TEXT", "hi", 1)))
}

// keepPlaces lets no place of srv come back before the work in it ends. Call it before
// the first request.
func keepPlaces(srv *Server) *Server {
	srv.bodyLine.AnswerHold = time.Hour
	return srv
}

// takeEveryPlace leaves no place for an answer until the function it returns is called.
func takeEveryPlace(t *testing.T, srv *Server) (leave func()) {
	t.Helper()
	turn := srv.bodyLine.AnswerTurns(t.Context())
	var taken []func()
	done := make(chan struct{})
	go func() {
		defer close(done)
		for range runtime.GOMAXPROCS(0) {
			taken = append(taken, turn(1))
		}
	}()
	select {
	case <-done:
	case <-time.After(10 * time.Second):
		t.Error("the gateway holds a place while it waits")
	}
	return func() {
		for _, leave := range taken {
			leave()
		}
	}
}

// answered is what the provider of a test has sent in full.
func answered(t *testing.T, reply http.Handler) (url string, sent chan struct{}) {
	sent = make(chan struct{}, 16)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		reply.ServeHTTP(w, r)
		if r.Method == http.MethodPost {
			sent <- struct{}{}
		}
	}))
	t.Cleanup(upstream.Close)
	return upstream.URL, sent
}

func waitFor(t *testing.T, what string, done <-chan struct{}) {
	t.Helper()
	select {
	case <-done:
	case <-time.After(20 * time.Second):
		t.Fatalf("no end of: %s", what)
	}
}

// checkTurns sends r while no place is free. With a large answer it ends only after a
// place is free, and with a small one before that.
func checkTurns(t *testing.T, srv *Server, r *http.Request, sent <-chan struct{}, large bool) {
	t.Helper()
	leave := takeEveryPlace(t, srv)
	rr, ended := httptest.NewRecorder(), make(chan struct{})
	go func() {
		defer close(ended)
		srv.httpServer.Handler.ServeHTTP(rr, r)
	}()
	waitFor(t, "the answer of the provider", sent)
	if large {
		select {
		case <-ended:
			t.Errorf("an answer of %d bytes did not wait: %d %.200s", rr.Body.Len(), rr.Code, rr.Body)
		case <-time.After(100 * time.Millisecond):
		}
		leave()
	}
	waitFor(t, "the request", ended)
	if !large {
		leave()
	}
	if rr.Code != http.StatusOK || rr.Body.Len() > len(largeAnswer) != large {
		t.Errorf("answer = %d, %d bytes: %.200s", rr.Code, rr.Body.Len(), rr.Body)
	}
}

func TestLargeAnswersWaitForTheirTurnOnEveryRoute(t *testing.T) {
	oneAtATime(t)
	for _, large := range []bool{true, false} {
		reply := "short"
		if large {
			reply = largeAnswer
		}
		url, sent := answered(t, &dialectUpstream{reply: reply})
		srv := keepPlaces(streamingServer(t, url))
		for _, route := range answerRoutes {
			t.Run(fmt.Sprintf("%s, large %v", route.name, large), func(t *testing.T) {
				checkTurns(t, srv, route.request(t.Context()), sent, large)
			})
		}
	}
	for path, answer := range otherAnswers { // with a line that is off for bodies
		t.Run(path, func(t *testing.T) {
			url, sent := answered(t, answer)
			srv := keepPlaces(newHeldBodyServer(t, url, func(cfg *config.Config) { cfg.Server.MaxWaitingBodies = 0 }))
			checkTurns(t, srv, otherRequest(path), sent, true)
		})
	}
}

// placeProbe is a check on the answer, and the client: each finds every place free.
type placeProbe struct {
	*httptest.ResponseRecorder
	probe func()
	runs  atomic.Int32
}

func (p *placeProbe) Name() string  { return "probe" }
func (p *placeProbe) Priority() int { return 100 }
func (p *placeProbe) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (p *placeProbe) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	p.runs.Add(1)
	p.probe()
	return pipeline.ResultContinue()
}
func (p *placeProbe) Write(b []byte) (int, error) {
	p.runs.Add(1)
	p.probe()
	return p.ResponseRecorder.Write(b)
}

// Nothing that the gateway waits for keeps a place: not the provider, not a check on
// the answer, and not the client.
func TestNoPlaceIsHeldWhileTheGatewayWaits(t *testing.T) {
	oneAtATime(t)
	probe := &placeProbe{}
	upstream := &dialectUpstream{reply: largeAnswer}
	url, _ := answered(t, http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			w.WriteHeader(http.StatusOK)
			w.(http.Flusher).Flush() // the gateway reads the answer now
			probe.probe()
		}
		upstream.ServeHTTP(w, r)
	}))
	srv := keepPlaces(streamingServer(t, url, probe))
	probe.probe = func() { takeEveryPlace(t, srv)() }
	for _, route := range answerRoutes {
		t.Run(route.name, func(t *testing.T) {
			probe.ResponseRecorder = httptest.NewRecorder()
			probe.runs.Store(0)
			srv.httpServer.Handler.ServeHTTP(probe, route.request(t.Context()))
			if probe.Code != http.StatusOK || probe.Body.Len() < len(largeAnswer) || probe.runs.Load() < 2 {
				t.Errorf("answer = %d, %d bytes, %d checks", probe.Code, probe.Body.Len(), probe.runs.Load())
			}
		})
	}
	for path, answer := range otherAnswers {
		t.Run(path, func(t *testing.T) {
			url, _ := answered(t, answer)
			srv := keepPlaces(newHeldBodyServer(t, url, nil))
			client := &placeProbe{ResponseRecorder: httptest.NewRecorder(), probe: func() { takeEveryPlace(t, srv)() }}
			srv.httpServer.Handler.ServeHTTP(client, otherRequest(path))
			if client.Code != http.StatusOK || client.Body.Len() < len(largeAnswer) || client.runs.Load() == 0 {
				t.Errorf("answer = %d, %d bytes, %d writes", client.Code, client.Body.Len(), client.runs.Load())
			}
		})
	}
}

// An answer whose caller leaves while it waits is worked on in its turn, and its usage
// counts.
func TestAnAnswerIsCountedWhenItsCallerLeavesTheLine(t *testing.T) {
	oneAtATime(t)
	for _, route := range answerRoutes {
		t.Run(route.name, func(t *testing.T) {
			capture := &capturePlugin{}
			url, sent := answered(t, &dialectUpstream{reply: largeAnswer})
			srv := keepPlaces(streamingServer(t, url, capture))
			leave := takeEveryPlace(t, srv)
			ctx, cancel := context.WithCancel(t.Context())
			ended := make(chan struct{})
			go func() {
				defer close(ended)
				srv.httpServer.Handler.ServeHTTP(httptest.NewRecorder(), route.request(ctx))
			}()
			waitFor(t, "the answer of the provider", sent)
			time.Sleep(300 * time.Millisecond) // the gateway has read it
			cancel()
			select {
			case <-ended:
				t.Error("the request ended before the turn of its answer")
			case <-time.After(100 * time.Millisecond):
			}
			leave()
			waitFor(t, "the request", ended)
			if usage := capture.usage.Load(); usage == nil || usage.TotalTokens != 8 || capture.runs.Load() != 1 {
				t.Errorf("usage = %+v after %d runs, want 8 tokens once", usage, capture.runs.Load())
			}
			takeEveryPlace(t, srv)()
		})
	}
}
