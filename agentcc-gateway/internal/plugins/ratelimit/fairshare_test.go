package ratelimit

import (
	"testing"
	"time"
)

// The fair share counts in the limiter's fixed window: when it rolls, every
// org's count and the total start again, and a release for the rolled window
// takes nothing back from the new one.
func TestFairShareWindowRolls(t *testing.T) {
	f := newFairShare(2)
	t0 := time.Unix(1_700_000_000, 0)
	for i := 0; i < 2; i++ {
		if ok, _, _ := f.admit("org-a", t0); !ok {
			t.Fatalf("org-a request %d refused under the capacity of 2", i+1)
		}
	}
	if ok, _, reset := f.admit("org-a", t0.Add(10*time.Second)); ok || reset != 50 {
		t.Fatalf("org-a past the capacity alone: ok=%v reset=%d, want refused with 50 s to the reset", ok, reset)
	}
	ok, old, _ := f.admit("org-b", t0.Add(20*time.Second))
	if !ok {
		t.Fatal("org-b refused under its share (1 of 2)")
	}
	if ok, _, _ := f.admit("org-b", t0.Add(20*time.Second)); ok {
		t.Fatal("org-b admitted at its share with the capacity used")
	}

	t1 := t0.Add(windowDuration)
	ok, _, reset := f.admit("org-a", t1)
	if !ok || reset != 60 {
		t.Fatalf("org-a in the next window: ok=%v reset=%d, want admitted with 60 s to the reset", ok, reset)
	}
	f.release("org-b", old)
	if f.total != 1 || f.orgs["org-a"] != 1 || len(f.orgs) != 1 {
		t.Fatalf("after the roll and a release for the old window: total=%d orgs=%v, want org-a's 1 only", f.total, f.orgs)
	}
}
