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
	before := runtime.GOMAXPROCS(1) // one place: a step that waits for a second one never ends
	t.Cleanup(func() { runtime.GOMAXPROCS(before) })
	g := newPostBlockGateway(t, setup)
	keepPlaces(g.srv)
	return g, runs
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
// together, the organization's check gets its copy, and the check reads it. No step waits
// for another turn while it has one.
func TestTheChecksOfAHeldStreamTakeTurns(t *testing.T) {
	for _, by := range []string{byConfigRule, byOrganization, byKeyPolicy} {
		for _, rt := range heldRoutes {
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
				want := map[string]int32{byConfigRule: 2, byOrganization: 3, byKeyPolicy: 4}[by]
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
				select {
				case <-ended:
					t.Error("the answer went out before its turn")
				case <-time.After(100 * time.Millisecond):
				}
				if n := runs.Load(); n == 0 {
					t.Error("no check while the stream is read")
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
				want = 2 // the text for the last check, and that check
			}
			if n := turns.Load(); n != want {
				t.Errorf("%d turns, want %d", n, want)
			}
		})
	}
}
