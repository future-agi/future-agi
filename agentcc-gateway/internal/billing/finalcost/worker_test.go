package finalcost

import (
	"bytes"
	"context"
	"errors"
	"log/slog"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/billing"
	"github.com/futureagi/agentcc-gateway/internal/billing/inclusive"
)

// oneCall is a Store with one call. The store in Redis has its own tests.
type oneCall struct {
	rec    *Record
	due    time.Time
	token  string
	claims int
	fail   func(op string) error
}

func (s *oneCall) failure(op string) error {
	if s.fail == nil {
		return nil
	}
	return s.fail(op)
}

func (s *oneCall) Save(context.Context, Record, time.Time, Limits) error { panic("not used") }

func (s *oneCall) Claim(_ context.Context, now, leaseEnd time.Time) (*Claim, error) {
	if s.rec == nil || s.due.After(now) {
		return nil, s.failure("claim")
	}
	s.claims++
	s.token, s.due = time.Duration(s.claims).String(), leaseEnd
	return &Claim{Record: *s.rec, Token: s.token}, nil
}

func (s *oneCall) Update(_ context.Context, c *Claim, due time.Time) error {
	if err := s.failure("update"); err != nil {
		return err
	}
	if c.Token != s.token {
		return ErrLost
	}
	rec := c.Record
	s.rec, s.due = &rec, due
	return nil
}

func (s *oneCall) Pause(context.Context, string, time.Time) error { return s.failure("pause") }

func (s *oneCall) End(_ context.Context, c *Claim) error {
	if err := s.failure("end"); err != nil {
		return err
	}
	if c.Token != s.token {
		return ErrLost
	}
	s.rec = nil
	return nil
}

var ended = time.Date(2026, 3, 1, 12, 0, 0, 0, time.UTC)

const fallbackMicros = 47_000

type lab struct {
	*Worker
	store   *oneCall
	clock   time.Time
	asked   []time.Duration // when the cost was asked for, after the end
	settled []int64
}

// newLab is a worker whose nth lookup is answered by answers[n]; the last one goes on.
func newLab(t *testing.T, answers ...any) *lab {
	t.Helper()
	l := &lab{clock: ended, store: &oneCall{due: ended.Add(2 * time.Second), rec: &Record{
		OrgID: "org", HoldID: "req", EndedAt: ended, Fallback: billing.Settlement{BilledMicros: fallbackMicros},
	}}}
	l.Worker = &Worker{
		Store:   l.store,
		Lookups: []time.Duration{2 * time.Second, 5 * time.Second, 10 * time.Second, 60 * time.Second, 600 * time.Second},
		Now:     func() time.Time { return l.clock },
		Cost: func(context.Context, Record) (int64, error) {
			answer := answers[min(len(l.asked), len(answers)-1)]
			l.asked = append(l.asked, l.clock.Sub(ended))
			if err, failed := answer.(error); failed {
				return 0, err
			}
			return int64(answer.(int)), nil
		},
		AtCost: func(_ Record, micros int64) billing.Settlement { return billing.Settlement{BilledMicros: micros} },
		Settle: func(_ context.Context, rec Record) error {
			l.settled = append(l.settled, rec.Decided.BilledMicros)
			return nil
		},
	}
	return l
}

// run goes from one due time to the next until the call is removed.
func (l *lab) run(t *testing.T) {
	t.Helper()
	for range 200 {
		if l.store.rec == nil {
			return
		}
		if l.store.due.After(l.clock) {
			l.clock = l.store.due
		}
		l.Step(context.Background())
	}
	t.Fatal("the call still waits after 200 steps")
}

func seconds(s ...float64) (out []time.Duration) {
	for _, v := range s {
		out = append(out, time.Duration(v*float64(time.Second)))
	}
	return out
}

