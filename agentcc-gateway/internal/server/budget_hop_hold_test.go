package server

import (
	"context"
	"errors"
	"fmt"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	authplugin "github.com/futureagi/agentcc-gateway/internal/plugins/auth"
	budgetplugin "github.com/futureagi/agentcc-gateway/internal/plugins/budget"
	"github.com/futureagi/agentcc-gateway/internal/routing"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// hopBudget is a hard $1 org budget and the price of a call by where it goes.
func hopBudget(price func(a budgetplugin.Attempt) float64) *budgetplugin.Plugin {
	tenants := tenant.NewStore()
	tenants.Set("fallback-org", &tenant.OrgConfig{Budgets: &tenant.BudgetsConfig{Enabled: true, DefaultPeriod: "monthly", OrgLimit: 1, HardLimit: true}})
	p := budgetplugin.New(nil, budgetplugin.NewPricingLookup(nil), false, tenants)
	p.SetAdmissionEstimator(func(_ context.Context, rc *models.RequestContext, a budgetplugin.Attempt) budgetplugin.CallEstimate {
		if a.Model == "" {
			a.Model = rc.Model
		}
		return budgetplugin.CallEstimate{State: budgetplugin.Estimated, USD: price(a), Model: a.Model}
	})
	return p
}

// holdBeside admits a call that stays in flight and returns its end.
func holdBeside(t *testing.T, p *budgetplugin.Plugin) (end func()) {
	t.Helper()
	rc := models.AcquireRequestContext()
	rc.Model, rc.Provider = "beside", "elsewhere"
	rc.Metadata["org_id"], rc.Metadata["key_org_id"] = "fallback-org", "fallback-org"
	if res := p.ProcessRequest(context.Background(), rc); res.Error != nil {
		t.Fatalf("the call beside was refused: %s", res.Error.Message)
	}
	return rc.RunFinalizers
}

func skippedForBudget(attempts []models.Attempt) (n int) {
	for _, a := range attempts {
		if a.Outcome == models.OutcomeSkipped && a.Reason == models.ReasonSkippedBudget && a.ErrorClass == models.ErrClassBudget {
			n++
		}
	}
	return n
}

// A fallback model is called only when the budget has room for what it costs.
// Without room the caller gets the first provider's error, and the request log
// says why the fallback was not tried. The fallback's provider was not called,
// so its circuit stays closed.
func TestModelFallbackWaitsForBudgetRoom(t *testing.T) {
	forEachFallbackSource(t, func(t *testing.T, stream, orgChains bool) {
		srv, gateway, up := newFallbackAdmissionServer(t, stream, orgChains, map[string][]string{"primary": {"fallback"}}, nil)
		budget := hopBudget(func(a budgetplugin.Attempt) float64 {
			return map[string]float64{"primary": 0.01, "fallback": 0.6, "beside": 0.5}[a.Model]
		})
		log := &attemptsCapture{}
		srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), budget, log)

		end := holdBeside(t, budget)
		status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream)
		if !strings.Contains(body, `"provider_status":503`) || strings.Contains(body, "budget") {
			t.Errorf("status = %d, body = %s; want the first provider's error", status, body)
		}
		if got := up.served(); len(got) != 0 {
			t.Fatalf("the fallback served %v with $0.49 left for a call of $0.60", got)
		}
		attempts, _, _, _ := log.last()
		if skippedForBudget(attempts) != 1 {
			t.Errorf("attempts = %+v, want one skipped for the budget", attempts)
		}

		end()
		if status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream); status != http.StatusOK {
			t.Errorf("status = %d, body = %s; want the fallback's answer once there is room", status, body)
		}
		attempts, _, _, _ = log.last()
		if skippedForBudget(attempts) != 0 {
			t.Errorf("attempts = %+v, want none skipped", attempts)
		}
	})
}

