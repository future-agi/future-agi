package main

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"testing"
	"testing/synctest"
	"time"

	quotaplugin "github.com/futureagi/agentcc-gateway/internal/plugins/quota"
)

// pauseRedis answers each question after a while, with an error while it is away.
type pauseRedis struct {
	mu        sync.Mutex
	pauses    map[string]string
	broken    string // the organization whose pause alone cannot be read
	takes     time.Duration
	away      bool
	asked     int
	most      int // organizations in one question
	open, top int
}

func (r *pauseRedis) read(ctx context.Context, orgIDs []string) []quotaplugin.TotalSpendPause {
	r.mu.Lock()
	r.asked++
	r.most = max(r.most, len(orgIDs))
	r.open++
	r.top = max(r.top, r.open)
	takes := r.takes
	r.mu.Unlock()
	select {
	case <-time.After(takes):
	case <-ctx.Done():
	}
	r.mu.Lock()
	defer r.mu.Unlock()
	r.open--
	answers := make([]quotaplugin.TotalSpendPause, len(orgIDs))
	for i, orgID := range orgIDs {
		if answers[i].Month = r.pauses[orgID]; r.away || orgID == r.broken || ctx.Err() != nil {
			answers[i] = quotaplugin.TotalSpendPause{Err: errors.New("no answer")}
		}
	}
	return answers
}

func (r *pauseRedis) set(change func()) {
	r.mu.Lock()
	defer r.mu.Unlock()
	change()
}

// ofIn is of, and how long the call waited for it.
func ofIn(s *spendPauses, orgID string) (paused bool, err error, waited time.Duration) {
	began := time.Now()
	paused, err = s.of(context.Background(), orgID)
	return paused, err, time.Since(began)
}

// A slow or hanging Redis holds up one call by a tenth of a second, and then none for a
// minute. What it says is heard all the same.
func TestToolCallsDoNotWaitForASlowPause(t *testing.T) {
	for name, tc := range map[string]struct {
		takes time.Duration
		away  bool
	}{
		"slow":  {300 * time.Millisecond, false},
		"hangs": {time.Hour, true},
		"away":  {time.Millisecond, true},
	} {
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				redis := &pauseRedis{pauses: map[string]string{"org-limit": "2000-01"}}
				s := newSpendPauses(redis.read, time.Now) // synctest begins in January 2000
				if paused, err, _ := ofIn(s, "org-limit"); !paused || err != nil {
					t.Fatalf("while Redis is quick: paused %t, %v", paused, err)
				}
				redis.set(func() { redis.takes, redis.away = tc.takes, tc.away })
				var together time.Duration
				for i := range 59 {
					for _, orgID := range []string{"org-limit", "org-free"} {
						paused, err, waited := ofIn(s, orgID)
						if waited > spendPauseWait || paused != (orgID == "org-limit") || err != nil && !tc.away {
							t.Errorf("call %d of %s: paused %t, %v after %v", i, orgID, paused, err, waited)
						}
						together += waited
					}
					time.Sleep(time.Second)
				}
				if together > spendPauseWait {
					t.Errorf("the calls of a minute waited %v together", together)
				}
				if paused, err, _ := ofIn(s, "org-limit"); !paused || (err != nil) != tc.away {
					t.Errorf("at the end: paused %t, %v", paused, err)
				}

				time.Sleep(2 * spendPauseLimit) // the open questions end
				_, _, _ = ofIn(s, "org-free")   // the next minute begins
				time.Sleep(2 * spendPauseLimit)
				redis.set(func() { redis.takes, redis.away = 0, false; redis.pauses["org-new"] = "2000-01" })
				_, _, _ = ofIn(s, "org-free") // brings the quick answer that ends the rest
				synctest.Wait()
				if paused, err, _ := ofIn(s, "org-new"); !paused || err != nil {
					t.Errorf("the first call of another organization afterwards: paused %t, %v", paused, err)
				}
			})
		})
	}
}

