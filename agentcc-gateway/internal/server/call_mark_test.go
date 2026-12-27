package server

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing/finalcost"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// markedCalls is a gateway whose credits, waiting calls and marks are in Redis.
func markedCalls(t *testing.T, plugins ...pipeline.Plugin) *lateCosts {
	t.Helper()
	g := newManagedTestGatewayWith(t, managedOptIn(), managedGatewayOptions{extraPlugins: plugins})
	l := waitForCosts(t, g, "redis")
	g.ledger.SetMicros("org-m", auth.USDToMicros(5))
	return l
}

// marks is how many calls have a mark.
func (l *lateCosts) marks() int64 {
	return l.redis.Redis().HLen(context.Background(), l.prefix+"mc:{final_cost}:sent:calls").Val()
}

// waits is how many calls wait for their cost.
func (l *lateCosts) waits() int64 {
	return l.redis.Redis().HLen(context.Background(), l.prefix+"mc:{final_cost}:calls").Val()
}

// atTheUpstream runs do in the upstream's handler once the mark of the call is there.
func (l *lateCosts) atTheUpstream(seen *atomic.Int64, answer upstreamStream) *upstreamStream {
	f := upstreamStream(func(w http.ResponseWriter, r *http.Request, model string) {
		for end := time.Now().Add(3 * time.Second); l.marks() == 0 && time.Now().Before(end); {
			time.Sleep(time.Millisecond)
		}
		seen.Add(l.marks())
		answer(w, r, model)
	})
	return &f
}

func markBody(surface string, stream bool) string {
	return strings.Replace(atHoldStreamBody(surface), `"stream":true`, fmt.Sprintf(`"stream":%v`, stream), 1)
}

func eachMarkCase(t *testing.T, f func(t *testing.T, surface string, stream bool)) {
	for _, surface := range managedSurfaces {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s stream %v", strings.TrimPrefix(surface, "/v1/"), stream), func(t *testing.T) { f(t, surface, stream) })
		}
	}
}

// send runs a call to its end and returns the answer.
func (l *lateCosts) sendMarked(surface string, stream bool, w http.ResponseWriter) {
	req := httptest.NewRequest(http.MethodPost, surface, strings.NewReader(markBody(surface, stream)))
	req.Header.Set("Authorization", "Bearer "+managedOrgKey)
	req.Header.Set("Content-Type", "application/json")
	l.srv.httpServer.Handler.ServeHTTP(w, req)
}

const answerUsage = `"usage":{"prompt_tokens":8,"completion_tokens":3,"total_tokens":11,"cost":0.0001}`

func markedAnswer(stream bool) upstreamStream {
	return func(w http.ResponseWriter, _ *http.Request, model string) {
		if !stream {
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprintf(w, `{"id":"gen-1","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"partial answer"},"finish_reason":"stop"}],%s}`, model, answerUsage)
			return
		}
		w.Header().Set("Content-Type", "text/event-stream")
		fmt.Fprintf(w, `data: {"id":"gen-1","object":"chat.completion.chunk","model":%q,"choices":[{"index":0,"delta":{"role":"assistant","content":"partial answer"}}]}`+"\n\n", model)
		fmt.Fprintf(w, `data: {"id":"gen-1","object":"chat.completion.chunk","model":%q,"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],%s}`+"\n\ndata: [DONE]\n\n", model, answerUsage)
	}
}

func (l *lateCosts) upstream(stream bool, answer *upstreamStream) {
	if stream {
		l.managed.streamWith.Store(answer)
	} else {
		l.managed.responseWith.Store(answer)
	}
}

// A call has a mark while its provider works, and none when it is settled.
func TestCallIsMarkedWhileItsProviderWorks(t *testing.T) {
	eachMarkCase(t, func(t *testing.T, surface string, stream bool) {
		l := markedCalls(t)
		var seen atomic.Int64
		l.upstream(stream, l.atTheUpstream(&seen, markedAnswer(stream)))
		w := httptest.NewRecorder()
		l.sendMarked(surface, stream, w)
		if w.Code != http.StatusOK || seen.Load() != 1 {
			t.Fatalf("status %d, %d marks at the upstream: %s", w.Code, seen.Load(), w.Body)
		}
		if n := l.marks(); n != 0 {
			t.Errorf("%d marks after the settlement", n)
		}
		l.expect(t, "after the answer", 105, false)
		l.after(48 * time.Hour)
		l.expect(t, "two days later", 105, false)
	})
}

// broken panics at a point of the request.
type broken struct {
	priority int
	request  bool
}

func (broken) Name() string    { return "broken" }
func (p broken) Priority() int { return p.priority }
func (p broken) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	if p.request {
		panic("broken")
	}
	return pipeline.ResultContinue()
}
func (p broken) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	if !p.request {
		panic("broken")
	}
	return pipeline.ResultContinue()
}

// PostPriority puts it before the cost and the credits plugin.
func (broken) PostPriority() int { return 0 }

// brokenWriter panics when the caller gets the text of a stream.
type brokenWriter struct{ *httptest.ResponseRecorder }

