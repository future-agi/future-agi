package alerting

import (
	"context"
	"fmt"
	"strconv"
	"sync"
	"testing"
	"time"
)

// heldChannel takes an alert and does not answer until release is closed.
type heldChannel struct {
	captureChannel
	release chan struct{}
}

func newHeldChannel(t *testing.T) (ch *heldChannel, release func()) {
	ch = &heldChannel{release: make(chan struct{})}
	release = sync.OnceFunc(func() { close(ch.release) })
	t.Cleanup(release)
	return ch, release
}

func (c *heldChannel) Send(a Alert) error {
	<-c.release
	return c.captureChannel.Send(a)
}

type panicChannel struct{}

func (panicChannel) Send(Alert) error { panic("boom") }

// firing is a manager with one rule for each channels list, all past their
// threshold.
func firing(cooldown time.Duration, all map[string]Channel, channels ...[]string) *Manager {
	rules := make([]*Rule, len(channels))
	for i, names := range channels {
		rules[i] = NewRule("r"+strconv.Itoa(i), "m", ">=", 1, time.Minute, cooldown, names)
	}
	m := NewManagerWithChannels(rules, all)
	m.Record("m", 1)
	return m
}

func finish(t *testing.T, s *Sender, limit time.Duration) (unsent int) {
	t.Helper()
	ctx, cancel := context.WithTimeout(context.Background(), limit)
	defer cancel()
	return s.Close(ctx)
}

func eventually(t *testing.T, what string, ok func() bool) {
	t.Helper()
	for deadline := time.Now().Add(5 * time.Second); !ok(); time.Sleep(time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal(what)
		}
	}
}

func (s *Sender) running() int {
	s.mu.Lock()
	defer s.mu.Unlock()
	return s.pending
}

// An owner whose channel hangs fills its own share only: another owner's
// alerts still go out.
func TestSenderDropsOnlyTheOwnerPastItsShare(t *testing.T) {
	slow, release := newHeldChannel(t)
	healthy := &captureChannel{}
	s := NewSender()
	m := firing(0, map[string]Channel{"slow": slow}, []string{"slow"}, []string{"slow"})
	for range maxPendingPerOwner / 2 {
		s.Evaluate("slow-org", m)
	}
	extra := firing(0, map[string]Channel{"slow": slow}, []string{"slow"})
	for range 5 {
		s.Evaluate("slow-org", extra)
	}
	if got := s.Dropped(); got != 5 {
		t.Fatalf("dropped = %d, want 5", got)
	}
	s.Evaluate("other-org", firing(0, map[string]Channel{"ok": healthy}, []string{"ok"}))
	eventually(t, "the other org's alert waits for the slow channel", func() bool { return len(healthy.Alerts()) == 1 })
	release()
	if n := finish(t, s, 10*time.Second); n != 0 || len(slow.Alerts()) != maxPendingPerOwner {
		t.Fatalf("unsent = %d, sent = %d; want 0 and %d", n, len(slow.Alerts()), maxPendingPerOwner)
	}
}

// A dropped alert does not start its cooldown: once the hung webhook of
// another rule gives its places back, the next evaluation sends it, once on
// each channel.
func TestSenderSendsADroppedAlertOnceAPlaceIsFree(t *testing.T) {
	hung, release := newHeldChannel(t)
	slack, hook := &captureChannel{}, &captureChannel{}
	s := NewSender()
	noisy := firing(0, map[string]Channel{"hung": hung}, []string{"hung"}, []string{"hung"})
	for range maxPendingPerOwner / 2 {
		s.Evaluate("org", noisy)
	}
	hourly := firing(time.Hour, map[string]Channel{"slack": slack, "hook": hook}, []string{"slack", "hook"})
	s.Evaluate("org", hourly)
	if s.Dropped() != 1 || s.running() != maxPendingPerOwner {
		t.Fatalf("dropped = %d with %d sends running, want 1 with %d", s.Dropped(), s.running(), maxPendingPerOwner)
	}
	release()
	eventually(t, "the places are not given back", func() bool { return s.running() == 0 })

	var wg sync.WaitGroup
	for range 20 { // requests that fire the rule at the same time
		wg.Add(1)
		go func() { defer wg.Done(); s.Evaluate("org", hourly) }()
	}
	wg.Wait()
	finish(t, s, 10*time.Second)
	if len(slack.Alerts()) != 1 || len(hook.Alerts()) != 1 || s.Dropped() != 1 {
		t.Fatalf("slack got %d, hook got %d, dropped = %d; want 1 each", len(slack.Alerts()), len(hook.Alerts()), s.Dropped())
	}
}

