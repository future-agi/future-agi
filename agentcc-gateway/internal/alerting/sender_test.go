package alerting

import (
	"context"
	"strconv"
	"sync/atomic"
	"testing"
	"time"
)

// heldChannel takes an alert and does not answer until release is closed.
type heldChannel struct {
	started atomic.Int32
	sent    atomic.Int32
	release chan struct{}
}

func (c *heldChannel) Send(Alert) error {
	c.started.Add(1)
	<-c.release
	c.sent.Add(1)
	return nil
}

type panicChannel struct{}

func (panicChannel) Send(Alert) error { panic("boom") }

func deliveries(ch Channel, n int) []Delivery {
	out := make([]Delivery, n)
	for i := range out {
		out[i] = Delivery{Channel: "c", Alert: Alert{Name: "r"}, channel: ch}
	}
	return out
}

func within(t *testing.T, d time.Duration) context.Context {
	ctx, cancel := context.WithTimeout(context.Background(), d)
	t.Cleanup(cancel)
	return ctx
}

// Alerts past an owner's share are dropped and counted. Another owner's
// alerts still go out while the first one's channel hangs.
func TestSenderDropsOnlyTheAlertsOfTheOwnerPastItsShare(t *testing.T) {
	slow, healthy := &heldChannel{release: make(chan struct{})}, &captureChannel{}
	s := NewSender()

	s.Send("slow-org", deliveries(slow, maxPendingPerOwner+5))
	s.Send("other-org", deliveries(healthy, 1))
	if got := s.Dropped(); got != 5 {
		t.Fatalf("dropped = %d, want 5", got)
	}
	for deadline := time.Now().Add(5 * time.Second); len(healthy.Alerts()) == 0; time.Sleep(time.Millisecond) {
		if time.Now().After(deadline) {
			t.Fatal("the other org's alert waits for the slow channel")
		}
	}

	close(slow.release)
	if n := s.Close(within(t, 10*time.Second)); n != 0 {
		t.Fatalf("unsent = %d, want 0", n)
	}
	if got := slow.sent.Load(); got != maxPendingPerOwner {
		t.Fatalf("the slow org got %d alerts, want %d", got, maxPendingPerOwner)
	}
}

// The gateway sends at most maxPending alerts at a time, however many orgs
// have one.
func TestSenderBoundsTheAlertsOfAllOwnersTogether(t *testing.T) {
	slow := &heldChannel{release: make(chan struct{})}
	s := NewSender()
	for i := range maxPending + 3 {
		s.Send(strconv.Itoa(i), deliveries(slow, 1))
	}
	if got := s.Dropped(); got != 3 {
		t.Fatalf("dropped = %d, want 3", got)
	}
	close(slow.release)
	s.Close(within(t, 10*time.Second))
	if got := slow.started.Load(); got != maxPending {
		t.Fatalf("%d alerts were sent, want %d", got, maxPending)
	}
}

// Close waits for the alerts being sent, but not past its deadline, and takes
// no more.
func TestSenderCloseWaitsUntilItsDeadline(t *testing.T) {
	slow := &heldChannel{release: make(chan struct{})}
	s := NewSender()
	s.Send("org", deliveries(slow, 2))
	if n := s.Close(within(t, 20*time.Millisecond)); n != 2 {
		t.Fatalf("unsent = %d, want 2", n)
	}
	s.Send("org", deliveries(slow, 1))
	if got := s.Dropped(); got != 1 {
		t.Fatalf("dropped after Close = %d, want 1", got)
	}
	close(slow.release)
}

// A channel that panics must not end the process, or keep its place.
func TestSenderSurvivesAChannelThatPanics(t *testing.T) {
	s := NewSender()
	s.Send("org", deliveries(panicChannel{}, 1))
	if n := s.Close(within(t, 10*time.Second)); n != 0 {
		t.Fatalf("unsent = %d, want 0", n)
	}
}