func (w brokenWriter) Write(b []byte) (int, error) {
	if bytes.Contains(b, []byte("partial")) {
		panic("broken")
	}
	return w.ResponseRecorder.Write(b)
}

// A call that was sent and ends by a panic is charged once, at once, at the price of the
// usage that its provider told. The caller learns that the charge is not known yet.
func TestAnsweredCallWithoutASettlementIsCharged(t *testing.T) {
	for _, surface := range managedSurfaces {
		t.Run(surface, func(t *testing.T) {
			logging, logged := requestLog(t)
			l := markedCalls(t, broken{priority: 1}, logging)
			answer := markedAnswer(false)
			l.upstream(false, &answer)
			w := httptest.NewRecorder()
			l.sendMarked(surface, false, w)
			if w.Code != http.StatusInternalServerError || w.Header().Get("x-agentcc-charge-known") != "false" || w.Header().Get("x-agentcc-cost") != "" {
				t.Errorf("status %d, headers %v", w.Code, w.Header())
			}
			l.after(0)
			l.expect(t, "at once", 105, false)
			l.after(48 * time.Hour)
			l.expect(t, "two days later", 105, false)
			if n, m := len(l.records(t)), l.marks(); n != 1 || m != 0 {
				t.Errorf("%d settlements, %d marks", n, m)
			}
			rows := logged()
			if len(rows) != 1 {
				t.Fatalf("%d log entries: %v", len(rows), rows)
			}
			if row := rows[0]; row["cost"] != 0.000105 || row["status_code"] != 500.0 || row["is_error"] != true || row["prompt_tokens"] != 8.0 || row["completion_tokens"] != 3.0 || row["usage_estimated"] != nil {
				t.Errorf("the log entry: %v", row)
			}
		})
	}
}

// A stream that ends by a panic, after its first text and before its usage, is charged
// once as a stream without an end is, and never above what was held.
func TestStreamWithoutASettlementIsCharged(t *testing.T) {
	for _, surface := range managedSurfaces {
		t.Run(surface, func(t *testing.T) {
			l := markedCalls(t)
			held, _ := atHoldHangingUpstream(l.managedTestGateway, l.managed, true)
			func() {
				defer func() { _ = recover() }()
				l.sendMarked(surface, true, brokenWriter{httptest.NewRecorder()})
			}()
			l.after(0)
			a := l.account(t, "org-m")
			if a.SpentMicros <= 0 || a.SpentMicros > held.Load() || a.HeldMicros != 0 {
				t.Fatalf("spent %d of a hold of %d, %d still held", a.SpentMicros, held.Load(), a.HeldMicros)
			}
			l.after(48 * time.Hour)
			l.expect(t, "two days later", a.SpentMicros, false)
			if n, m := len(l.records(t)), l.marks(); n != 1 || m != 0 {
				t.Errorf("%d settlements, %d marks", n, m)
			}
		})
	}
}

// A call that was never sent, and one that its provider refused, cost nothing when they
// end by a panic.
func TestFreeCallWithoutASettlementStaysFree(t *testing.T) {
	for name, tc := range map[string]struct {
		plugin broken
		status int
		calls  int
	}{
		"not sent": {broken{priority: 999, request: true}, 0, 0},
		"refused":  {broken{priority: 1}, http.StatusBadRequest, 1},
	} {
		for _, surface := range managedSurfaces {
			t.Run(name+surface, func(t *testing.T) {
				l := markedCalls(t, tc.plugin)
				refuse := upstreamStream(func(w http.ResponseWriter, _ *http.Request, _ string) {
					w.WriteHeader(tc.status)
					fmt.Fprint(w, `{"error":{"message":"no","type":"invalid_request_error"}}`)
				})
				var seen atomic.Int64
				l.upstream(false, l.atTheUpstream(&seen, refuse))
				w := httptest.NewRecorder()
				l.sendMarked(surface, false, w)
				if n := l.managed.calls(); n != tc.calls || int(seen.Load()) != tc.calls {
					t.Fatalf("%d calls, %d marks at the upstream, want %d (%d %s)", n, seen.Load(), tc.calls, w.Code, w.Body)
				}
				for range 3 {
					l.after(26 * time.Hour)
				}
				l.expect(t, "days later", 0, false)
				if n := l.marks(); n != 0 {
					t.Errorf("%d marks are left", n)
				}
			})
		}
	}
}

// A stopped stream that waits for its cost has no mark any more.
func TestCallThatWaitsForItsCostHasNoMark(t *testing.T) {
	for _, surface := range managedSurfaces {
		t.Run(surface, func(t *testing.T) {
			l := markedCalls(t)
			stopStream(l.managedTestGateway, surface, limitModel, 32_000, "gen-1", "gen-1")
			if w, m := l.waits(), l.marks(); w != 1 || m != 0 {
				t.Fatalf("%d calls wait, %d marks; want 1 and 0", w, m)
			}
			l.told["gen-1"] = 0.002
			for range 5 {
				l.after(time.Minute)
			}
			l.expect(t, "at its cost", 2_100, false)
		})
	}
}

