package server

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/plugins/logging"
)

// A batch sends ten items at once. On a balance that covers one call at a time
// the others wait for it: each item is answered and charged once.
func TestBatchOnABalanceForOneCallAtATimeAnswersEveryItem(t *testing.T) {
	const items, cost = 10, 0.0001
	probe := &runIDProbe{}
	logger, logged := startBatchLog(t)
	g := &uncoveredGateway{t: t, managedTestGateway: newLimitGateway(t, ownKeyConfig(nil), probe, logger)}
	charge := cost
	g.managed.reportedCost.Store(&charge)
	answer := upstreamStream(func(w http.ResponseWriter, _ *http.Request, model string) {
		time.Sleep(200 * time.Millisecond) // together longer than one refused call waits
		w.Header().Set("Content-Type", "application/json")
		fmt.Fprintf(w, `{"id":"c1","object":"chat.completion","model":%q,"choices":[{"index":0,"message":{"role":"assistant","content":"hi"},"finish_reason":"stop"}],"usage":{"prompt_tokens":10,"completion_tokens":5,"total_tokens":15,"cost":%g}}`, model, cost)
	})
	g.managed.responseWith.Store(&answer)
	g.ledger.SetMicros("org-m", 80_000)

	item := uncoveredBody(false)
	b := g.batch(http.MethodPost, "/v1/batches", `{"requests":[`+strings.Repeat(item+",", items-1)+item+`]}`).wait(g)
	charged := 0.0
	for i, r := range b.Results {
		if r.Status != "success" || !r.Known || r.Cost == 0 {
			t.Errorf("item %d: %+v", i, r)
		}
		charged += r.Cost
	}
	if len(b.Results) != items || g.managed.calls() != items {
		t.Errorf("%d results and %d calls to the provider, want %d of each", len(b.Results), g.managed.calls(), items)
	}
	// A refused try leaves no record, and no hold.
	records, acct := g.outbox("org-m"), g.account(t, "org-m")
	if len(records) != items || acct.HeldMicros != 0 || acct.SpentMicros == 0 || acct.SpentMicros != billing.USDToMicros(charged) {
		t.Errorf("%d charges, account %+v; want %d charges, together the cost of the items ($%g), and no hold", len(records), acct, items, charged)
	}
	refused := len(probe.waitRuns(items)) - items
	t.Logf("%d refused tries", refused)
	if refused < 1 || refused > items-1 {
		t.Errorf("%d refused tries, want 1 to %d", refused, items-1)
	}
	if !g.free() {
		t.Error("the place is still taken after the batch")
	}
	rows := logged()
	if len(rows) != items {
		t.Errorf("%d rows in the request log, want %d", len(rows), items)
	}
	for _, row := range rows {
		if row["status_code"] != 200.0 || row["request_body"] == nil || row["response_body"] == nil {
			t.Errorf("row %v, want an answer with its bodies", row)
		}
	}
}

type creditBatch struct {
	ID      string `json:"batch_id"`
	Status  string `json:"status"`
	Results []struct {
		Status, Error string
		Known         bool    `json:"cost_known"`
		Cost          float64 `json:"cost"`
	} `json:"results"`
}

func (g *uncoveredGateway) batch(method, path, body string) (b creditBatch) {
	g.t.Helper()
	r := httptest.NewRequest(method, path, strings.NewReader(body))
	r.Header.Set("Authorization", "Bearer "+managedOrgKey)
	r.Header.Set("Content-Type", "application/json")
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, r)
	if err := json.Unmarshal(w.Body.Bytes(), &b); w.Code >= 300 || err != nil {
		g.t.Fatalf("%s %s: HTTP %d %s", method, path, w.Code, w.Body)
	}
	return b
}

func (b creditBatch) wait(g *uncoveredGateway) creditBatch {
	g.t.Helper()
	for end := time.Now().Add(30 * time.Second); b.Status != "completed" && b.Status != "failed"; time.Sleep(20 * time.Millisecond) {
		if time.Now().After(end) {
			g.t.Fatalf("the batch did not end: %+v", b)
		}
		b = g.batch(http.MethodGet, "/v1/batches/"+b.ID, "")
	}
	return b
}

// startBatchLog is a request log that keeps the bodies. logged ends it and returns
// its rows.
func startBatchLog(t *testing.T) (logger *logging.Plugin, logged func() []map[string]any) {
	sink := startR7LogSink(t)
	logger = logging.New(config.RequestLoggingConfig{Enabled: true, IncludeBodies: true}, nil)
	logger.SetFlusher(logging.NewLogFlusher(sink.URL, "", time.Hour, 100))
	return logger, func() []map[string]any {
		logger.Close()
		sink.mu.Lock()
		defer sink.mu.Unlock()
		return sink.entries
	}
}

// panicOnError panics before the request log sees a request that failed.
type panicOnError struct{ runIDProbe }

func (p *panicOnError) ProcessResponse(_ context.Context, rc *models.RequestContext) pipeline.PluginResult {
	if len(rc.Errors) > 0 {
		panic("no row for this request")
	}
	return pipeline.ResultContinue()
}

// The credit is held outside the batch when the gateway stops: each item has one
// row, of its last try, with the time of that try.
func TestBatchItemsHaveOneRequestLogRowWhenTheirWaitEnds(t *testing.T) {
	own := limitBody("org-model", "", false)
	for _, tc := range []struct {
		name    string
		balance int64
		held    bool
		plugin  pipeline.Plugin
		rows    int // of the two items on credits
		body    bool
	}{
		{"refused for held credit", 80_000, true, &runIDProbe{}, 2, false},
		{"refused for good", 0, false, &runIDProbe{}, 2, true},
		{"a plugin panics before the log", 80_000, true, &panicOnError{}, 0, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			logger, logged := startBatchLog(t)
			g := &uncoveredGateway{t: t, managedTestGateway: newLimitGateway(t, ownKeyConfig(nil), tc.plugin, logger)}
			g.ledger.SetMicros("org-m", tc.balance)
			if tc.held {
				if res, err := g.ledger.Reserve(t.Context(), "org-m", "outside", 1, time.Minute, billing.ReserveNewUncovered); err != nil || res.Status != billing.ReserveOK {
					t.Fatalf("the hold outside the batch: %+v, %v", res, err)
				}
			}
			b := g.batch(http.MethodPost, "/v1/batches", `{"requests":[`+uncoveredBody(false)+","+own+","+uncoveredBody(false)+`]}`)
			time.Sleep(1500 * time.Millisecond) // the first tries have ended, the second ones begin after 2 s
			beforeStop := time.Now()
			g.srv.batchProcessor.Stop()
			b = b.wait(g)
			for i, want := range []string{"error", "success", "error"} {
				if b.Results[i].Status != want {
					t.Errorf("item %d: %+v, want %s", i, b.Results[i], want)
				}
			}
			refused := 0
			for _, row := range logged() {
				if row["status_code"] == 200.0 {
					continue
				}
				refused++
				if at, err := time.Parse(time.RFC3339, row["timestamp"].(string)); err != nil || beforeStop.Sub(at) < 500*time.Millisecond || row["latency_ms"].(float64) > 1200 {
					t.Errorf("row of %v with latency %v, want those of the try", row["timestamp"], row["latency_ms"])
				}
				if row["status_code"] != 402.0 || (row["request_body"] != nil) != tc.body {
					t.Errorf("row %v, want a 402, with a request body: %v", row, tc.body)
				}
			}
			if refused != tc.rows {
				t.Errorf("%d rows of refused items, want %d", refused, tc.rows)
			}
		})
	}
}
