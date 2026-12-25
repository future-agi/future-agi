package server

import (
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/accountpool"
	budgettracker "github.com/futureagi/agentcc-gateway/internal/budget"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// limitModels gives the key of newFallbackAdmissionServer a hard limit for each
// of the models, as budgets.keys in the config file does. A call costs $3.
func limitModels(srv *Server, usd float64, limited ...string) (*budgettracker.Tracker, *attemptsCapture) {
	perModel := map[string]float64{}
	for _, m := range limited {
		perModel[m] = usd
	}
	hard := true
	tracker := budgettracker.NewTracker(config.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly",
		Keys: map[string]config.BudgetLevelConfig{"synthetic": {Limit: 1000, Hard: &hard, PerModel: perModel}}})
	budget := budgetplugin.New(tracker, budgetplugin.NewPricingLookup(nil), true, nil)
	budget.SetAdmissionEstimator(func(context.Context, *models.RequestContext, budgetplugin.Attempt) budgetplugin.CallEstimate {
		return budgetplugin.CallEstimate{State: budgetplugin.Estimated, USD: 3}
	})
	log := &attemptsCapture{}
	srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), budget, log)
	return tracker, log
}

// wantNothingHeld waits until no call holds anything of model's limit. The
// calls of these tests have no price, so nothing is spent.
func wantNothingHeld(t *testing.T, tracker *budgettracker.Tracker, model string, limit float64) {
	t.Helper()
	left := func() float64 { return tracker.CheckBudgetUsers("", nil, "synthetic", model, nil).Remaining }
	for end := time.Now().Add(5 * time.Second); left() != limit && time.Now().Before(end); {
		time.Sleep(5 * time.Millisecond)
	}
	if got := left(); got != limit {
		t.Errorf("$%v of the limit of $%v for %s is free after the calls, want all of it", got, limit, model)
	}
}

// One call of $3 moves to its fallback under a limit of $5 for the model: it is
// the only call, so the limit has room for it.
func TestFallbackUnderAModelLimitIsServed(t *testing.T) {
	for _, tc := range []struct {
		name, model string
		chains      map[string][]string
		adjust      func(*config.Config)
		attempts    int
	}{
		{name: "the same model at a second provider", model: "primary", attempts: 2, adjust: func(cfg *config.Config) {
			shared := cfg.Providers["shared"]
			shared.Models = append(shared.Models, "primary")
			cfg.Providers["shared"] = shared
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"primary": {{Provider: "probe"}, {Provider: "shared"}}}
			cfg.Routing.Failover.MaxAttempts = 2
			cfg.Routing.Failover.OnStatusCodes = []int{http.StatusServiceUnavailable}
		}},
		{name: "another model", model: "primary", attempts: 2, chains: map[string][]string{"primary": {"fallback"}}},
		{name: "one model at two providers in turn", model: "primary", attempts: 3,
			chains: map[string][]string{"primary": {"broken/fallback", "shared/fallback"}},
			adjust: func(cfg *config.Config) {
				broken := cfg.Providers["probe"]
				broken.Models = []string{"fallback"}
				cfg.Providers["broken"] = broken
			}},
		{name: "a model that no provider serves", model: "missing", attempts: 1, chains: map[string][]string{"missing": {"fallback"}}},
		{name: "an alias", model: "public", attempts: 1, adjust: func(cfg *config.Config) {
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"public": {{Provider: "shared", ModelOverride: "fallback"}}}
		}},
	} {
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", tc.name, stream), func(t *testing.T) {
				srv, gateway, _ := newFallbackAdmissionServerWith(t, stream, false, tc.chains, nil, tc.adjust)
				tracker, log := limitModels(srv, 5, "primary", "fallback")
				status, body := probeRequest(t, gateway, tc.model, fallbackAdmissionKey, stream)
				if status != http.StatusOK || !strings.Contains(body, "fallback-served") {
					t.Errorf("status = %d, body = %s; want the answer of the provider that works", status, body)
				}
				wantNothingHeld(t, tracker, "primary", 5)
				wantNothingHeld(t, tracker, "fallback", 5)
				if attempts, _, _, _ := log.last(); len(attempts) != tc.attempts {
					t.Errorf("attempts = %+v, want %d", attempts, tc.attempts)
				}
			})
		}
	}
}