// A normal stop of the gateway cuts the calls that run longer than it waits. Each of them
// is charged once, now or when its cost is known, and leaves no mark.
func TestStoppedGatewayLeavesNoMark(t *testing.T) {
	eachMarkCase(t, func(t *testing.T, surface string, stream bool) {
		l := markedCalls(t)
		started := make(chan struct{}, 1)
		var seen atomic.Int64
		l.upstream(stream, l.atTheUpstream(&seen, func(w http.ResponseWriter, r *http.Request, model string) {
			if stream {
				w.Header().Set("Content-Type", "text/event-stream")
				fmt.Fprintf(w, `data: {"id":"gen-1","object":"chat.completion.chunk","model":%q,"choices":[{"index":0,"delta":{"role":"assistant","content":"partial answer"}}]}`+"\n\n", model)
				w.(http.Flusher).Flush()
			}
			started <- struct{}{}
			waitForTheEnd(w, r, model)
		}))
		srv := l.srv
		srv.shutdownCancelGrace = 5 * time.Second
		ln, err := net.Listen("tcp", "127.0.0.1:0")
		if err != nil {
			t.Fatal(err)
		}
		go func() { _ = srv.httpServer.Serve(ln) }()
		var call sync.WaitGroup
		call.Go(func() {
			req, _ := http.NewRequest(http.MethodPost, "http://"+ln.Addr().String()+surface, strings.NewReader(markBody(surface, stream)))
			req.Header.Set("Authorization", "Bearer "+managedOrgKey)
			req.Header.Set("Content-Type", "application/json")
			if resp, err := http.DefaultClient.Do(req); err == nil {
				var b bytes.Buffer
				_, _ = b.ReadFrom(resp.Body)
				resp.Body.Close()
			}
		})
		select {
		case <-started:
		case <-time.After(10 * time.Second):
			t.Fatal("the upstream never got the call")
		}
		if stream {
			time.Sleep(100 * time.Millisecond) // the first text is at the caller
		}
		ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
		defer cancel()
		_ = srv.shutdownListeners(ctx)
		call.Wait()
		if n := l.marks(); n != 0 || seen.Load() != 1 {
			t.Fatalf("%d marks after the stop, %d at the upstream", n, seen.Load())
		}
		a, w := l.account(t, "org-m"), l.waits()
		if (a.SpentMicros > 0) == (w == 1) {
			t.Fatalf("spent %d and %d calls wait: want one of both", a.SpentMicros, w)
		}
		l.told["gen-1"] = 0.0001
		for range 6 {
			l.after(26 * time.Hour)
		}
		a = l.account(t, "org-m")
		if n := len(l.records(t)); a.SpentMicros <= 0 || a.HeldMicros != 0 || n != 1 {
			t.Errorf("spent %d, held %d, %d settlements", a.SpentMicros, a.HeldMicros, n)
		}
	})
}

// A gateway that ends between the send and the settlement leaves the mark. Another one
// charges the call by it, once, after every try to settle it is over, and logs it.
func TestCallIsChargedByItsMark(t *testing.T) {
	eachMarkCase(t, func(t *testing.T, surface string, stream bool) {
		l := markedCalls(t)
		var seen, held atomic.Int64
		raw := make(chan map[string]string, 1)
		l.upstream(stream, l.atTheUpstream(&seen, func(w http.ResponseWriter, r *http.Request, model string) {
			held.Store(l.account(t, "org-m").HeldMicros)
			raw <- l.redis.Redis().HGetAll(context.Background(), l.prefix+"mc:{final_cost}:sent:calls").Val()
			markedAnswer(stream)(w, r, model)
		}))
		l.sendMarked(surface, stream, httptest.NewRecorder())
		calls := <-raw
		if len(calls) != 1 {
			t.Fatalf("%d marks", len(calls))
		}
		l.expect(t, "after the call", 105, false)

		// The mark of the settled call is still there, as when the answer of its end was lost.
		put := func(hold, record string) {
			t.Helper()
			mark := finalcost.Mark{OrgID: "org-m", HoldID: hold, Record: []byte(record), SentAt: l.now(), Due: l.now().Add(time.Hour), Number: 9}
			if err := redisstate.NewCallMarkStore(l.redis, l.prefix).Put(context.Background(), mark); err != nil {
				t.Fatal(err)
			}
		}
		for _, record := range calls {
			var of finalcost.Record
			if err := json.Unmarshal([]byte(record), &of); err != nil {
				t.Fatal(err)
			}
			hold := of.HoldID
			put(hold, record)
			l.after(59 * time.Minute)
			if l.marks() != 1 {
				t.Fatal("it is taken before it is due")
			}
			l.after(2 * time.Minute)
			l.expect(t, "the mark of a settled call", 105, false)

			put("other", strings.ReplaceAll(record, hold, "other"))
			l.after(2 * time.Hour)
			a := l.account(t, "org-m")
			if by := a.SpentMicros - 105; by <= 0 || by > held.Load() {
				t.Errorf("the call without a settlement is charged %d of a hold of %d", by, held.Load())
			}
		}
		if n, m := len(l.records(t)), l.marks(); n != 2 || m != 0 {
			t.Errorf("%d settlements, %d marks; want 2 and 0", n, m)
		}
	})
}
