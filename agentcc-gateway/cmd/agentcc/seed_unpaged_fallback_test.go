package main

// OME-1159: a control plane without paging that rejects unknown query fields
// (for example after a control-plane rollback) answers the seed's paged spend
// summary request 400 {"page_size":["Unknown field."]}. The seed must still
// succeed, through the unpaged request, and lift the hold on the blocking
// budgets; it must not stay held for good behind a request the control plane
// cannot answer.

import (
	"context"
	"fmt"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/logspool"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// msgCapture records the message and level of every log line.
type msgCapture struct {
	mu   sync.Mutex
	recs []string
}

func (h *msgCapture) Enabled(context.Context, slog.Level) bool { return true }
func (h *msgCapture) Handle(_ context.Context, r slog.Record) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.recs = append(h.recs, r.Level.String()+" "+r.Message)
	return nil
}
func (h *msgCapture) WithAttrs([]slog.Attr) slog.Handler { return h }
func (h *msgCapture) WithGroup(string) slog.Handler      { return h }

func (h *msgCapture) count(prefix string) int {
	h.mu.Lock()
	defer h.mu.Unlock()
	n := 0
	for _, r := range h.recs {
		if strings.HasPrefix(r, prefix) {
			n++
		}
	}
	return n
}

func TestOME1159SpendSeedAgainstAControlPlaneThatRefusesPageSizeLiftsTheHold(t *testing.T) {
	logs := &msgCapture{}
	prev := slog.Default()
	slog.SetDefault(slog.New(logs))
	t.Cleanup(func() { slog.SetDefault(prev) })

	var mu sync.Mutex
	var queries []url.Values
	answerPaged := new(atomic.Bool) // set at cleanup, so a seed still retrying ends
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		q := r.URL.Query()
		mu.Lock()
		queries = append(queries, q)
		mu.Unlock()
		if (q.Has("page_size") || q.Has("cursor")) && !answerPaged.Load() {
			w.Header().Set("Content-Type", "application/json")
			w.WriteHeader(http.StatusBadRequest)
			w.Write([]byte(`{"page_size":["Unknown field."]}`))
			return
		}
		fmt.Fprintf(w, `{"status":true,"result":{"period":"monthly","period_start":%q,"orgs":{%q:{"total_spend":%v,"per_key":{},"per_user":{},"per_model":{},"per_team":{},"per_tag":{}}}}}`,
			logspool.PeriodStart("monthly", time.Now()).Format(time.RFC3339), failClosedOrg, failClosedOrgSpent)
	}))
	t.Cleanup(srv.Close)
	asked := func() []url.Values {
		mu.Lock()
		defer mu.Unlock()
		return append([]url.Values(nil), queries...)
	}

	cfg := config.DefaultConfig()
	// A path of its own: the process remembers this control plane as one
	// that does not page.
	cfg.ControlPlane.URL = srv.URL + "/refuses-page-size"
	cfg.Budgets = config.BudgetsConfig{Enabled: false, DefaultPeriod: "monthly"}
	seed := func() (check func() (int, string), held func() bool) {
		tenants := tenant.NewStore()
		tenants.Set(failClosedOrg, &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, OrgLimit: 5, HardLimit: true}})
		plugin, tracker := buildBudgetPlugin(cfg, tenants, nil)
		plugin.RequireSpendSeed()
		seeder := newSpendSeeder(cfg, tenants, plugin, tracker, nil, nil, nil)
		go seeder.run()
		t.Cleanup(func() {
			answerPaged.Store(true)
			seeder.Reseed()
			for deadline := time.Now().Add(5 * time.Second); time.Now().Before(deadline); time.Sleep(20 * time.Millisecond) {
				if h, _ := plugin.SpendSeedHold(); !h {
					break
				}
			}
		})
		check = func() (int, string) {
			if err := plugin.ProcessRequest(context.Background(), failClosedRequest(failClosedOrg)).Error; err != nil {
				return err.Status, err.Code
			}
			return http.StatusOK, ""
		}
		held = func() bool { h, _ := plugin.SpendSeedHold(); return h }
		return check, held
	}

	check, held := seed()
	// Well inside the 2 s wait before a second attempt: the first attempt
	// succeeds through the unpaged request.
	waitFor(t, "the seed lifting the hold", 1500*time.Millisecond, func() bool { return !held() })
	if status, code := check(); status != http.StatusTooManyRequests || code != "org_budget_exceeded" {
		t.Fatalf("the org over its budget after the seed: %d %s, want 429 org_budget_exceeded (seeded from the unpaged summary)", status, code)
	}
	q := asked()
	if len(q) != 2 || !q[0].Has("page_size") || q[1].Has("page_size") || q[1].Has("cursor") {
		t.Fatalf("requests %v, want the paged request then one unpaged", q)
	}
	if n := logs.count("WARN spend summary: control plane does not page (400 to page_size); using the unpaged summary until restart"); n != 1 {
		t.Fatalf("fallback WARN logged %d times, want once", n)
	}
	if n := logs.count("ERROR spend seed failed"); n != 0 {
		t.Fatalf("%d spend seed ERRORs for a seed that succeeded through the unpaged request", n)
	}

	// A second seed in the same process goes straight to the unpaged request.
	_, held2 := seed()
	waitFor(t, "the second seed lifting the hold", 1500*time.Millisecond, func() bool { return !held2() })
	if q = asked(); len(q) != 3 || q[2].Has("page_size") || q[2].Has("cursor") {
		t.Fatalf("second seed asked %v, want one unpaged request", q[2:])
	}
	if n := logs.count("WARN spend summary: control plane does not page"); n != 1 {
		t.Fatalf("fallback WARN logged %d times, want once a process", n)
	}
}
