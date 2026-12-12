package auth

import (
	"context"
	"errors"
	"sync/atomic"
	"testing"
	"time"
)

// Requests made before a walk begins collapse into it; requests made while a
// walk runs get exactly one more walk after it.
func TestKeyWalks_RequestsCollapseAndOneDuringAWalkRunsAnother(t *testing.T) {
	var walks atomic.Int32
	entered := make(chan struct{}, 10)
	release := make(chan struct{})
	k := newKeyWalks(func(ctx context.Context) error {
		walks.Add(1)
		entered <- struct{}{}
		<-release
		return nil
	})

	k.Request()
	k.Request()
	k.Request()
	go k.Run(t.Context())

	<-entered
	k.Request()
	k.Request()
	release <- struct{}{}
	<-entered
	release <- struct{}{}

	select {
	case <-entered:
		t.Fatal("a third walk ran, want the requests made during the first walk to give one more")
	case <-time.After(100 * time.Millisecond):
	}
	if n := walks.Load(); n != 2 {
		t.Errorf("walks = %d, want 2", n)
	}
}

// A walk that fails is tried again until one completes.
func TestKeyWalks_RetriesUntilAWalkCompletes(t *testing.T) {
	saved := keyWalkFirstRetry
	keyWalkFirstRetry = time.Millisecond
	t.Cleanup(func() { keyWalkFirstRetry = saved })

	var attempts atomic.Int32
	done := make(chan struct{})
	k := newKeyWalks(func(ctx context.Context) error {
		if attempts.Add(1) < 3 {
			return errors.New("control plane not ready")
		}
		close(done)
		return nil
	})
	k.Request()
	go k.Run(t.Context())

	select {
	case <-done:
	case <-time.After(5 * time.Second):
		t.Fatal("no walk completed")
	}
	if n := attempts.Load(); n != 3 {
		t.Errorf("attempts = %d, want 3", n)
	}
}
