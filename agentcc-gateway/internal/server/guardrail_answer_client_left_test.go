package server

import (
	"context"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"reflect"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/cache"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// leaveKey holds the function by which a test's client leaves.
type leaveKey struct{}

// slowAnswerCheck reads the answer for a while. The client leaves meanwhile.
type slowAnswerCheck struct {
	result       guardrails.CheckResult
	hangs        bool
	whileRunning func()
	running, ran atomic.Int32
	ended, most  atomic.Int32
}

func (*slowAnswerCheck) Name() string            { return "slow-answer" }
func (*slowAnswerCheck) Stage() guardrails.Stage { return guardrails.StagePost }
func (c *slowAnswerCheck) Check(ctx context.Context, _ *guardrails.CheckInput) *guardrails.CheckResult {
	c.ran.Add(1)
	now := c.running.Add(1)
	defer c.running.Add(-1)
	for most := c.most.Load(); now > most && !c.most.CompareAndSwap(most, now); most = c.most.Load() {
	}
	if leave, ok := ctx.Value(leaveKey{}).(context.CancelFunc); ok {
		leave()
	}
	if c.whileRunning != nil {
		c.whileRunning()
	}
	wait := 30 * time.Millisecond
	if c.hangs {
		wait = time.Minute
	}
	select {
	case <-ctx.Done():
		return &guardrails.CheckResult{Err: ctx.Err()}
	case <-time.After(wait):
	}
	c.ended.Add(1)
	result := c.result
	return &result
}

// chatAndLeave sends a chat request whose client leaves when the check on the
// answer runs, or stays.
func (g *postBlockGateway) chatAndLeave(leaves bool) (int, string) {
	req := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"gpt-4o","messages":[{"role":"user","content":"hello"}]}`))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+postBlockKey)
	ctx, cancel := context.WithCancel(req.Context())
	defer cancel()
	if leaves {
		ctx = context.WithValue(ctx, leaveKey{}, cancel)
	}
	w := httptest.NewRecorder()
	g.srv.httpServer.Handler.ServeHTTP(w, req.WithContext(ctx))
	return w.Code, w.Body.String()
}

// What the log and the cache keep of an answer does not depend on whether the
// client waits for its checks.
func TestAnswerChecks_AClientThatLeavesMakesNoDifference(t *testing.T) {
	for _, tc := range []struct {
		name          string
		result        guardrails.CheckResult
		hangs, cached bool
		failOpen      bool
	}{
		{name: "passes", result: guardrails.CheckResult{Pass: true}, cached: true},
		{name: "blocks", result: guardrails.CheckResult{Score: 1, Message: "found"}},
		{name: "blocks, fail_open", result: guardrails.CheckResult{Score: 1, Message: "found"}, failOpen: true},
		{name: "fails", result: guardrails.CheckResult{Err: errors.New("synthetic")}},
		{name: "fails, fail_open", result: guardrails.CheckResult{Err: errors.New("synthetic")}, failOpen: true, cached: true},
		{name: "takes longer than its limit", hangs: true},
		{name: "takes longer than its limit, fail_open", hangs: true, failOpen: true, cached: true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			kept := map[bool]map[string]any{}
			for _, leaves := range []bool{false, true} {
				check := &slowAnswerCheck{result: tc.result, hangs: tc.hangs}
				store := cache.NewStore(10)
				limit := time.Minute
				if tc.hangs {
					limit = 300 * time.Millisecond
				}
				g := newPostBlockGateway(t, postBlockSetup{staticRule: "slow-answer", checks: map[string]guardrails.Guardrail{"slow-answer": check},
					failOpen: tc.failOpen, capture: true, priced: true, cache: store, checkTimeout: limit})
				start := time.Now()
				g.chatAndLeave(leaves)
				if d := time.Since(start); d > 30*time.Second {
					t.Errorf("leaves %v: took %s with a limit of %s for the check", leaves, d, limit)
				}
				entry := g.entry(t)
				body := fmt.Sprint(entry["response_body"])
				if got := strings.Contains(body, postBlockLeak); got != tc.cached {
					t.Errorf("leaves %v: the answer is in the log = %v, want %v: %s", leaves, got, tc.cached, body)
				}
				if got := store.Len() > 0; got != tc.cached {
					t.Errorf("leaves %v: the answer is in the cache = %v, want %v", leaves, got, tc.cached)
				}
				kept[leaves] = map[string]any{}
				for _, field := range []string{"response_body", "cost", "guardrail_triggered", "guardrail_results", "prompt_tokens", "completion_tokens", "cost_source", "error_code"} {
					kept[leaves][field] = entry[field]
				}
			}
			if !reflect.DeepEqual(kept[true], kept[false]) {
				t.Errorf("log of a client that left\n%v\nof one that stayed\n%v", kept[true], kept[false])
			}
		})
	}
}

// A client that leaves keeps its place until the checks on its answer have
// ended, so many of them cannot start more checks than calls may run.
func TestAnswerChecks_ClientsThatLeaveKeepTheirPlace(t *testing.T) {
	const limit, clients = 4, 60
	check := &slowAnswerCheck{result: guardrails.CheckResult{Pass: true}}
	g := newPostBlockGateway(t, postBlockSetup{staticRule: "slow-answer", checks: map[string]guardrails.Guardrail{"slow-answer": check},
		priced: true, maxInFlight: limit})
	var wg sync.WaitGroup
	for range clients {
		wg.Go(func() {
			for {
				if code, _ := g.chatAndLeave(true); code != http.StatusServiceUnavailable || check.ran.Load() >= clients/2 {
					return
				}
				time.Sleep(5 * time.Millisecond)
			}
		})
	}
	wg.Wait()
	if check.most.Load() > limit {
		t.Errorf("%d checks at once, want at most %d", check.most.Load(), limit)
	}
	if check.ran.Load() < limit || check.ended.Load() != check.ran.Load() {
		t.Errorf("%d checks ran, %d to their end", check.ran.Load(), check.ended.Load())
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	g.flusher.Close(ctx)
	g.logs.mu.Lock()
	defer g.logs.mu.Unlock()
	costs := 0
	for _, entry := range g.logs.entries {
		if cost := fmt.Sprint(entry["cost"]); cost != "<nil>" && cost != "0" {
			costs++
		}
	}
	if costs != int(check.ran.Load()) {
		t.Errorf("%d calls with a cost in the log, want one for each of the %d that a provider answered", costs, check.ran.Load())
	}
}

// A stop of the gateway ends the checks on an answer, whether or not the client
// still waits, and the call has its record. A check that a stop ended did not
// pass.
func TestAnswerChecks_EndWithTheGatewaysStop(t *testing.T) {
	checks := map[string]*tenant.GuardrailCheck{"slow-answer": {Enabled: true, Action: "block"}}
	for _, tc := range []struct {
		name  string
		setup postBlockSetup
	}{
		{"rule", postBlockSetup{staticRule: "slow-answer"}},
		{"organization", postBlockSetup{orgChecks: checks}},
		{"key policy", postBlockSetup{keyPolicies: []*tenant.KeyGuardrailPolicy{{ID: "p", Name: "P", Mode: "enforce", KeyIDs: []string{"cfg_1"}, Checks: checks}}}},
	} {
		for _, leaves := range []bool{false, true} {
			t.Run(fmt.Sprintf("%s, leaves %v", tc.name, leaves), func(t *testing.T) {
				check := &slowAnswerCheck{hangs: true}
				store := cache.NewStore(10)
				setup := tc.setup
				setup.checks = map[string]guardrails.Guardrail{"slow-answer": check}
				setup.capture, setup.priced, setup.cache, setup.checkTimeout = true, true, store, 2*time.Minute
				g := newPostBlockGateway(t, setup)
				check.whileRunning = func() { g.srv.cancelRequests(errServerShutdown) }
				start := time.Now()
				code, answer := g.chatAndLeave(leaves)
				if !leaves && (code != http.StatusServiceUnavailable || strings.Contains(answer, postBlockLeak)) {
					t.Errorf("a client that waits got %d %s, want 503 without the answer", code, answer)
				}
				if d := time.Since(start); d > 30*time.Second || check.ran.Load() != 1 || check.ended.Load() != 0 {
					t.Errorf("took %s, %d checks ran and %d to their end, want one that the stop ended", d, check.ran.Load(), check.ended.Load())
				}
				if body := fmt.Sprint(g.entry(t)["response_body"]); strings.Contains(body, postBlockLeak) || store.Len() != 0 {
					t.Errorf("an answer whose check did not finish is kept: log %s, cache %d", body, store.Len())
				}
			})
		}
	}
}