// An organization whose limit was reached while Redis is slow is refused as soon as Redis
// has said so, and served again once the limit is raised, however many organizations call:
// one question is for many of them.
func TestASlowPauseIsHeardForEveryOrganization(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		redis := &pauseRedis{pauses: map[string]string{}, takes: 300 * time.Millisecond}
		const orgs = 2 * spendPauseOrgs
		for i := range orgs {
			redis.pauses[fmt.Sprint("org-", i)] = "2000-01"
		}
		s := newSpendPauses(redis.read, time.Now)
		_, _, _ = ofIn(s, "org-free") // the rest begins
		all := func() (paused int) {
			for i := range orgs {
				if is, _, waited := ofIn(s, fmt.Sprint("org-", i)); waited > 0 {
					t.Errorf("a call waited %v", waited)
				} else if is {
					paused++
				}
			}
			return paused
		}
		if n := all(); n != 0 {
			t.Errorf("%d organizations are paused before Redis has said so", n)
		}
		time.Sleep(3 * redis.takes)
		if n := all(); n != orgs {
			t.Errorf("%d of %d organizations are paused", n, orgs)
		}
		time.Sleep(time.Minute / 2)
		redis.set(func() {
			if redis.top > spendPauseAsks || redis.most > spendPauseOrgs {
				t.Errorf("%d questions at once and %d organizations in one, want %d and %d at most",
					redis.top, redis.most, spendPauseAsks, spendPauseOrgs)
			}
			clear(redis.pauses)
		})
		_ = all() // these calls still go by what was heard before, and ask
		time.Sleep(3 * redis.takes)
		if n := all(); n != 0 {
			t.Errorf("%d organizations are paused after their limits were raised", n)
		}
		time.Sleep(time.Minute) // the questions of the last calls end
	})
}

// While one question waits for a lost connection, the other one hears what Redis says.
func TestALostQuestionDoesNotHoldUpTheOthers(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		redis := &pauseRedis{pauses: map[string]string{"org-limit": "2000-01"}, takes: time.Hour}
		s := newSpendPauses(redis.read, time.Now)
		_, _, _ = ofIn(s, "org-lost")
		redis.set(func() { redis.takes = time.Millisecond })
		_, _, _ = ofIn(s, "org-limit") // does not wait, and asks
		time.Sleep(10 * time.Millisecond)
		if paused, err, _ := ofIn(s, "org-limit"); !paused || err != nil {
			t.Errorf("paused %t, %v", paused, err)
		}
		time.Sleep(time.Minute)
	})
}

// A call can come while a question is under way, and then waits for that and for its own.
// Redis is quick when both fit into the wait: else such calls would wait again and again.
func TestCallsDoNotWaitAgainAndAgain(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		redis := &pauseRedis{takes: 80 * time.Millisecond}
		s := newSpendPauses(redis.read, time.Now)
		var mu sync.Mutex
		full := 0
		var calls sync.WaitGroup
		for i := range 600 {
			calls.Go(func() {
				time.Sleep(time.Duration(i) * 7 * time.Millisecond)
				if _, _, waited := ofIn(s, fmt.Sprint("org-", i)); waited >= spendPauseWait {
					mu.Lock()
					defer mu.Unlock()
					full++
				}
			})
		}
		calls.Wait()
		if most := int(spendPauseWait/(7*time.Millisecond)) + 1; full > most {
			t.Errorf("%d calls waited the full %v, want those of one wait, %d at most", full, spendPauseWait, most)
		}
		time.Sleep(time.Minute)
	})
}

// A pause that alone cannot be read is one organization's: the others go on being heard.
func TestAPauseThatCannotBeReadIsOneOrganizations(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		redis := &pauseRedis{pauses: map[string]string{"org-limit": "2000-01", "org-broken": "2000-01"}, takes: time.Millisecond}
		s := newSpendPauses(redis.read, time.Now)
		_, _, _ = ofIn(s, "org-broken")
		redis.set(func() { redis.broken = "org-broken" })
		var calls sync.WaitGroup
		for _, orgID := range []string{"org-first", "org-second", "org-broken", "org-limit"} { // the last two in one question
			calls.Go(func() { _, _, _ = ofIn(s, orgID) })
			synctest.Wait()
		}
		calls.Wait()
		if paused, err, _ := ofIn(s, "org-limit"); !paused || err != nil {
			t.Errorf("the other organization: paused %t, %v", paused, err)
		}
		if paused, err, _ := ofIn(s, "org-broken"); !paused || err == nil {
			t.Errorf("its own: paused %t, %v", paused, err)
		}
		synctest.Wait()
	})
}

// Many calls at once ask once for each organization.
func TestCallsAtOnceShareOneQuestion(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		redis := &pauseRedis{pauses: map[string]string{"org-limit": "2000-01"}, takes: 20 * time.Millisecond}
		s := newSpendPauses(redis.read, time.Now)
		var calls sync.WaitGroup
		for range 200 {
			calls.Go(func() {
				if paused, err, _ := ofIn(s, "org-limit"); !paused || err != nil {
					t.Errorf("paused %t, %v", paused, err)
				}
			})
		}
		calls.Wait()
		if redis.asked != 1 {
			t.Errorf("Redis was asked %d times", redis.asked)
		}
	})
}