// Many calls fall back to one model at once. Its limit of $9 has room for three
// calls of $3, and all of it is free again when the calls are answered, have
// failed or were left by their client.
func TestFallbacksAtOnceKeepTheModelLimit(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			var mu sync.Mutex
			var running, most, answered int
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost {
					return
				}
				raw, _ := io.ReadAll(r.Body)
				if strings.Contains(string(raw), "client leaves") {
					<-r.Context().Done()
					return
				}
				mu.Lock()
				running++
				most = max(most, running)
				mu.Unlock()
				time.Sleep(20 * time.Millisecond)
				mu.Lock()
				running--
				mu.Unlock()
				if strings.Contains(string(raw), "provider fails") {
					w.WriteHeader(http.StatusInternalServerError)
					return
				}
				writeProbeResponse(w, stream, "fallback-served")
			}))
			t.Cleanup(upstream.Close)
			srv, gateway, _ := newFallbackAdmissionServerWith(t, stream, false, map[string][]string{"primary": {"fallback"}}, nil, func(cfg *config.Config) {
				shared := cfg.Providers["shared"]
				shared.BaseURL = upstream.URL
				cfg.Providers["shared"] = shared
				cfg.Routing.CircuitBreaker.Enabled = false
			})
			tracker, _ := limitModels(srv, 9, "fallback")

			var wg sync.WaitGroup
			for i := range 60 {
				wg.Add(1)
				go func() {
					defer wg.Done()
					ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
					say := []string{"answer", "provider fails", "client leaves"}[i%3]
					if say == "client leaves" {
						ctx, cancel = context.WithTimeout(context.Background(), 40*time.Millisecond)
					}
					defer cancel()
					time.Sleep(time.Duration(i) * 3 * time.Millisecond)
					req, _ := http.NewRequestWithContext(ctx, http.MethodPost, gateway.URL+"/v1/chat/completions",
						strings.NewReader(fmt.Sprintf(`{"model":"primary","stream":%t,"messages":[{"role":"user","content":%q}]}`, stream, say)))
					req.Header.Set("Content-Type", "application/json")
					req.Header.Set("Authorization", "Bearer "+fallbackAdmissionKey)
					resp, err := http.DefaultClient.Do(req)
					if err != nil {
						return
					}
					defer resp.Body.Close()
					if body, _ := io.ReadAll(resp.Body); strings.Contains(string(body), "fallback-served") {
						mu.Lock()
						answered++
						mu.Unlock()
					}
				}()
			}
			wg.Wait()
			mu.Lock()
			defer mu.Unlock()
			if most > 3 {
				t.Errorf("%d calls ran at once, want at most three", most)
			}
			if answered == 0 {
				t.Error("no call was answered")
			}
			wantNothingHeld(t, tracker, "fallback", 9)
		})
	}
}

