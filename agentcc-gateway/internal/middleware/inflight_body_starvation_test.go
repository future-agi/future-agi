package middleware

import (
	"context"
	"testing"
	"time"
)

func TestBodyBudgetPreventsLargeBodyStarvation(t *testing.T) {
	origWait, origPriority := bodyBudgetWait, bodyBudgetPriorityAfter
	bodyBudgetWait = 500 * time.Millisecond
	bodyBudgetPriorityAfter = 25 * time.Millisecond
	t.Cleanup(func() {
		bodyBudgetWait = origWait
		bodyBudgetPriorityAfter = origPriority
	})

	// 100-byte total limit, no per-org reserve burst, 80-byte org max.
	b := NewBodyBudget(100, 0, 80, 0).tracker
	orgA := bodyTenant{key: "org-a", hasKey: true}
	orgB := bodyTenant{key: "org-b", hasKey: true}
	orgC := bodyTenant{key: "org-c", hasKey: true}

	// Fill 80 bytes with four 20-byte bodies across orgs.
	for i := 0; i < 4; i++ {
		if _, ok := b.add(context.Background(), orgA, 20, 0); !ok {
			t.Fatalf("seed body %d failed", i)
		}
	}

	// Queue a 60-byte body from orgB; only 20 bytes are free so it waits.
	largeDone := make(chan bool, 1)
	go func() {
		_, ok := b.add(context.Background(), orgB, 60, 0)
		largeDone <- ok
	}()

	// Wait until the large body is queued and past the priority threshold.
	deadline := time.Now().Add(200 * time.Millisecond)
	for {
		b.mu.Lock()
		n := len(b.waiting)
		b.mu.Unlock()
		if n == 1 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("large body did not enter wait queue")
		}
		time.Sleep(time.Millisecond)
	}
	time.Sleep(bodyBudgetPriorityAfter + 5*time.Millisecond)

	// A new 20-byte body from orgC must NOT bypass the aging large body even
	// though 20 bytes are currently free.
	smallCtx, cancelSmall := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer cancelSmall()
	smallDone := make(chan bool, 1)
	go func() {
		_, ok := b.add(smallCtx, orgC, 20, 0)
		smallDone <- ok
	}()

	// Wait until orgC's small body is queued behind the aging large body.
	smallDeadline := time.Now().Add(200 * time.Millisecond)
	for {
		b.mu.Lock()
		n := len(b.waiting)
		b.mu.Unlock()
		if n == 2 {
			break
		}
		if time.Now().After(smallDeadline) {
			t.Fatal("small body did not queue behind aging large body")
		}
		time.Sleep(time.Millisecond)
	}

	// Free two 20-byte bodies (bringing free room to 60 bytes): the large body
	// should now be admitted instead of being starved by orgC's small body.
	b.release(orgA, 20)
	b.release(orgA, 20)

	select {
	case ok := <-largeDone:
		if !ok {
			t.Fatal("expected aging large body to be admitted once 60 bytes freed")
		}
	case <-time.After(200 * time.Millisecond):
		t.Fatal("timed out waiting for aging large body to be admitted")
	}

	// Free remaining room so orgC's small body also completes cleanly.
	b.release(orgB, 60)
	b.release(orgA, 40)
	if ok := <-smallDone; !ok {
		t.Fatal("expected queued small body to be admitted after large body released")
	}
	b.release(orgC, 20)
}

