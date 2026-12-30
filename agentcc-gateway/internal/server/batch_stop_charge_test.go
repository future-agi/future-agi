package server

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"maps"
	"net"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// newBatchToStop is a gateway where two of the four items of a batch on Future AGI
// credits run. Each call takes as long as answers.
func newBatchToStop(t *testing.T, answers time.Duration) (g *uncoveredGateway, id string) {
	t.Helper()
	const cost = 0.0001
	g = &uncoveredGateway{t: t, managedTestGateway: newManagedTestGateway(t, ownKeyConfig(nil))}
	root, err := statedir.Open(t.TempDir(), 1<<20)
	if err != nil {
		t.Fatal(err)
	}
	if err := g.srv.UseStateDir(root); err != nil {
		t.Fatal(err)
	}
	g.ledger.SetMicros("org-m", auth.USDToMicros(1))
	charge := cost
	g.managed.reportedCost.Store(&charge)
	sent := make(chan struct{}, 4)
	answer := upstreamStream(func(w http.ResponseWriter, r *http.Request, model string) {
		sent <- struct{}{}
		select {
		case <-r.Context().Done():
		case <-time.After(answers):
			w.Header().Set("Content-Type", "application/json")
			fmt.Fprintf(w, `{"id":"c1","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15,"cost":%g}}`, model, cost)
		}
	})
	g.managed.responseWith.Store(&answer)

	item := `{"model":"anthropic/claude-sonnet-5.5","max_tokens":4096,"messages":[{"role":"user","content":"hi"}]}`
	id = g.batch(http.MethodPost, "/v1/batches", `{"max_concurrency":2,"requests":[`+item+","+item+","+item+","+item+`]}`).ID
	<-sent
	<-sent
	return g, id
}

// Two of the four items of a batch on Future AGI credits run when the gateway stops,
// or when somebody cancels the batch.
func TestWhatABatchOnCreditsPaysWhenItIsStopped(t *testing.T) {
	shutdown := func(within time.Duration) func(t *testing.T, g *uncoveredGateway, id string) {
		return func(t *testing.T, g *uncoveredGateway, _ string) {
			ctx, cancel := context.WithTimeout(t.Context(), within)
			defer cancel()
			if err := g.srv.Shutdown(ctx); err != nil {
				t.Error(err)
			}
		}
	}
	for _, tc := range []struct {
		name    string
		answers time.Duration // how long a call takes
		stop    func(t *testing.T, g *uncoveredGateway, id string)
		ended   string // the two items that ran
		failure string
		each    int64 // what each of them costs
	}{
		{"the calls end in time", 300 * time.Millisecond, shutdown(10 * time.Second), "success", "", 105},
		{"the calls are cut", time.Hour, shutdown(2 * time.Second), "error", "interrupted: ", 0},
		{"the batch is cancelled", time.Hour, func(t *testing.T, g *uncoveredGateway, id string) {
			g.batch(http.MethodPost, "/v1/batches/"+id+"/cancel", "")
			// A call is paid a moment before its result is in the batch.
			for end := time.Now().Add(10 * time.Second); ; time.Sleep(10 * time.Millisecond) {
				if b, err := g.srv.batchProcessor.GetFor(id, "org-m"); err != nil || time.Now().After(end) {
					t.Fatalf("the batch did not end: %v", err)
				} else if b.GetCompletedAt() != nil {
					break
				}
			}
		}, "error", "cancelled: the batch was cancelled while this item was running; it has no answer, and its cost is what it was charged", unansweredCharge("/v1/chat/completions")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g, id := newBatchToStop(t, tc.answers)
			tc.stop(t, g, id)

			spent, held := settledAccount(t, g.managedTestGateway)
			b, err := g.srv.batchProcessor.GetFor(id, "org-m")
			if err != nil {
				t.Fatal(err)
			}
			items := map[string]int{}
			_, summary, err := b.EachResult(t.Context(), func(text []byte) error {
				var item struct{ Status, Error string }
				err := json.Unmarshal(text, &item)
				items[item.Status]++
				if tc.failure != "" && item.Status == "error" && !strings.HasPrefix(item.Error, tc.failure) {
					t.Errorf("the error of an item is %q, want %q", item.Error, tc.failure)
				}
				return err
			})
			if err != nil {
				t.Fatal(err)
			}
			if want := map[string]int{tc.ended: 2, "cancelled": 2}; !maps.Equal(items, want) || g.managed.calls() != 2 {
				t.Errorf("items %v after %d calls, want %v after 2", items, g.managed.calls(), want)
			}
			if held != 0 || spent != 2*tc.each {
				t.Errorf("spent %d and held %d, want %d and 0", spent, held, 2*tc.each)
			}
			// Nobody knows whether the provider bills a call that was cut.
			if known := tc.name != "the calls are cut"; summary.CostKnown != known || billing.USDToMicros(summary.TotalCost) != spent {
				t.Errorf("the batch says that it cost %+v, want %d", summary, spent)
			}
		})
	}
}

// An open request that takes all of the time to stop leaves the batch its end: the items
// are cut and stored before that time is over.
func TestABatchEndsInTimeBesideAnOpenRequest(t *testing.T) {
	const toStop = 3 * time.Second
	g, id := newBatchToStop(t, time.Hour)
	open := make(chan struct{})
	hangs := upstreamStream(func(_ http.ResponseWriter, r *http.Request, _ string) {
		close(open)
		<-r.Context().Done()
	})
	g.managed.responseWith.Store(&hangs)
	l, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	go func() { _ = g.srv.httpServer.Serve(l) }()
	answered := make(chan int, 1)
	go func() {
		req, _ := http.NewRequest(http.MethodPost, "http://"+l.Addr().String()+"/v1/chat/completions", strings.NewReader(`{"model":"anthropic/claude-sonnet-5.5","max_tokens":64,"messages":[{"role":"user","content":"hi"}]}`))
		req.Header.Set("Authorization", "Bearer "+managedOrgKey)
		req.Header.Set("Content-Type", "application/json")
		res, err := http.DefaultClient.Do(req)
		if err != nil {
			answered <- 0
			return
		}
		_ = res.Body.Close()
		answered <- res.StatusCode
	}()
	select {
	case <-open:
	case code := <-answered:
		t.Fatalf("the open request ended with %d", code)
	case <-time.After(10 * time.Second):
		t.Fatal("the open request did not reach the provider")
	}

	ctx, cancel := context.WithTimeout(t.Context(), toStop)
	defer cancel()
	over, _ := ctx.Deadline()
	if err := g.srv.Shutdown(ctx); !errors.Is(err, context.DeadlineExceeded) {
		t.Errorf("Shutdown = %v, want the time of the open request to run out", err)
	}
	if took := time.Since(over); took > 3*time.Second {
		t.Errorf("the stop took %s longer than its time", took)
	}
	if code := <-answered; code != http.StatusServiceUnavailable {
		t.Errorf("the open request got %d, want 503", code)
	}
	b, err := g.srv.batchProcessor.GetFor(id, "org-m")
	if err != nil {
		t.Fatal(err)
	}
	if end := b.GetCompletedAt(); end == nil || !end.Before(over) {
		t.Errorf("the batch ended at %v, want it before %v", end, over)
	}
	if _, sum, err := b.EachResult(t.Context(), func([]byte) error { return nil }); err != nil || sum.Failed != 2 || sum.Cancelled != 2 {
		t.Errorf("%+v, %v; want two items that were cut and two cancelled", sum, err)
	}
}