// Two calls of $3 are served by one model with a limit of $5: the second is
// refused while the first one runs, and the limit is free again after both.
func TestSecondCallWaitsForTheModelLimit(t *testing.T) {
	for _, tc := range []struct {
		name, model string
		chains      map[string][]string
		adjust      func(*config.Config)
	}{
		{name: "a fallback", model: "primary", chains: map[string][]string{"primary": {"fallback"}}},
		{name: "a model that no provider serves", model: "missing", chains: map[string][]string{"missing": {"fallback"}}},
		{name: "an alias", model: "public", adjust: func(cfg *config.Config) {
			cfg.Routing.Targets = map[string][]config.RoutingTargetConfig{"public": {{Provider: "shared", ModelOverride: "fallback"}}}
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			arrived, answer := make(chan struct{}, 2), make(chan struct{})
			upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				if r.Method != http.MethodPost {
					return
				}
				arrived <- struct{}{}
				<-answer
				writeProbeResponse(w, false, "fallback-served")
			}))
			t.Cleanup(upstream.Close)
			srv, gateway, _ := newFallbackAdmissionServerWith(t, false, false, tc.chains, nil, func(cfg *config.Config) {
				shared := cfg.Providers["shared"]
				shared.BaseURL = upstream.URL
				cfg.Providers["shared"] = shared
				cfg.Routing.CircuitBreaker.Enabled = false
				if tc.adjust != nil {
					tc.adjust(cfg)
				}
			})
			tracker, _ := limitModels(srv, 5, "fallback")
			first := make(chan int, 1)
			go func() {
				status, _ := probeRequest(t, gateway, tc.model, fallbackAdmissionKey, false)
				first <- status
			}()
			select {
			case <-arrived:
			case status := <-first:
				t.Fatalf("the only call ended with %d before it was sent", status)
			}
			go func() { // a second call that is sent must not wait for the first one
				select {
				case <-arrived:
					t.Error("two calls of $3 ran at once with a limit of $5")
				case <-time.After(300 * time.Millisecond):
				}
				close(answer)
			}()
			if status, body := probeRequest(t, gateway, tc.model, fallbackAdmissionKey, false); status == http.StatusOK {
				t.Errorf("the second call was served: %s", body)
			}
			if status := <-first; status != http.StatusOK {
				t.Errorf("the first call ended with %d", status)
			}
			wantNothingHeld(t, tracker, "fallback", 5)
		})
	}
}

// dryRunCounter counts the fallbacks that were checked without a call.
type dryRunCounter struct {
	refusingPlugin
	asked atomic.Int32
}

func (c *dryRunCounter) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

func (c *dryRunCounter) CheckHop(_ context.Context, rc *models.RequestContext, _, _ string) *models.APIError {
	if rc.Flags.AdmissionDryRun != nil {
		c.asked.Add(1)
	}
	return nil
}

// limitOwnModel gives the model own-model a limit of $5 for all calls.
func limitOwnModel(srv *Server) (*budgettracker.Tracker, *dryRunCounter) {
	hard := true
	tracker := budgettracker.NewTracker(config.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly",
		Org: &config.BudgetLevelConfig{Limit: 1000, Hard: &hard, PerModel: map[string]float64{"own-model": 5}}})
	budget := budgetplugin.New(tracker, budgetplugin.NewPricingLookup(nil), true, nil)
	budget.SetAdmissionEstimator(func(context.Context, *models.RequestContext, budgetplugin.Attempt) budgetplugin.CallEstimate {
		return budgetplugin.CallEstimate{State: budgetplugin.Estimated, USD: 3}
	})
	count := &dryRunCounter{}
	srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), budget, count)
	return tracker, count
}

// The gateway asks what the next call would get when an account is rate
// limited. The question holds nothing, so the calls after it are served.
func TestAskingForTheNextCallHoldsNoModelLimit(t *testing.T) {
	org := &tenant.OrgConfig{}
	if err := json.Unmarshal([]byte(`{"providers":{"openai":{"enabled":true,"api_key":"synthetic","api_format":"openai","models":["own-model"]}}}`), org); err != nil {
		t.Fatal(err)
	}
	g := newRestingGateway(t, org)
	g.connect(t, "admin", accountpool.ScopeWorkspacePool, nil)
	g.limited.Store(true)
	tracker, count := limitOwnModel(g.srv)
	key := g.key(t, "alice", nil, nil)
	body := strings.Replace(restingChat(restingModel), "{", `{"models":["`+restingModel+`","own-model"],`, 1)
	for i := range 3 {
		if w := g.post(key, "/v1/chat/completions", body); w.Code != http.StatusOK {
			t.Fatalf("call %d of $3 = %d with a limit of $5; body=%s", i+1, w.Code, w.Body)
		}
		if got := tracker.CheckBudgetUsers("", nil, "", "own-model", nil).Remaining; got != 5 {
			t.Fatalf("call %d: $%v of the limit of $5 is free after it, want all of it", i+1, got)
		}
	}
	if count.asked.Load() == 0 {
		t.Fatal("the gateway did not ask for the next call")
	}
}

