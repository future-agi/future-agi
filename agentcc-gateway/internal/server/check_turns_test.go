package server

import (
	"context"
	"net/http"
	"net/http/httptest"
	"runtime"
	"slices"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/guardrails"
	"github.com/futureagi/agentcc-gateway/internal/guardrails/leakage"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// turnCountedCheck is data-leakage-prevention that counts its runs.
type turnCountedCheck struct {
	*leakage.LeakageGuardrail
	runs *atomic.Int32
}

func (c turnCountedCheck) Check(ctx context.Context, in *guardrails.CheckInput) *guardrails.CheckResult {
	c.runs.Add(1)
	return c.LeakageGuardrail.Check(ctx, in)
}

// largeDeltas are a large answer in twelve parts.
var largeDeltas = slices.Repeat([]string{largeAnswer[:len(largeAnswer)/12]}, 12)

const countedName = "counted"

const (
	byConfigRule   = "config rule"
	byOrganization = "organization check"
	byKeyPolicy    = "key policy"
)

// checkedGateway has one check on the answer, that blocks or only warns: as a rule of the
// config file or as a check of the organization. In a policy for the key it warns, beside a
// rule that blocks.
func checkedGateway(t *testing.T, by, action string, setup postBlockSetup) (*postBlockGateway, *atomic.Int32) {
	runs := new(atomic.Int32)
	setup.checks = map[string]guardrails.Guardrail{countedName: turnCountedCheck{leakage.New(nil), runs}}
	setup.action = action
	checks := map[string]*tenant.GuardrailCheck{countedName: {Enabled: true, Action: action, ConfidenceThreshold: 0.1}}
	switch by {
	case byConfigRule:
		setup.staticRule = countedName
	case byOrganization:
		setup.orgChecks = checks
	case byKeyPolicy:
		checks[countedName].Action = "warn"
		setup.staticRule = leakageCheck
		setup.keyPolicies = []*tenant.KeyGuardrailPolicy{{ID: "p", Name: "P", Priority: 1, Mode: "enforce", KeyIDs: []string{"cfg_1"}, Checks: checks}}
	}
	return onePlaceGateway(t, setup), runs
}

// onePlaceGateway works on one large answer at once: a step that waits for a second turn
// while it has one never ends.
func onePlaceGateway(t *testing.T, setup postBlockSetup) *postBlockGateway {
	before := runtime.GOMAXPROCS(1)
	t.Cleanup(func() { runtime.GOMAXPROCS(before) })
	setup.checkTimeout = time.Minute // a large answer on one processor
	g := newPostBlockGateway(t, setup)
	keepPlaces(g.srv)
	return g
}

func (g *postBlockGateway) start(ctx context.Context, rt heldRoute) (w *httptest.ResponseRecorder, ended chan struct{}) {
	req := httptest.NewRequestWithContext(ctx, http.MethodPost, rt.path, strings.NewReader(rt.body))
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Authorization", "Bearer "+postBlockKey)
	req.Header.Set("x-api-key", postBlockKey)
	req.Header.Set("anthropic-version", "2023-06-01")
	w, ended = httptest.NewRecorder(), make(chan struct{})
	go func() {
		defer close(ended)
		g.srv.httpServer.Handler.ServeHTTP(w, req)
	}()
	return w, ended
}

// tellsItsEnd is the stream of deltas, and a channel that gets a value when it was sent.
func tellsItsEnd(deltas []string) (http.HandlerFunc, chan struct{}) {
	sent, stream := make(chan struct{}, 16), serveStreamedAnswer(deltas)
	return func(w http.ResponseWriter, r *http.Request) {
		stream(w, r)
		sent <- struct{}{}
	}, sent
}

// Each large step at the end of a held stream has a turn of its own: the answer is put
// together, each check gets its copy, and the check reads it. No step waits for another turn
// while it has one.
func TestTheChecksOfAHeldStreamTakeTurns(t *testing.T) {
	routes := append(slices.Clone(heldRoutes), heldRoute{"responses, translated", "/v1/responses",
		strings.Replace(responsesBody(true), "gpt-4o", postBlockClaude, 1), openaiWire})
	for _, by := range []string{byConfigRule, byOrganization, byKeyPolicy} {
		for _, rt := range routes {
			if by == byKeyPolicy && rt.name != "messages, pass-through" {
				continue
			}
			t.Run(by+"/"+rt.name, func(t *testing.T) {
				upstream, sent := tellsItsEnd(largeDeltas)
				g, runs := checkedGateway(t, by, "block", postBlockSetup{upstream: upstream})
				leave := takeEveryPlace(t, g.srv)
				w, ended := g.start(t.Context(), rt)
				waitFor(t, "the answer of the provider", sent)
				select {
				case <-ended:
					t.Error("the answer went out before its turn")
				case <-time.After(100 * time.Millisecond):
				}
				if n := runs.Load(); n != 0 {
					t.Errorf("%d checks before their turn", n)
				}
				leave()
				waitFor(t, "the request", ended)
				if runs.Load() != 1 || w.Code != http.StatusOK || w.Body.Len() < len(largeAnswer) {
					t.Errorf("%d checks, answer %d with %d bytes", runs.Load(), w.Code, w.Body.Len())
				}
				takeEveryPlace(t, g.srv)()

				var turns atomic.Int32
				_, ended = g.start(countTurns(t.Context(), &turns), rt)
				waitFor(t, "the request", ended)
				want := map[string]int32{byConfigRule: 5, byOrganization: 3, byKeyPolicy: 7}[by]
				if strings.HasSuffix(rt.name, "pass-through") {
					want++ // the copy that a policy for the key reads
				}
				if n := turns.Load(); n != want {
					t.Errorf("%d turns, want %d", n, want)
				}
			})
		}
	}
}

// A stream that goes out as it comes does not wait for a turn of its check.
func TestTheCheckOfAStreamThatIsNotHeldStartsAtOnce(t *testing.T) {
	for _, by := range []string{byConfigRule, byOrganization} {
		for _, rt := range heldRoutes {
			t.Run(by+"/"+rt.name, func(t *testing.T) {
				g, runs := checkedGateway(t, by, "warn", postBlockSetup{upstream: serveStreamedAnswer(largeDeltas)})
				leave := takeEveryPlace(t, g.srv)
				defer leave()
				w, ended := g.start(t.Context(), rt)
				waitFor(t, "the request", ended)
				if runs.Load() != 1 || w.Body.Len() < len(largeAnswer) {
					t.Errorf("%d checks, %d bytes", runs.Load(), w.Body.Len())
				}
			})
		}
	}
}

// The streaming checker checks while the stream is read, without a turn. Only its last
// check, at the end of a stream that it holds, waits.
func TestTheLastCheckOfTheStreamingCheckerTakesATurn(t *testing.T) {
	for action, held := range map[string]bool{"stop": true, "disclaimer": false} {
		t.Run(action, func(t *testing.T) {
			upstream, sent := tellsItsEnd(largeDeltas)
			g, runs := checkedGateway(t, byConfigRule, map[bool]string{true: "block", false: "warn"}[held], postBlockSetup{upstream: upstream,
				streaming: &config.StreamingGuardrailConfig{Enabled: true, CheckInterval: len(largeAnswer) * 2 / 3, FailureAction: action}})
			leave := takeEveryPlace(t, g.srv)
			w, ended := g.start(t.Context(), heldRoutes[0])
			waitFor(t, "the answer of the provider", sent)
			if held {
				for end := time.Now().Add(20 * time.Second); runs.Load() == 0; time.Sleep(time.Millisecond) {
					if time.Now().After(end) {
						t.Fatal("no check while the stream is read")
					}
				}
				select {
				case <-ended:
					t.Error("the answer went out before its turn")
				case <-time.After(100 * time.Millisecond):
				}
				leave()
			}
			waitFor(t, "the request", ended)
			if w.Body.Len() < len(largeAnswer) {
				t.Errorf("%d bytes", w.Body.Len())
			}
			if !held {
				leave()
			}
			var turns atomic.Int32
			_, ended = g.start(countTurns(t.Context(), &turns), heldRoutes[0])
			waitFor(t, "the request", ended)
			want := int32(0)
			if held {
				want = 4 // the text for the last check, two copies of it, and that check
			}
			if n := turns.Load(); n != want {
				t.Errorf("%d turns, want %d", n, want)
			}
		})
	}
}

// computingRedactor is a rule that takes a word out of the answer.
type computingRedactor struct{ streamResponseRedactor }

func (computingRedactor) ComputesOnly() bool { return true }

// A held stream whose rule rewrites the answer has a turn for each large step too: the
// text and its copies, the check, taking its rewrite over, and writing the answer anew.
// The checks of the organization that come after it have theirs. A stream that only the
// streaming checker keeps back does not wait.
func TestARewrittenAnswerTakesTurnsWhenItIsHeld(t *testing.T) {
	for _, c := range []struct {
		name, action string
		organization bool // has a check that blocks
		turns        int32
	}{
		{name: "held for the rule", action: "block", turns: 7},
		{name: "held for the rule and the organization", action: "block", organization: true, turns: 10},
		{name: "not held", action: "redact"},
	} {
		t.Run(c.name, func(t *testing.T) {
			upstream, sent := tellsItsEnd(append(slices.Clone(largeDeltas), "DROP "+"TABLE"))
			runs := new(atomic.Int32)
			setup := postBlockSetup{upstream: upstream, staticRule: "redactor", action: c.action,
				checks:    map[string]guardrails.Guardrail{"redactor": computingRedactor{}, countedName: turnCountedCheck{leakage.New(nil), runs}},
				streaming: &config.StreamingGuardrailConfig{Enabled: true, CheckInterval: 1 << 30, FailureAction: "redact"}}
			if c.organization {
				setup.orgChecks = map[string]*tenant.GuardrailCheck{countedName: {Enabled: true, Action: "block", ConfidenceThreshold: 0.1}}
			}
			g := onePlaceGateway(t, setup)
			leave := takeEveryPlace(t, g.srv)
			w, ended := g.start(t.Context(), heldRoutes[0])
			waitFor(t, "the answer of the provider", sent)
			if c.turns > 0 {
				select {
				case <-ended:
					t.Error("the answer went out before its turn")
				case <-time.After(100 * time.Millisecond):
				}
				leave()
			}
			waitFor(t, "the request", ended)
			leave()
			if body := w.Body.String(); len(body) < len(largeAnswer) || !strings.Contains(body, "[REDACTED]") || strings.Contains(body, "DROP "+"TABLE") {
				t.Errorf("%d bytes, not as the rule left them", len(body))
			}
			if want := c.organization; (runs.Load() == 1) != want {
				t.Errorf("%d checks of the organization", runs.Load())
			}

			var turns atomic.Int32
			_, ended = g.start(countTurns(t.Context(), &turns), heldRoutes[0])
			waitFor(t, "the request", ended)
			if n := turns.Load(); n != c.turns {
				t.Errorf("%d turns, want %d", n, c.turns)
			}
		})
	}
}