// The same for the providers a Responses call fails over to.
func TestResponsesFailoverWaitsForBudgetRoom(t *testing.T) {
	for _, stream := range []bool{false, true} {
		t.Run(fmt.Sprintf("stream=%t", stream), func(t *testing.T) {
			var calls atomic.Int32 // to either provider; the first two fail
			cfg := config.DefaultConfig()
			cfg.Auth.Enabled = true
			cfg.Auth.Keys = []config.AuthKeyConfig{{Name: "synthetic", Key: fallbackAdmissionKey, KeyType: "internal", Metadata: map[string]string{"org_id": "fallback-org"}}}
			cfg.Routing.Retry.Enabled = false
			cfg.Routing.DefaultStrategy = "round-robin"
			cfg.Routing.Failover = config.FailoverConfig{Enabled: true, MaxAttempts: 2, OnStatusCodes: []int{503}}
			for _, name := range []string{"p1", "p2"} {
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.Method != http.MethodPost {
						return
					}
					if calls.Add(1) <= 2 {
						w.WriteHeader(http.StatusServiceUnavailable)
						return
					}
					answer := `{"id":"resp_1","object":"response","model":"gpt-5","status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"hi"}]}],"usage":{"input_tokens":1,"output_tokens":1,"total_tokens":2}}`
					if !stream {
						w.Header().Set("Content-Type", "application/json")
						io.WriteString(w, answer)
						return
					}
					w.Header().Set("Content-Type", "text/event-stream")
					fmt.Fprintf(w, "event: response.output_text.delta\ndata: {\"type\":\"response.output_text.delta\",\"delta\":\"hi\"}\n\nevent: response.completed\ndata: {\"type\":\"response.completed\",\"response\":%s}\n\n", answer)
				}))
				t.Cleanup(upstream.Close)
				cfg.Providers[name] = config.ProviderConfig{BaseURL: upstream.URL, APIKey: "k", APIFormat: "openai", Models: []string{"gpt-5"}}
			}
			srv, gateway := newProbeServer(t, cfg, tenant.NewStore())
			budget := hopBudget(func(a budgetplugin.Attempt) float64 {
				switch {
				case a.Model == "beside":
					return 0.5
				case a.Kind == models.AttemptFailover:
					return 0.6
				}
				return 0.01
			})
			log := &attemptsCapture{}
			srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), budget, log)
			post := func() (int, string) {
				req, _ := http.NewRequest(http.MethodPost, gateway.URL+"/v1/responses", strings.NewReader(fmt.Sprintf(`{"model":"gpt-5","input":"hi","stream":%t}`, stream)))
				req.Header.Set("Authorization", "Bearer "+fallbackAdmissionKey)
				req.Header.Set("Content-Type", "application/json")
				resp, err := http.DefaultClient.Do(req)
				if err != nil {
					t.Fatal(err)
				}
				defer resp.Body.Close()
				body, _ := io.ReadAll(resp.Body)
				return resp.StatusCode, string(body)
			}

			end := holdBeside(t, budget)
			if status, body := post(); !strings.Contains(body, "503") || strings.Contains(body, "budget") {
				t.Errorf("status = %d, body = %s; want the first provider's error", status, body)
			}
			if n := calls.Load(); n != 1 {
				t.Fatalf("%d providers were called, want only the first", n)
			}
			if attempts, _, _, _ := log.last(); skippedForBudget(attempts) != 1 {
				t.Errorf("attempts = %+v, want one skipped for the budget", attempts)
			}
			end()
			if status, body := post(); status != http.StatusOK || calls.Load() != 3 {
				t.Errorf("status = %d, body = %s, %d calls in all; want the second provider's answer once there is room", status, body, calls.Load())
			}
		})
	}
}

