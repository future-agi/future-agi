package guardrails

import (
	"context"
	"encoding/json"
	"errors"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// onePlace gives turns one at a time.
type onePlace struct {
	place chan struct{}
	asked chan struct{}
	turns atomic.Int32
}

func newOnePlace() *onePlace {
	return &onePlace{place: make(chan struct{}, 1), asked: make(chan struct{}, 64)}
}

func (p *onePlace) take(int) func() {
	p.asked <- struct{}{}
	p.place <- struct{}{}
	p.turns.Add(1)
	return sync.OnceFunc(func() { <-p.place })
}

// large is the context of a large answer that waits for its checks.
func (p *onePlace) large(ctx context.Context) context.Context {
	return answer.WithCheckTurns(p.of(ctx, answer.SmallText+1))
}

// of is the context of an answer of size bytes, whose turns are counted from here on.
func (p *onePlace) of(ctx context.Context, size int) context.Context {
	ctx = answer.WithTurns(ctx, p.take)
	answer.InTurn(ctx, size, func() {})
	for len(p.asked) > 0 {
		<-p.asked
	}
	p.turns.Store(0)
	return ctx
}

func (p *onePlace) free() bool { return len(p.place) == 0 }

// comesFree waits until the place is given back.
func (p *onePlace) comesFree(t *testing.T) {
	t.Helper()
	select {
	case p.place <- struct{}{}:
	case <-time.After(20 * time.Second):
		t.Fatal("the turn does not end")
	}
}

// turnCheck is a check that only computes.
type turnCheck struct {
	check func(ctx context.Context)
	runs  atomic.Int32
}

func (c *turnCheck) Name() string       { return "in-turn" }
func (c *turnCheck) Stage() Stage       { return StagePost }
func (c *turnCheck) ComputesOnly() bool { return true }
func (c *turnCheck) Check(ctx context.Context, _ *CheckInput) *CheckResult {
	c.runs.Add(1)
	if c.check != nil {
		c.check(ctx)
	}
	return &CheckResult{Pass: true}
}

// waitingCheck is a check that waits for a service.
type waitingCheck struct{ *turnCheck }

func (waitingCheck) ComputesOnly() bool { return false }

// rewritingCheck is a check that rewrites the answer.
type rewritingCheck struct{ *turnCheck }

func (rewritingCheck) MutatesInput() bool { return true }
func (rewritingCheck) Check(_ context.Context, in *CheckInput) *CheckResult {
	in.Response.Choices[0].Message.Content = json.RawMessage(`"another answer"`)
	return &CheckResult{Score: 1}
}

func turnInput() *CheckInput {
	return &CheckInput{Response: &models.ChatCompletionResponse{Choices: []models.Choice{
		{Message: models.Message{Role: "assistant", Content: json.RawMessage(`"an answer"`)}}}}}
}

// checkRunners run one check on an answer with a time limit: a rule of the config file, and
// a check of an organization or of a key's policy.
var checkRunners = map[string]func(ctx context.Context, g Guardrail, limit time.Duration) error{
	"config rule": func(ctx context.Context, g Guardrail, limit time.Duration) error {
		cr, _ := (&Engine{}).runSync(ctx, resolvedRule{guardrail: g, action: ActionBlock, threshold: 0.5, timeout: limit}, ActionBlock, 0.5, turnInput(), false)
		return checkResultError(cr)
	},
	"organization check": func(ctx context.Context, g Guardrail, limit time.Duration) error {
		return checkResultError((&GuardrailPlugin{}).runGuardrailSafe(ctx, g, turnInput(), limit, false))
	},
}

func eachRunner(t *testing.T, test func(t *testing.T, run func(ctx context.Context, g Guardrail, limit time.Duration) error)) {
	for name, run := range checkRunners {
		t.Run(name, func(t *testing.T) { test(t, run) })
	}
}

func got[T any](t *testing.T, what string, c <-chan T) (v T) {
	t.Helper()
	select {
	case v = <-c:
	case <-time.After(20 * time.Second):
		t.Fatalf("no %s", what)
	}
	return v
}

// A check waits for its turn, and has its whole time then.
func TestTheTimeOfACheckStartsWithItsTurn(t *testing.T) {
	eachRunner(t, func(t *testing.T, run func(context.Context, Guardrail, time.Duration) error) {
		const limit, wait = 5 * time.Second, 3 * time.Second
		p := newOnePlace()
		ctx := p.large(t.Context())
		leave := p.take(1)
		<-p.asked
		check := &turnCheck{check: func(ctx context.Context) {
			if end, ok := ctx.Deadline(); !ok || time.Until(end) <= limit-wait {
				t.Errorf("the check has %v of its %v", time.Until(end), limit)
			}
		}}
		ended := make(chan error, 1)
		go func() { ended <- run(ctx, check, limit) }()
		got(t, "check that asks for its turn", p.asked)
		time.Sleep(wait)
		if n := check.runs.Load(); n != 0 {
			t.Errorf("%d runs before the turn", n)
		}
		leave()
		if err := got(t, "end of the check", ended); err != nil || check.runs.Load() != 1 || !p.free() {
			t.Errorf("%v after %d runs, place free %v", err, check.runs.Load(), p.free())
		}
	})
}

// A check that goes on after its time keeps its turn: it is still at work.
func TestACheckKeepsItsTurnUntilItEnds(t *testing.T) {
	eachRunner(t, func(t *testing.T, run func(context.Context, Guardrail, time.Duration) error) {
		p := newOnePlace()
		goOn := make(chan struct{})
		if err := run(p.large(t.Context()), &turnCheck{check: func(context.Context) { <-goOn }}, 20*time.Millisecond); !errors.Is(err, context.DeadlineExceeded) {
			t.Errorf("the check ended with %v", err)
		}
		if p.free() {
			t.Error("the turn ended before the check")
		}
		close(goOn)
		p.comesFree(t)
	})
}

func TestTheTurnOfACheckEndsWithAPanic(t *testing.T) {
	eachRunner(t, func(t *testing.T, run func(context.Context, Guardrail, time.Duration) error) {
		p := newOnePlace()
		if err := run(p.large(t.Context()), &turnCheck{check: func(context.Context) { panic("synthetic") }}, time.Minute); err == nil {
			t.Error("no error")
		}
		p.comesFree(t)
	})
}

// A check whose answer needs it no more when its turn comes gives the turn back.
func TestACheckThatIsNotWantedAnyMoreDoesNotRun(t *testing.T) {
	eachRunner(t, func(t *testing.T, run func(context.Context, Guardrail, time.Duration) error) {
		p := newOnePlace()
		ctx, cancel := context.WithCancel(p.large(t.Context()))
		leave := p.take(1)
		<-p.asked
		check := &turnCheck{}
		ended := make(chan error, 1)
		go func() { ended <- run(ctx, check, time.Minute) }()
		got(t, "check that asks for its turn", p.asked)
		cancel()
		leave()
		got(t, "end of the check", ended)
		p.comesFree(t)
		if n := check.runs.Load(); n != 0 {
			t.Errorf("%d runs", n)
		}
	})
}

// Only a check that computes takes a turn, and only on a large answer that waits for its
// checks. All others start while no place is free.
func TestOtherChecksStartAtOnce(t *testing.T) {
	for name, tc := range map[string]struct {
		ctx   func(p *onePlace, ctx context.Context) context.Context
		check Guardrail
	}{
		"an answer that does not wait": {func(p *onePlace, ctx context.Context) context.Context { return p.of(ctx, 1<<20) }, &turnCheck{}},
		"a small answer": {func(p *onePlace, ctx context.Context) context.Context {
			return answer.WithCheckTurns(p.of(ctx, answer.SmallText))
		}, &turnCheck{}},
		"no turns":              {func(_ *onePlace, ctx context.Context) context.Context { return answer.WithCheckTurns(ctx) }, &turnCheck{}},
		"a check that waits":    {(*onePlace).large, waitingCheck{&turnCheck{}}},
		"a check with no mark":  {(*onePlace).large, requestOnly{}},
		"a wrapped check waits": {(*onePlace).large, selectedTextCheck{waitingCheck{&turnCheck{}}}},
	} {
		t.Run(name, func(t *testing.T) {
			eachRunner(t, func(t *testing.T, run func(context.Context, Guardrail, time.Duration) error) {
				p := newOnePlace()
				ctx := tc.ctx(p, t.Context())
				p.place <- struct{}{}
				ended := make(chan error, 1)
				go func() { ended <- run(ctx, tc.check, time.Minute) }()
				if err := got(t, "end of the check", ended); err != nil {
					t.Error(err)
				}
			})
		})
	}
}

// A check that wraps another one has the mark by its own method, and one that stands in for
// another has none.
func TestComputingChecker_IsNotTakenFromAWrappedCheck(t *testing.T) {
	computes := func(g Guardrail) bool {
		c, ok := g.(ComputingChecker)
		return ok && c.ComputesOnly()
	}
	for name, tc := range map[string]struct {
		check Guardrail
		want  bool
	}{
		"the check":                     {&turnCheck{}, true},
		"text view":                     {selectedTextCheck{&turnCheck{}}, true},
		"text view of one that waits":   {selectedTextCheck{waitingCheck{&turnCheck{}}}, false},
		"text view of one with no mark": {selectedTextCheck{requestOnly{}}, false},
		"invalid threshold":             {invalidSelectedThreshold{Guardrail: &turnCheck{}}, false},
		"unavailable":                   {unavailableKeyPolicyCheck{name: "x"}, false},
	} {
		if got := computes(tc.check); got != tc.want {
			t.Errorf("%s: %v, want %v", name, got, tc.want)
		}
	}
}

// Each copy of the answer is a step with a turn of its own, also for a check that waits.
func TestTheCopiesForTheChecksTakeTurns(t *testing.T) {
	computes, waits := &turnCheck{}, waitingCheck{&turnCheck{}}
	org := func(g Guardrail) orgCheck {
		return orgCheck{name: g.Name(), g: g, action: ActionBlock, check: &tenant.GuardrailCheck{Enabled: true, Action: "block", ConfidenceThreshold: 0.5}}
	}
	plugin, rewrites := &GuardrailPlugin{}, rewritingCheck{&turnCheck{}}
	input := func(Guardrail) *CheckInput { return turnInput() }
	inspected := turnInput()
	inspected.InspectionOnly = true
	for name, tc := range map[string]struct {
		run   func(ctx context.Context)
		turns int32
	}{
		"a rule that reads": {func(ctx context.Context) {
			(&Engine{}).runSync(ctx, resolvedRule{guardrail: computes, timeout: time.Minute}, ActionBlock, 0.5, turnInput(), false)
		}, 1},
		"a rule on a copy": {func(ctx context.Context) {
			(&Engine{}).runSync(ctx, resolvedRule{guardrail: computes, timeout: time.Minute}, ActionBlock, 0.5, inspected, false)
		}, 2},
		"a rule that rewrites": {func(ctx context.Context) {
			(&Engine{}).runSync(ctx, resolvedRule{guardrail: rewrites, timeout: time.Minute}, ActionRedact, 0.5, turnInput(), false)
		}, 3},
		"a check that rewrites": {func(ctx context.Context) {
			plugin.runOrgCheckForRule(ctx, orgCheck{g: rewrites, check: &tenant.GuardrailCheck{Enabled: true, Action: "redact", ConfidenceThreshold: 0.5}}, turnInput(), time.Minute, false)
		}, 3},
		"checks one after another": {func(ctx context.Context) {
			plugin.runOrgChecksSequential(ctx, []orgCheck{org(computes), org(waits)}, input, time.Minute, false)
		}, 3},
		"checks at the same time": {func(ctx context.Context) {
			plugin.runOrgChecksParallel(ctx, []orgCheck{org(computes), org(computes), org(waits)}, input, time.Minute, false)
		}, 5},
		"a policy that only reports": {func(ctx context.Context) {
			plugin.simulateKeyPolicy(ctx, []orgCheck{org(computes)}, turnInput(), time.Minute, true)
		}, 3},
	} {
		t.Run(name, func(t *testing.T) {
			p := newOnePlace()
			ctx, ended := p.large(t.Context()), make(chan struct{})
			go func() {
				defer close(ended)
				tc.run(ctx)
			}()
			got(t, "end of the checks: a turn waits for another one", ended)
			p.comesFree(t)
			if n := p.turns.Load(); n != tc.turns {
				t.Errorf("%d turns, want %d", n, tc.turns)
			}
		})
	}
}