// Asking which managed models an org may use holds nothing of the model that a
// request would fall back to.
func TestManagedEligibilityHoldsNoModelLimit(t *testing.T) {
	org := managedOptIn()
	if err := json.Unmarshal([]byte(`{"providers":{
		"broken":{"enabled":true,"api_key":"synthetic","api_format":"openai","base_url":"http://no-such-host.invalid:8080","models":["vendor/allowed"]},
		"openai":{"enabled":true,"api_key":"synthetic","api_format":"openai","models":["own-model"]}},
		"routing":{"model_fallbacks":{"vendor/allowed":["own-model"]}}}`), org); err != nil {
		t.Fatal(err)
	}
	g := newRestingGateway(t, org)
	installEligibilityModels(g.managedTestGateway)
	tracker, count := limitOwnModel(g.srv)
	view := &accessGateway{srv: g.srv, store: g.srv.handlers.catalog, orgs: g.tenants}
	for i := range 3 {
		managedEligibilityQuery(t, view, "org-m", []string{"vendor/allowed"}, nil)
		if got := tracker.CheckBudgetUsers("", nil, "", "own-model", nil).Remaining; got != 5 {
			t.Fatalf("question %d: $%v of the limit of $5 is free after it, want all of it", i+1, got)
		}
	}
	if count.asked.Load() == 0 {
		t.Fatal("the questions did not get to the fallback")
	}
}

// waitsFor holds an answer back until ready, or for a second.
type waitsFor struct {
	*httptest.ResponseRecorder
	ready <-chan struct{}
	inUse bool
}

func (w *waitsFor) WriteHeader(code int) {
	select {
	case <-w.ready:
		w.inUse = true
	case <-time.After(time.Second):
	}
	w.ResponseRecorder.WriteHeader(code)
}