func TestCostIsFinalWhenToldTwice(t *testing.T) {
	notYet := errors.New("not yet")
	never := inclusive.ErrNoCost
	tooMany := inclusive.TooManyLookupsError{}
	for name, tc := range map[string]struct {
		answers []any
		charged int64
		asked   []time.Duration
	}{
		"the same at once":             {[]any{90, 90}, 90, seconds(2, 7)},
		"lower than the fallback":      {[]any{1, 1}, 1, seconds(2, 7)},
		"higher than the fallback":     {[]any{99_000, 99_000}, 99_000, seconds(2, 7)},
		"not there at first":           {[]any{notYet, notYet, 90, 90}, 90, seconds(2, 5, 10, 15)},
		"grows, then stays":            {[]any{50, 90, 90}, 90, seconds(2, 7, 10)},
		"no answer between two":        {[]any{90, notYet, 90}, 90, seconds(2, 7, 10)},
		"0, then a cost":               {[]any{0, 90, 90}, 90, seconds(2, 5, 10)},
		"0 between two":                {[]any{90, 0, 90, 90}, 90, seconds(2, 7, 10, 15)},
		"always 0":                     {[]any{0}, fallbackMicros, seconds(2, 5, 10, 60, 600)},
		"never there":                  {[]any{notYet}, fallbackMicros, seconds(2, 5, 10, 60, 600)},
		"another one each time":        {[]any{10, 20, 30, 40, 50, 60}, fallbackMicros, seconds(2, 7, 10, 60, 600)},
		"there at the last lookup":     {[]any{notYet, notYet, notYet, notYet, 90, 90}, 90, seconds(2, 5, 10, 60, 600, 605)},
		"changes after the last":       {[]any{notYet, notYet, notYet, notYet, 90, 91}, fallbackMicros, seconds(2, 5, 10, 60, 600, 605)},
		"too many lookups":             {[]any{tooMany, 90, 90}, 90, seconds(2, 7, 12)},
		"too many at the last lookup":  {[]any{notYet, notYet, notYet, notYet, tooMany, 90, 90}, 90, seconds(2, 5, 10, 60, 600, 605, 610)},
		"the provider refuses":         {[]any{never}, fallbackMicros, seconds(2)},
		"refuses after the first cost": {[]any{90, never}, fallbackMicros, seconds(2, 7)},
	} {
		t.Run(name, func(t *testing.T) {
			l := newLab(t, tc.answers...)
			l.run(t)
			if len(l.settled) != 1 || l.settled[0] != tc.charged {
				t.Errorf("settled at %v, want once at %d", l.settled, tc.charged)
			}
			if len(l.asked) != len(tc.asked) {
				t.Fatalf("asked at %v, want %v", l.asked, tc.asked)
			}
			for i := range tc.asked {
				if l.asked[i] != tc.asked[i] {
					t.Fatalf("asked at %v, want %v", l.asked, tc.asked)
				}
			}
		})
	}
}

// Workers that were away for longer than the longest wait still take a final cost.
func TestLateWorkerAsksBeforeTheFallback(t *testing.T) {
	l := newLab(t, 90)
	l.clock = ended.Add(3 * time.Hour)
	l.run(t)
	if len(l.settled) != 1 || l.settled[0] != 90 || len(l.asked) != 2 {
		t.Fatalf("settled at %v after %d lookups, want 90 after 2", l.settled, len(l.asked))
	}
}

// A call that waits when the lookups are turned off is still settled.
func TestNoLookupsSettlesWhatWaits(t *testing.T) {
	l := newLab(t, errors.New("not yet"))
	l.Lookups = nil
	l.run(t)
	if len(l.settled) != 1 || l.settled[0] != fallbackMicros || len(l.asked) != 1 {
		t.Fatalf("settled at %v after %d lookups", l.settled, len(l.asked))
	}
}

func TestDecidedAmountOutlivesTheWorker(t *testing.T) {
	l := newLab(t, 90, 90, 55, 55)
	settle, down := l.Settle, true
	l.Settle = func(ctx context.Context, rec Record) error {
		if down {
			down = false
			return billing.ErrUnavailable
		}
		return settle(ctx, rec)
	}
	l.run(t)
	if len(l.settled) != 1 || l.settled[0] != 90 || len(l.asked) != 2 {
		t.Fatalf("settled at %v after %d lookups, want the decided 90 after 2", l.settled, len(l.asked))
	}
}

func TestNothingIsSettledThatWasNotSaved(t *testing.T) {
	l := newLab(t, 90)
	l.clock = l.store.due
	l.Step(context.Background())
	l.clock = l.store.due
	l.store.fail = func(op string) error {
		if op == "update" {
			return billing.ErrUnavailable
		}
		return nil
	}
	l.Step(context.Background())
	if len(l.asked) != 2 || len(l.settled) != 0 {
		t.Fatalf("settled at %v after %d lookups, before the decision was saved", l.settled, len(l.asked))
	}
	l.store.fail = nil
	l.run(t)
	if len(l.settled) != 1 || l.settled[0] != 90 {
		t.Fatalf("settled at %v, want once at 90", l.settled)
	}
}

