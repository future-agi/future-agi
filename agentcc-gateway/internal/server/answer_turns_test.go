package server

import (
	"context"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"runtime"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
)

// answerRoute is a route whose large answers are worked on in turn, in so many steps:
// count the entries, decode, read what the checks need, encode, and on some routes more.
type answerRoute struct {
	name, path, body string
	steps            int
}

// answerRoutes are the routes for streamingServer: native, and translated.
var answerRoutes = []answerRoute{
	{"chat", "/v1/chat/completions", `{"model":"gpt-4o","messages":[{"role":"user","content":"hi"}]}`, 4},
	{"chat over Anthropic", "/v1/chat/completions", `{"model":"claude-sonnet-5-5","messages":[{"role":"user","content":"hi"}]}`, 4},
	{"chat over Google", "/v1/chat/completions", `{"model":"gemini-3.7-flash","messages":[{"role":"user","content":"hi"}]}`, 4},
	{"responses", "/v1/responses", `{"model":"gpt-4o","input":"hi"}`, 5},
	{"messages", "/v1/messages", `{"model":"claude-sonnet-5-5","max_tokens":9,"messages":[{"role":"user","content":"hi"}]}`, 4},
	{"messages, translated", "/v1/messages", `{"model":"gpt-4o","max_tokens":9,"messages":[{"role":"user","content":"hi"}]}`, 4},
	{"google", "/v1beta/models/gemini-3.7-flash:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, 4},
	{"google, translated", "/v1beta/models/gpt-4o:generateContent", `{"contents":[{"role":"user","parts":[{"text":"hi"}]}]}`, 4},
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

// countTurns returns ctx for a request that never waits, and counts its turns in n.
func countTurns(ctx context.Context, n *atomic.Int32) context.Context {
	return answer.WithTurns(ctx, func(int) func() { n.Add(1); return func() {} })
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
	for path, reply := range otherAnswers { // with a line that is off for bodies
		t.Run(path, func(t *testing.T) {
			url, sent := answered(t, reply)
			srv := keepPlaces(newHeldBodyServer(t, url, func(cfg *config.Config) { cfg.Server.MaxWaitingBodies = 0 }))
			checkTurns(t, srv, otherRequest(path), sent, true)
		})
	}
}

// Every step takes a turn of its own: without one of them the number is lower.
func TestTheStepsOfALargeAnswer(t *testing.T) {
	check := func(t *testing.T, srv *Server, request func(ctx context.Context) *http.Request, large bool, want int) {
		t.Helper()
		var n atomic.Int32
		rr := httptest.NewRecorder()
		srv.httpServer.Handler.ServeHTTP(rr, request(countTurns(t.Context(), &n)))
		if !large {
			want = 0
		}
		if rr.Code != http.StatusOK || int(n.Load()) != want {
			t.Errorf("large %v: %d turns, want %d; answer %d %.200s", large, n.Load(), want, rr.Code, rr.Body)
		}
	}
	for reply, large := range map[string]bool{largeAnswer: true, "short": false} {
		url, _ := answered(t, &dialectUpstream{reply: reply})
		srv := streamingServer(t, url)
		for _, route := range answerRoutes {
			t.Run(route.name, func(t *testing.T) { check(t, srv, route.request, large, route.steps) })
		}
		t.Run("messages with a fallback", func(t *testing.T) {
			host := startMessagesHost(t, func(model string, _ int, stream bool) (int, string) {
				return http.StatusOK, strings.Replace(chainAnswer(model, stream), `"ok"`, `"`+reply+`"`, 1)
			})
			srv := chainGateway(t, host, host, r7StartUpstream(t, nil), `"model_fallbacks":{"org-model":["org-model-2"]}`)
			check(t, srv, func(ctx context.Context) *http.Request {
				req := httptest.NewRequestWithContext(ctx, http.MethodPost, "/v1/messages", strings.NewReader(fmt.Sprintf(claudeCodeBody, "org-model", false)))
				req.Header.Set("x-api-key", r7CustA)
				req.Header.Set("Content-Type", "application/json")
				req.Header.Set("anthropic-version", "2023-06-01")
				return req
			}, large, 6)
		})
	}
	for path, want := range map[string]int{"/v1/completions": 4, "/v1/embeddings": 3} {
		t.Run(path, func(t *testing.T) {
			url, _ := answered(t, otherAnswers[path])
			check(t, newHeldBodyServer(t, url, nil), func(ctx context.Context) *http.Request { return otherRequest(path).WithContext(ctx) }, true, want)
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
	for path, reply := range otherAnswers {
		t.Run(path, func(t *testing.T) {
			url, _ := answered(t, reply)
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
			url, _ := answered(t, &dialectUpstream{reply: largeAnswer})
			srv := keepPlaces(streamingServer(t, url, capture))
			leave := takeEveryPlace(t, srv)
			asked := make(chan struct{}, 16)
			turn := srv.bodyLine.AnswerTurns(t.Context())
			ctx, cancel := context.WithCancel(answer.WithTurns(t.Context(), func(size int) func() {
				asked <- struct{}{}
				return turn(size)
			}))
			ended := make(chan struct{})
			go func() {
				defer close(ended)
				srv.httpServer.Handler.ServeHTTP(httptest.NewRecorder(), route.request(ctx))
			}()
			waitFor(t, "the answer that asks for its turn", asked)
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

// An answer that waits for its turn when the gateway stops is decoded and charged at its
// own price, also after the stop has ended the calls. Only one that gets no turn in the
// time of the stop keeps the mark of its call.
func TestAWaitingAnswerIsSettledWhenTheGatewayStops(t *testing.T) {
	for _, tc := range []struct {
		name        string
		stop, grace time.Duration
		free        func(s *Server) <-chan struct{} // when the places are given back
		marks       int64
	}{
		{"a turn before the calls end", 10 * time.Second, 10 * time.Second, func(s *Server) <-chan struct{} {
			begun := make(chan struct{})
			go func() {
				defer close(begun)
				for stopping := false; !stopping; time.Sleep(time.Millisecond) {
					s.lifecycle.Lock()
					stopping = s.shuttingDown
					s.lifecycle.Unlock()
				}
			}()
			return begun
		}, 0},
		{"a turn after the calls end", 50 * time.Millisecond, 10 * time.Second, func(s *Server) <-chan struct{} { return s.reqBaseCtx.Done() }, 0},
		{"no turn", 50 * time.Millisecond, 100 * time.Millisecond, func(*Server) <-chan struct{} { return nil }, 1},
	} {
		for _, surface := range managedSurfaces {
			t.Run(tc.name+surface, func(t *testing.T) {
				l := markedCalls(t)
				srv := keepPlaces(l.srv)
				srv.shutdownCancelGrace = tc.grace
				var seen atomic.Int64
				l.upstream(false, l.atTheUpstream(&seen, func(w http.ResponseWriter, _ *http.Request, model string) {
					w.Header().Set("Content-Type", "application/json")
					fmt.Fprintf(w, `{"id":"gen-1","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":%q},"finish_reason":"stop"}],%s}`, model, largeAnswer, answerUsage)
				}))
				asked := make(chan struct{}, 16)
				turn, next := srv.bodyLine.AnswerTurns(t.Context()), srv.httpServer.Handler
				srv.httpServer.Handler = http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					next.ServeHTTP(w, r.WithContext(answer.WithTurns(r.Context(), func(size int) func() {
						asked <- struct{}{}
						return turn(size)
					})))
				})
				leave := sync.OnceFunc(takeEveryPlace(t, srv))
				ln, err := net.Listen("tcp", "127.0.0.1:0")
				if err != nil {
					t.Fatal(err)
				}
				go func() { _ = srv.httpServer.Serve(ln) }()
				var call sync.WaitGroup
				defer call.Wait()
				defer leave()
				call.Go(func() {
					req, _ := http.NewRequest(http.MethodPost, "http://"+ln.Addr().String()+surface, strings.NewReader(markBody(surface, false)))
					req.Header.Set("Authorization", "Bearer "+managedOrgKey)
					req.Header.Set("Content-Type", "application/json")
					if resp, err := http.DefaultClient.Do(req); err == nil {
						_, _ = io.Copy(io.Discard, resp.Body)
						resp.Body.Close()
					}
				})
				waitFor(t, "the answer that asks for its turn", asked)
				if free := tc.free(srv); free != nil {
					go func() { <-free; leave() }()
				}
				ctx, cancel := context.WithTimeout(context.Background(), tc.stop)
				defer cancel()
				_ = srv.shutdownListeners(ctx)
				if n := l.marks(); n != tc.marks || seen.Load() != 1 {
					t.Errorf("%d marks after the stop, want %d; %d at the upstream", n, tc.marks, seen.Load())
				}
				if tc.marks == 0 {
					l.expect(t, "after the stop", 105, false)
					l.after(48 * time.Hour)
					l.expect(t, "two days later", 105, false)
				}
			})
		}
	}
}
