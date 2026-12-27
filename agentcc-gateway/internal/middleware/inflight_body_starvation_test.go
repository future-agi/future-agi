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

	// 100 MiB total limit (places = 100), no per-org reserve burst, 80 MiB org max.
	const unit = 1 << 20
	b := NewBodyBudget(100*unit, 0, 80*unit, 0).tracker
	orgA := bodyTenant{key: "org-a", hasKey: true}
	orgB := bodyTenant{key: "org-b", hasKey: true}
	orgC := bodyTenant{key: "org-c", hasKey: true}

	// Fill 80 MiB with four 20 MiB bodies across orgs.
	for i := 0; i < 4; i++ {
		if _, ok := b.add(context.Background(), orgA, 20*unit, 0); !ok {
			t.Fatalf("seed body %d failed", i)
		}
	}

	// Queue a 60 MiB body from orgB; only 20 MiB are free so it waits.
	largeDone := make(chan bool, 1)
	go func() {
		_, ok := b.add(context.Background(), orgB, 60*unit, 0)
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

	// A new 20 MiB body from orgC must wait behind the aging large body even
	// though 20 MiB are currently free.
	smallCtx, cancelSmall := context.WithTimeout(context.Background(), 500*time.Millisecond)
	defer cancelSmall()
	smallDone := make(chan bool, 1)
	go func() {
		_, ok := b.add(smallCtx, orgC, 20*unit, 0)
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

	// Free two 20 MiB bodies (bringing free room to 60 MiB): the large body
	// should now be admitted instead of being starved by orgC's small body.
	b.release(orgA, 20*unit)
	b.release(orgA, 20*unit)

	select {
	case ok := <-largeDone:
		if !ok {
			t.Fatal("expected aging large body to be admitted once 60 MiB freed")
		}
	case <-time.After(200 * time.Millisecond):
		t.Fatal("timed out waiting for aging large body to be admitted")
	}

	// Free remaining room so orgC's small body also completes cleanly.
	b.release(orgB, 60*unit)
	b.release(orgA, 40*unit)
	if ok := <-smallDone; !ok {
		t.Fatal("expected queued small body to be admitted after large body released")
	}
	b.release(orgC, 20*unit)
}

func TestBodyBudgetAgingHeadDoesNotDeadlockPartiallyReadChunkedWaiter(t *testing.T) {
	origWait, origPriority := bodyBudgetWait, bodyBudgetPriorityAfter
	bodyBudgetWait = 500 * time.Millisecond
	bodyBudgetPriorityAfter = 25 * time.Millisecond
	t.Cleanup(func() {
		bodyBudgetWait = origWait
		bodyBudgetPriorityAfter = origPriority
	})

	// 100 MiB total limit (mostOfOneRequest = 125 MiB, places = 100).
	const unit = 1 << 20
	b := NewBodyBudget(100*unit, 0, 0, 0).tracker
	orgA := bodyTenant{key: "org-a", hasKey: true}
	orgB := bodyTenant{key: "org-b", hasKey: true}
	orgC := bodyTenant{key: "org-c", hasKey: true}

	// orgA holds 20 MiB (running request) and orgC holds 80 MiB (first chunk
	// of a chunked request). Total held = 100 MiB.
	if _, ok := b.add(context.Background(), orgA, 20*unit, 0); !ok {
		t.Fatal("orgA seed failed")
	}
	if _, ok := b.add(context.Background(), orgC, 80*unit, 0); !ok {
		t.Fatal("orgC first chunk failed")
	}

	// Queue orgB (60 MiB, own=0) at waiting[0] and age it past priority threshold.
	largeDone := make(chan bool, 1)
	go func() {
		_, ok := b.add(context.Background(), orgB, 60*unit, 0)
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

	// Queue orgC's second chunk (n=40 MiB, own=80 MiB -> own+n=120 MiB <= 125 MiB)
	// at waiting[1]. While orgA still holds 20 MiB, running=20 MiB > 0 so orgC
	// waits behind orgB.
	chunkDone := make(chan bool, 1)
	go func() {
		_, ok := b.add(context.Background(), orgC, 40*unit, 80*unit)
		chunkDone <- ok
	}()
	waitForQueueLen(2)

	// Releasing orgA leaves only orgC's own=80 MiB in memory (running == 0).
	// wakeWaiters must still admit orgC via onlyWaitingBodies so orgC can finish
	// and free room for aging head orgB instead of deadlocking both.
	b.release(orgA, 20*unit)

	select {
	case ok := <-chunkDone:
		if !ok {
			t.Fatal("expected partially-read chunked waiter to be admitted via onlyWaitingBodies")
		}
	case <-time.After(200 * time.Millisecond):
		t.Fatal("deadlock: partially-read chunked waiter was blocked behind aging head")
	}

	// Once orgC finishes and releases all 120 MiB, aging head orgB is admitted.
	b.release(orgC, 120*unit)
	select {
	case ok := <-largeDone:
		if !ok {
			t.Fatal("expected aging head orgB to be admitted after chunked waiter released")
		}
	case <-time.After(200 * time.Millisecond):
		t.Fatal("timed out waiting for aging head orgB after chunked waiter released")
	}
	b.release(orgB, 60*unit)
}

func TestBodyBudgetSmallBodyCanPassFreshLargeBodyBeforePriorityThreshold(t *testing.T) {
	origWait, origPriority := bodyBudgetWait, bodyBudgetPriorityAfter
	bodyBudgetWait = 200 * time.Millisecond
	bodyBudgetPriorityAfter = 10 * time.Second
	t.Cleanup(func() {
		bodyBudgetWait = origWait
		bodyBudgetPriorityAfter = origPriority
	})

	const unit = 1 << 20
	b := NewBodyBudget(100*unit, 0, 80*unit, 0).tracker
	orgA := bodyTenant{key: "org-a", hasKey: true}
	orgB := bodyTenant{key: "org-b", hasKey: true}
	orgC := bodyTenant{key: "org-c", hasKey: true}

	if _, ok := b.add(context.Background(), orgA, 80*unit, 0); !ok {
		t.Fatal("seed body failed")
	}

	largeCtx, cancelLarge := context.WithCancel(context.Background())
	defer cancelLarge()
	largeDone := make(chan bool, 1)
	go func() {
		_, ok := b.add(largeCtx, orgB, 60*unit, 0)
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

	// Before bodyBudgetPriorityAfter elapses, a 20 MiB body still fits immediately.
	if waited, ok := b.add(context.Background(), orgC, 20*unit, 0); waited || !ok {
		t.Fatalf("small body before threshold: waited=%v ok=%v, want false true", waited, ok)
	}
	b.release(orgC, 20*unit)
	cancelLarge()
	<-largeDone
	b.release(orgA, 80*unit)
}