// A run that sent nothing because the budget had no room answers with the
// budget's refusal; after a provider's error it answers with that.
func TestAttemptLimitErrorOfABudgetSkip(t *testing.T) {
	h := &Handlers{}
	rc := models.AcquireRequestContext()
	rc.BudgetHopRefusal = &models.APIError{Status: http.StatusTooManyRequests, Code: "budget_throttled", RetryAfterSec: 1}
	if err := h.attemptLimitError(httptest.NewRecorder(), rc, routing.SkipHop(nil, models.ReasonSkippedBudget)); err != error(rc.BudgetHopRefusal) {
		t.Errorf("nothing sent: %v, want the budget's refusal", err)
	}
	down := errors.New("down")
	if err := h.attemptLimitError(httptest.NewRecorder(), rc, routing.SkipHop(down, models.ReasonSkippedBudget)); err != down {
		t.Errorf("after a provider's error: %v, want that error", err)
	}
}

// noRetry lets no retry on one provider be sent, as a refused hold does.
type noRetry struct {
	attemptsCapture
	provider string
}

func (n *noRetry) HoldAttempt(_ context.Context, _ *models.RequestContext, kind models.AttemptKind, provider, _ string) *models.APIError {
	if kind == models.AttemptRetry && provider == n.provider {
		return &models.APIError{Status: http.StatusTooManyRequests, Code: "budget_throttled"}
	}
	return nil
}

// A provider that failed keeps that failure on its circuit when its retry is
// not sent: the skipped retry says nothing about the provider, the try before
// it does.
func TestSkippedRetryLeavesTheProvidersFailure(t *testing.T) {
	for _, down := range []string{"probe", "fallback-down"} { // called first, called as the model fallback
		for _, stream := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s/stream=%t", down, stream), func(t *testing.T) {
				var calls atomic.Int32
				upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
					if r.Method == http.MethodPost {
						calls.Add(1)
					}
					w.WriteHeader(http.StatusBadGateway)
				}))
				t.Cleanup(upstream.Close)
				chains := map[string][]string{}
				if down != "probe" {
					chains["primary"] = []string{"second"}
				}
				srv, gateway, _ := newFallbackAdmissionServerWith(t, stream, false, chains, nil, func(cfg *config.Config) {
					if down == "probe" {
						cfg.Providers["probe"] = config.ProviderConfig{BaseURL: upstream.URL, APIFormat: "openai", Models: []string{"primary"}}
					} else {
						cfg.Providers[down] = config.ProviderConfig{BaseURL: upstream.URL, APIFormat: "openai", Models: []string{"second"}}
					}
					cfg.Routing.CircuitBreaker.FailureThreshold = 2
					cfg.Routing.CircuitBreaker.Cooldown = time.Minute
				})
				srv.handlers.tenantStore.Set("fallback-org", &tenant.OrgConfig{Routing: &tenant.RoutingConfig{Retry: &tenant.RetryConfig{
					Enabled: true, MaxRetries: 1, InitialDelay: "1ms", MaxDelay: "1ms", OnStatusCodes: []int{502, 503},
				}}})
				skip := &noRetry{provider: down}
				srv.handlers.engine = pipeline.NewEngine(authplugin.New(srv.keyStore, true), skip)

				// Two failures open the circuit: one from each request. The budget
				// is asked for the first retry; the open circuit may refuse the second.
				for i, want := range []routing.CircuitState{routing.StateClosed, routing.StateOpen} {
					if status, body := probeRequest(t, gateway, "primary", fallbackAdmissionKey, stream); status == http.StatusOK {
						t.Fatalf("body = %s, want an error", body)
					}
					attempts, _, _, _ := skip.last()
					if int(calls.Load()) != i+1 || (i == 0 && skippedForBudget(attempts) != 1) {
						t.Fatalf("%d calls after %d requests, attempts = %+v; want one call each and the retry skipped", calls.Load(), i+1, attempts)
					}
					if state := srv.handlers.healthMonitor.CircuitBreakerRegistry().Get(down).State(); state != want {
						t.Errorf("the circuit is %v after %d failures, want %v", state, i+1, want)
					}
				}
			})
		}
	}
}
