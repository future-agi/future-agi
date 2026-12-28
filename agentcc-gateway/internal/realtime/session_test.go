package realtime

import (
	"sync"
	"testing"
)

// The first reason stays, and whoever closes a session after that finds it: a relay ends
// while its time limit closes the session too, and then writes the reason to the log.
func TestTheReasonIsThereOnceASessionIsClosed(t *testing.T) {
	for range 2000 {
		s := NewSession("s", "r", "o", "m", "p", nil, nil)
		if s.Reason() != "" || s.IsClosed() {
			t.Fatalf("an open session is closed for %q", s.Reason())
		}
		var others sync.WaitGroup
		others.Go(func() { s.Close("session_expired") })
		s.Close("relay_done")
		reason := s.Reason()
		others.Wait()
		if !s.IsClosed() || reason != "session_expired" && reason != "relay_done" || s.Reason() != reason || s.Duration() < 0 {
			t.Fatalf("closed %t for %q, then for %q", s.IsClosed(), reason, s.Reason())
		}
	}
}