// A worker whose lease ended while it asked does not settle.
func TestLostClaimSettlesNothing(t *testing.T) {
	l := newLab(t, 90)
	l.store.rec.LastMicros = 90
	l.clock = l.store.due
	cost := l.Cost
	l.Cost = func(ctx context.Context, rec Record) (int64, error) {
		l.store.token = "another worker"
		return cost(ctx, rec)
	}
	l.Step(context.Background())
	if len(l.settled) != 0 || l.store.rec == nil || l.store.rec.Decided != nil {
		t.Fatalf("a worker without a claim settled %v", l.settled)
	}
}

func TestStoppingGatewayGivesTheCallBack(t *testing.T) {
	l := newLab(t, 90)
	l.clock = ended.Add(time.Hour) // after the longest wait, where no answer means the fallback
	ctx, stop := context.WithCancel(context.Background())
	l.Cost = func(ctx context.Context, _ Record) (int64, error) {
		stop()
		return 0, ctx.Err()
	}
	l.Step(ctx)
	if len(l.settled) != 0 || l.store.rec == nil || l.store.rec.Decided != nil || l.store.due.After(l.clock) {
		t.Fatalf("the call must be due again at once: settled %v, due %s", l.settled, l.store.due)
	}
}

// A gateway that stops while it learns the final cost still settles the call.
func TestStoppingGatewayEndsASettlement(t *testing.T) {
	l := newLab(t, 90, 90)
	ctx, stop := context.WithCancel(context.Background())
	defer stop()
	ask, settle := l.Cost, l.Settle
	l.Cost = func(c context.Context, rec Record) (int64, error) {
		if len(l.asked) == 1 {
			stop()
		}
		return ask(c, rec)
	}
	l.Settle = func(c context.Context, rec Record) error {
		if c.Err() != nil {
			return c.Err()
		}
		return settle(c, rec)
	}
	for range 2 {
		l.clock = l.store.due
		l.Step(ctx)
	}
	if ctx.Err() == nil || !slices.Equal(l.settled, []int64{90}) || l.store.rec != nil {
		t.Errorf("settled %v, and it still waits: %v", l.settled, l.store.rec != nil)
	}
}

func TestTooOldCallIsNotSettled(t *testing.T) {
	var log bytes.Buffer
	before := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&log, nil)))
	t.Cleanup(func() { slog.SetDefault(before) })
	l := newLab(t, 90)
	l.clock = ended.Add(MaxAge + time.Second)
	l.run(t)
	if len(l.settled) != 0 || len(l.asked) != 0 {
		t.Fatalf("settled %v after the ledger may have forgotten the hold", l.settled)
	}
	for _, want := range []string{"level=ERROR", "request_id=req", "org_id=org", "not_charged_micros=47000"} {
		if !strings.Contains(log.String(), want) {
			t.Errorf("the log does not name %s: %s", want, log.String())
		}
	}
}

// The provider refuses every lookup. A call does not wait for ever, and the time in
// which nobody could ask does not count.
func TestEveryLookupRefused(t *testing.T) {
	for name, tc := range map[string]struct {
		start time.Duration // of the first worker, after the end
		until time.Duration // the call is settled
	}{"from the start": {2 * time.Second, 20 * time.Minute}, "after an hour without a worker": {time.Hour, 70 * time.Minute}} {
		t.Run(name, func(t *testing.T) {
			l := newLab(t, inclusive.TooManyLookupsError{RetryAfter: 40 * time.Second})
			l.store.due = ended.Add(tc.start)
			l.run(t)
			at := l.clock.Sub(ended)
			if len(l.settled) != 1 || l.settled[0] != fallbackMicros || at < tc.until || at > tc.until+2*time.Minute {
				t.Fatalf("settled at %v after %s, want the fallback at about %s", l.settled, at, tc.until)
			}
		})
	}
}

// A provider that asks for a very long pause is asked again before the call must end.
func TestVeryLongRetryAfter(t *testing.T) {
	l := newLab(t, inclusive.TooManyLookupsError{RetryAfter: 18 * time.Hour}, 90)
	l.run(t)
	if at := l.clock.Sub(ended); len(l.settled) != 1 || l.settled[0] == fallbackMicros || at > 10*time.Minute {
		t.Fatalf("settled %v after %s, want the final cost within 10 minutes", l.settled, at)
	}
}
