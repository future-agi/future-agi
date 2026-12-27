package server

import (
	"context"
	"encoding/json"
	"fmt"
	"maps"
	"net/http"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/auth"
	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/statedir"
)

// Two of the four items of a batch on Future AGI credits run when the gateway stops,
// or when somebody cancels the batch.
func TestWhatABatchOnCreditsPaysWhenItIsStopped(t *testing.T) {
	const cost = 0.0001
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
		}, "error", "", unansweredCharge("/v1/chat/completions")},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := &uncoveredGateway{t: t, managedTestGateway: newManagedTestGateway(t, ownKeyConfig(nil))}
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
				case <-time.After(tc.answers):
					w.Header().Set("Content-Type", "application/json")
					fmt.Fprintf(w, `{"id":"c1","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15,"cost":%g}}`, model, cost)
				}
			})
			g.managed.responseWith.Store(&answer)

			item := `{"model":"anthropic/claude-sonnet-5.5","max_tokens":4096,"messages":[{"role":"user","content":"hi"}]}`
			id := g.batch(http.MethodPost, "/v1/batches", `{"max_concurrency":2,"requests":[`+item+","+item+","+item+","+item+`]}`).ID
			<-sent
			<-sent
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