// An alert goes to all of its rule's channels or to none.
func TestSenderAdmitsWholeAlerts(t *testing.T) {
	channels := map[string]Channel{}
	add := func(rules, each int) (names [][]string, sent []*heldChannel, release func()) {
		var releases []func()
		for r := range rules {
			names = append(names, nil)
			for c := range each {
				name := fmt.Sprintf("%d-%d-%d", rules, r, c)
				ch, free := newHeldChannel(t)
				channels[name], sent, releases = ch, append(sent, ch), append(releases, free)
				names[r] = append(names[r], name)
			}
		}
		return names, sent, func() {
			for _, free := range releases {
				free()
			}
		}
	}

	t.Run("nine rules with two channels fire at once", func(t *testing.T) {
		names, sent, release := add(9, 2)
		s := NewSender()
		m := firing(time.Hour, channels, names...)
		s.Evaluate("org", m)
		if s.Dropped() != 1 || s.running() != 16 {
			t.Fatalf("dropped = %d with %d sends running, want 1 with 16", s.Dropped(), s.running())
		}
		release()
		eventually(t, "the sends do not end", func() bool { return s.running() == 0 })
		s.Evaluate("org", m)
		finish(t, s, 10*time.Second)
		for i, ch := range sent {
			if got := len(ch.Alerts()); got != 1 {
				t.Errorf("channel %d of rule %d got %d alerts, want 1", i%2, i/2, got)
			}
		}
	})
	t.Run("a rule with more channels than the share", func(t *testing.T) {
		names, _, release := add(1, maxPendingPerOwner+4)
		s := NewSender()
		m := firing(0, channels, names...)
		s.Evaluate("org", m)
		s.Evaluate("org", m)
		if s.Dropped() != 1 || s.running() != maxPendingPerOwner+4 {
			t.Fatalf("dropped = %d with %d sends running, want the second alert dropped", s.Dropped(), s.running())
		}
		release()
		finish(t, s, 10*time.Second)
	})
}

// The gateway has at most maxPending sends running, however many orgs have one.
func TestSenderBoundsAllOwnersTogether(t *testing.T) {
	slow, _ := newHeldChannel(t)
	s := NewSender()
	m := firing(0, map[string]Channel{"slow": slow}, []string{"slow"})
	for i := range maxPending + 3 {
		s.Evaluate("org-"+strconv.Itoa(i), m)
	}
	if s.Dropped() != 3 || s.running() != maxPending {
		t.Fatalf("dropped = %d with %d sends running, want 3 with %d", s.Dropped(), s.running(), maxPending)
	}
}

// Close waits for the sends that are running, but not past its deadline, and
// takes no more.
func TestSenderCloseWaitsUntilItsDeadline(t *testing.T) {
	slow, _ := newHeldChannel(t)
	s := NewSender()
	m := firing(0, map[string]Channel{"slow": slow}, []string{"slow"})
	s.Evaluate("org", m)
	if n := finish(t, s, 20*time.Millisecond); n != 1 {
		t.Fatalf("unsent = %d, want 1", n)
	}
	s.Evaluate("org", m)
	if s.Dropped() != 1 {
		t.Fatalf("dropped after Close = %d, want 1", s.Dropped())
	}
}

// A channel that panics must not end the process, or keep its place.
func TestSenderSurvivesAChannelThatPanics(t *testing.T) {
	s := NewSender()
	s.Evaluate("org", firing(0, map[string]Channel{"bad": panicChannel{}}, []string{"bad"}))
	if n := finish(t, s, 10*time.Second); n != 0 {
		t.Fatalf("unsent = %d, want 0", n)
	}
}

// A rule whose webhook hangs fills only its own share of the owner's places,
// so another rule of the same organization still sends its alert.
func TestSenderIsolatesSlowRuleFromOtherRulesOfSameOwner(t *testing.T) {
	hung, release := newHeldChannel(t)
	healthy := &captureChannel{}
	s := NewSender()

	slowRule := NewRule("hung-rule", "m", ">=", 1, time.Minute, 0, []string{"hung"})
	healthyRule := NewRule("healthy-rule", "m", ">=", 1, time.Minute, time.Hour, []string{"ok"})
	m := NewManagerWithChannels(
		[]*Rule{slowRule, healthyRule},
		map[string]Channel{"hung": hung, "ok": healthy},
	)
	m.Record("m", 1)

	// First saturate the hung rule alone on a manager containing only it,
	// then evaluate both rules together (hung rule first in config order).
	hungOnly := NewManagerWithChannels([]*Rule{slowRule}, map[string]Channel{"hung": hung})
	for range maxPendingPerOwner + 5 {
		s.Evaluate("org", hungOnly)
	}
	wantDropped := int64(maxPendingPerOwner + 5 - maxPendingPerRule)
	if got := s.Dropped(); got != wantDropped || s.running() != maxPendingPerRule {
		t.Fatalf("dropped = %d with %d running, want %d with %d", got, s.running(), wantDropped, maxPendingPerRule)
	}

	s.Evaluate("org", m)
	eventually(t, "the healthy rule of the same org waits for the hung rule", func() bool {
		return len(healthy.Alerts()) == 1
	})

	release()
	if n := finish(t, s, 10*time.Second); n != 0 || len(hung.Alerts()) != maxPendingPerRule {
		t.Fatalf("unsent = %d, hung sent = %d; want 0 and %d", n, len(hung.Alerts()), maxPendingPerRule)
	}
}