// A job runs on a copy of the request that queued it, maybe before that request
// has ended: the fallback chosen for it is held once.
func TestAsyncJobIsNotRefusedForTheRequestThatQueuedIt(t *testing.T) {
	sent := make(chan struct{}, 1)
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method == http.MethodPost {
			sent <- struct{}{}
			writeProbeResponse(w, false, "fallback-served")
		}
	}))
	t.Cleanup(upstream.Close)
	srv, gateway, _ := newFallbackAdmissionServerWith(t, false, false, map[string][]string{"missing": {"fallback"}}, nil, func(cfg *config.Config) {
		shared := cfg.Providers["shared"]
		shared.BaseURL = upstream.URL
		cfg.Providers["shared"] = shared
	})
	tracker, _ := limitModels(srv, 5, "fallback")
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"missing","messages":[{"role":"user","content":"probe"}]}`))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+fallbackAdmissionKey)
	req.Header.Set("x-agentcc-async", "true")
	w := &waitsFor{ResponseRecorder: httptest.NewRecorder(), ready: sent}
	gateway.Config.Handler.ServeHTTP(w, req)
	if w.Code != http.StatusAccepted {
		t.Fatalf("answer %d %s, want 202", w.Code, w.Body)
	}
	id, _ := mediaDecode(t, w.ResponseRecorder)["job_id"].(string)
	if job := waitAsyncJob(t, srv, fallbackAdmissionKey, id); !w.inUse || job["status"] != "completed" {
		t.Errorf("job sent before the 202: %t, ended %v, want sent and completed", w.inUse, job)
	}
	wantNothingHeld(t, tracker, "fallback", 5)
}

// limitForms are the ways a chat call is sent and answered.
var limitForms = []string{"chat", "stream", "async"}

// limitCall sends a chat for model in form and tells how it ended: "served:"
// with the model that served it, or the status and code of the error.
func limitCall(t *testing.T, srv *Server, form, model string) string {
	headers := map[string]string{}
	if form == "async" {
		headers["x-agentcc-async"] = "true"
	}
	w := objCall(t, srv, http.MethodPost, "/v1/chat/completions", fallbackAdmissionKey,
		fmt.Sprintf(`{"model":%q,"stream":%t,"messages":[{"role":"user","content":"probe"}]}`, model, form == "stream"), headers)
	body := w.Body.String()
	if w.Code == http.StatusAccepted {
		id, _ := mediaDecode(t, w)["job_id"].(string)
		job := waitAsyncJob(t, srv, fallbackAdmissionKey, id)
		if apiErr, failed := job["error"].(map[string]any); failed {
			return fmt.Sprint(apiErr["Status"], " ", apiErr["Code"])
		}
		body = fmt.Sprint(job)
	}
	for _, served := range []string{"served:allowed-fallback", "served:fallback"} {
		if strings.Contains(body, served) {
			return served
		}
	}
	return strings.Join(strings.SplitN(failoverAnswer(w), " ", 3)[:2], " ")
}

// newLimitServer has the fallbacks of model served by a provider that tells
// which one it served; answer runs before it does.
func newLimitServer(t *testing.T, form, model string, fallbacks []string, answer func(model string)) *Server {
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			return
		}
		var body struct{ Model string }
		_ = json.NewDecoder(r.Body).Decode(&body)
		answer(body.Model)
		writeProbeResponse(w, form == "stream", "served:"+body.Model)
	}))
	t.Cleanup(upstream.Close)
	srv, _, _ := newFallbackAdmissionServerWith(t, form == "stream", false, map[string][]string{model: fallbacks}, nil, func(cfg *config.Config) {
		shared := cfg.Providers["shared"]
		shared.BaseURL = upstream.URL
		cfg.Providers["shared"] = shared
		cfg.Routing.CircuitBreaker.Enabled = false
	})
	return srv
}

// A fallback whose limit is spent gives way to the next one, before the
// pipeline runs and after a provider's error.
func TestSpentFallbackGivesWayToTheNext(t *testing.T) {
	for _, model := range []string{"missing", "primary"} {
		for _, form := range limitForms {
			t.Run(model+", "+form, func(t *testing.T) {
				srv := newLimitServer(t, form, model, []string{"fallback", "allowed-fallback"}, func(string) {})
				tracker, _ := limitModels(srv, 5, "fallback")
				tracker.RecordSpend("", "", "synthetic", "fallback", nil, 5)
				if got := limitCall(t, srv, form, model); got != "served:allowed-fallback" {
					t.Errorf("the call ended with %q, want the second fallback", got)
				}
			})
		}
	}
}

// Two calls start together and move to one fallback, whose limit has room for
// one: one is served by it, and nothing stays held. That does not hold for a
// fallback with a longer path when the model asked for has a limit too: its
// spend is booked under the model asked for.
func TestFallbacksChosenAtOnceKeepTheModelLimit(t *testing.T) {
	for _, tc := range []struct {
		name, model string
		fallbacks   []string
		other       string // how the other call ends
	}{
		{"before the pipeline", "missing", []string{"fallback"}, "429 budget_exceeded"},
		{"after a provider's error", "primary", []string{"fallback"}, "502 provider_503"}, // that error, as when the limit is spent
		{"after a provider's error, with a second fallback", "primary", []string{"fallback", "allowed-fallback"}, "served:allowed-fallback"},
	} {
		for _, form := range limitForms {
			t.Run(tc.name+", "+form, func(t *testing.T) {
				var ready atomic.Pointer[chan struct{}]
				srv := newLimitServer(t, form, tc.model, tc.fallbacks, func(model string) {
					if model == "fallback" {
						<-*ready.Load()
					}
				})
				tracker, _ := limitModels(srv, 5, "fallback")
				for range 20 {
					answer, start, ends := make(chan struct{}), make(chan struct{}), make(chan string, 2)
					ready.Store(&answer)
					for range 2 {
						go func() {
							<-start
							ends <- limitCall(t, srv, form, tc.model)
						}()
					}
					close(start)
					other := "sent too"
					select {
					case other = <-ends:
					case <-time.After(3 * time.Second):
					}
					close(answer)
					if served := <-ends; served != "served:fallback" || other != tc.other {
						t.Fatalf("the calls ended with %q and %q, want %q and one served by the fallback", other, served, tc.other)
					}
					wantNothingHeld(t, tracker, "fallback", 5)
				}
			})
		}
	}
}