// The month is that of the pause, not that in which it was read: December's pause can
// still be there in January, until the platform has closed the month, and pauses nothing
// then.
func TestAPauseEndsWithItsOwnMonth(t *testing.T) {
	december := time.Date(2026, 12, 31, 23, 0, 0, 0, time.UTC)
	january := december.Add(2 * time.Hour)
	for name, tc := range map[string]struct {
		value        string
		read, asked  time.Time
		there, later bool // paused while Redis answers, and while it is away
	}{
		"December's, in December":        {"2026-12", december, december, true, true},
		"December's, over the turn":      {"2026-12", december, january, true, false},
		"December's, read in January":    {"2026-12", january, january, false, false},
		"December's, with a line break":  {"2026-12\n", january, january, false, false},
		"January's":                      {"2027-01", january, january, true, true},
		"without a month, in December":   {"1", december, december, true, true},
		"without a month, over the turn": {"1", december, january, true, false},
		"none":                           {"", december, december, false, false},
	} {
		t.Run(name, func(t *testing.T) {
			now := tc.read
			redis := &pauseRedis{pauses: map[string]string{"org": tc.value}}
			s := newSpendPauses(redis.read, func() time.Time { return now })
			if paused, err, _ := ofIn(s, "org"); paused != tc.there || err != nil {
				t.Errorf("while Redis answers: paused %t, %v, want %t", paused, err, tc.there)
			}
			now = tc.asked
			redis.set(func() { redis.away = true })
			if paused, _, _ := ofIn(s, "org"); paused != tc.later {
				t.Errorf("while Redis is away: paused %t, want %t", paused, tc.later)
			}
		})
	}
}

// The first call of January goes through while Redis still answers with December's pause.
func TestAStalePauseEndsWhileRedisStillHasIt(t *testing.T) {
	now := time.Date(2026, 12, 31, 23, 59, 59, 0, time.UTC)
	redis := &pauseRedis{pauses: map[string]string{"org": "2026-12"}}
	s := newSpendPauses(redis.read, func() time.Time { return now })
	if paused, err, _ := ofIn(s, "org"); !paused || err != nil {
		t.Fatalf("in December: paused %t, %v", paused, err)
	}
	now = now.Add(time.Second)
	if paused, err, _ := ofIn(s, "org"); paused || err != nil {
		t.Errorf("in January: paused %t, %v", paused, err)
	}
	redis.set(func() { redis.pauses["org"] = "2027-01" })
	if paused, err, _ := ofIn(s, "org"); !paused || err != nil {
		t.Errorf("after January's own limit is reached: paused %t, %v", paused, err)
	}
}

// A caller that leaves does not wait.
func TestACallerThatLeavesDoesNotWaitForThePause(t *testing.T) {
	synctest.Test(t, func(t *testing.T) {
		redis := &pauseRedis{takes: 50 * time.Millisecond}
		s := newSpendPauses(redis.read, time.Now)
		ctx, leave := context.WithCancel(context.Background())
		leave()
		began := time.Now()
		if paused, err := s.of(ctx, "org"); paused || err != nil || time.Since(began) > 0 {
			t.Errorf("paused %t, %v after %v", paused, err, time.Since(began))
		}
		synctest.Wait()
		time.Sleep(time.Second)
	})
}

func TestPaymentPauseDoesNotClearOnMonthRoll(t *testing.T) {
	december := time.Date(2026, 12, 31, 23, 0, 0, 0, time.UTC)
	january := december.Add(2 * time.Hour)
	now := december
	var mu sync.Mutex
	paymentPaused := true
	away := false

	read := func(ctx context.Context, orgIDs []string) []quotaplugin.TotalSpendPause {
		mu.Lock()
		defer mu.Unlock()
		answers := make([]quotaplugin.TotalSpendPause, len(orgIDs))
		for i := range orgIDs {
			if away {
				answers[i] = quotaplugin.TotalSpendPause{Err: errors.New("no answer")}
				continue
			}
			answers[i] = quotaplugin.TotalSpendPause{Payment: paymentPaused}
		}
		return answers
	}

	s := newSpendPauses(read, func() time.Time { return now })
	paused, payment, err := s.ofWithReason(context.Background(), "org-unpaid")
	if !paused || !payment || err != nil {
		t.Fatalf("in December: paused=%t payment=%t err=%v, want true true nil", paused, payment, err)
	}

	// Advance to January while Redis is away: payment pause must NOT auto-clear.
	now = january
	mu.Lock()
	away = true
	mu.Unlock()
	paused, payment, err = s.ofWithReason(context.Background(), "org-unpaid")
	if !paused || !payment || err == nil {
		t.Fatalf("in January while away: paused=%t payment=%t err=%v, want true true err", paused, payment, err)
	}

	// Payment cleared in Redis -> unpaused.
	mu.Lock()
	away = false
	paymentPaused = false
	mu.Unlock()
	now = january.Add(2 * spendPauseRest)
	paused, payment, err = s.ofWithReason(context.Background(), "org-unpaid")
	if paused || payment || err != nil {
		t.Fatalf("after payment cleared: paused=%t payment=%t err=%v, want false false nil", paused, payment, err)
	}
}