func TestBodyBudgetAgingHeadDoesNotDeadlockPartiallyReadChunkedWaiter(t *testing.T) {
	origWait, origPriority := bodyBudgetWait, bodyBudgetPriorityAfter
	bodyBudgetWait = 500 * time.Millisecond
	bodyBudgetPriorityAfter = 25 * time.Millisecond
	t.Cleanup(func() {
		bodyBudgetWait = origWait
		bodyBudgetPriorityAfter = origPriority
	})

	// 100-byte total limit (mostOfOneRequest = 125).
	b := NewBodyBudget(100, 0, 0, 0).tracker
	orgA := bodyTenant{key: "org-a", hasKey: true}
	orgB := bodyTenant{key: "org-b", hasKey: true}
	orgC := bodyTenant{key: "org-c", hasKey: true}

	// orgA holds 20 bytes (running request) and orgC holds 80 bytes (first chunk
	// of a chunked request). Total held = 100.
	if _, ok := b.add(context.Background(), orgA, 20, 0); !ok {
		t.Fatal("orgA seed failed")
	}
	if _, ok := b.add(context.Background(), orgC, 80, 0); !ok {
		t.Fatal("orgC first chunk failed")
	}

	// Queue orgB (60 bytes, own=0) at waiting[0] and age it past priority threshold.
	largeDone := make(chan bool, 1)
	go func() {
		_, ok := b.add(context.Background(), orgB, 60, 0)
		largeDone <- ok
	}()
	waitForQueueLen := func(want int) {
		t.Helper()
		deadline := time.Now().Add(200 * time.Millisecond)
		for {
			b.mu.Lock()
			n := len(b.waiting)
			b.mu.Unlock()
			if n == want {
				return
			}
			if time.Now().After(deadline) {
				t.Fatalf("timed out waiting for queue len %d (got %d)", want, n)
			}
			time.Sleep(time.Millisecond)
		}
	}
	waitForQueueLen(1)
	time.Sleep(bodyBudgetPriorityAfter + 5*time.Millisecond)

	// Queue orgC's second chunk (n=40, own=80 -> own+n=120 <= 125) at waiting[1].
	// While orgA still holds 20 bytes, running=20 > 0 so orgC waits behind orgB.
	chunkDone := make(chan bool, 1)
	go func() {
		_, ok := b.add(context.Background(), orgC, 40, 80)
		chunkDone <- ok
	}()
	waitForQueueLen(2)

	// Releasing orgA leaves only orgC's own=80 in memory (running == 0).
	// wakeWaiters must still admit orgC via onlyWaitingBodies so orgC can finish
	// and free room for aging head orgB instead of deadlocking both.
	b.release(orgA, 20)

	select {
	case ok := <-chunkDone:
		if !ok {
			t.Fatal("expected partially-read chunked waiter to be admitted via onlyWaitingBodies")
		}
	case <-time.After(200 * time.Millisecond):
		t.Fatal("deadlock: partially-read chunked waiter was blocked behind aging head")
	}

	// Once orgC finishes and releases all 120 bytes, aging head orgB is admitted.
	b.release(orgC, 120)
	select {
	case ok := <-largeDone:
		if !ok {
			t.Fatal("expected aging head orgB to be admitted after chunked waiter released")
		}
	case <-time.After(200 * time.Millisecond):
		t.Fatal("timed out waiting for aging head orgB after chunked waiter released")
	}
	b.release(orgB, 60)
}

func TestBodyBudgetSmallBodyCanPassFreshLargeBodyBeforePriorityThreshold(t *testing.T) {
	origWait, origPriority := bodyBudgetWait, bodyBudgetPriorityAfter
	bodyBudgetWait = 200 * time.Millisecond
	bodyBudgetPriorityAfter = 10 * time.Second
	t.Cleanup(func() {
		bodyBudgetWait = origWait
		bodyBudgetPriorityAfter = origPriority
	})

	b := NewBodyBudget(100, 0, 80, 0).tracker
	orgA := bodyTenant{key: "org-a", hasKey: true}
	orgB := bodyTenant{key: "org-b", hasKey: true}
	orgC := bodyTenant{key: "org-c", hasKey: true}

	if _, ok := b.add(context.Background(), orgA, 80, 0); !ok {
		t.Fatal("seed body failed")
	}

	largeCtx, cancelLarge := context.WithCancel(context.Background())
	defer cancelLarge()
	largeDone := make(chan bool, 1)
	go func() {
		_, ok := b.add(largeCtx, orgB, 60, 0)
		largeDone <- ok
	}()

	deadline := time.Now().Add(200 * time.Millisecond)
	for {
		b.mu.Lock()
		n := len(b.waiting)
		b.mu.Unlock()
		if n == 1 {
			break
		}
		if time.Now().After(deadline) {
			t.Fatal("large body did not enter wait queue")
		}
		time.Sleep(time.Millisecond)
	}

	// Before bodyBudgetPriorityAfter elapses, a 20-byte body still fits immediately.
	if waited, ok := b.add(context.Background(), orgC, 20, 0); waited || !ok {
		t.Fatalf("small body before threshold: waited=%v ok=%v, want false true", waited, ok)
	}
	b.release(orgC, 20)
	cancelLarge()
	<-largeDone
	b.release(orgA, 80)
}
