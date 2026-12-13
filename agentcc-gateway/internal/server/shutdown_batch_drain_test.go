package server

import (
	"context"
	"errors"
	"slices"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/batch"
	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/providers"
)

// drainTestStore holds one submission inside Create until released, so the
// batch processor has work in flight that a drain must wait for. Anything the
// test does not reach panics through the nil embedded store.
type drainTestStore struct {
	batch.ReplicatedStore
	once       sync.Once
	entered    chan struct{}
	release    chan struct{}
	registered atomic.Bool
}

func newDrainTestStore() *drainTestStore {
	return &drainTestStore{entered: make(chan struct{}), release: make(chan struct{})}
}

func (s *drainTestStore) Create(context.Context, batch.Meta, []*models.ChatCompletionRequest, time.Duration) error {
	s.once.Do(func() { close(s.entered) })
	<-s.release
	return nil
}
func (s *drainTestStore) Register(context.Context, string, time.Duration) error {
	s.registered.Store(true)
	return nil
}
func (s *drainTestStore) Confirm(context.Context, string) error { return nil }
func (s *drainTestStore) Claim(context.Context, string, string, time.Duration) (batch.Lease, error) {
	return batch.Lease{}, batch.ErrLeaseHeld
}
func (s *drainTestStore) Unleased(context.Context) ([]string, error) { return nil, nil }

// newDrainTestServer is a server whose batch processor has one submission
// stuck in the store's Create.
func newDrainTestServer(t *testing.T) (*Server, *drainTestStore) {
	t.Helper()
	cfg := config.DefaultConfig()
	registry, err := providers.NewRegistry(cfg)
	if err != nil {
		t.Fatal(err)
	}
	srv := New(cfg, "", registry, pipeline.NewEngine(), nil, nil, nil, nil, testModelDBPtr(), nil, nil)
	store := newDrainTestStore()
	proc := batch.NewSharedProcessor(nil, store)
	t.Cleanup(proc.Stop)
	srv.batchProcessor = proc
	go func() {
		_, _ = proc.SubmitCtx(context.Background(), "org-a", []*models.ChatCompletionRequest{{Model: "m"}}, 1)
	}()
	select {
	case <-store.entered:
	case <-time.After(5 * time.Second):
		t.Fatal("the submission never reached the store")
	}
	return srv, store
}

// A drain that runs out of time is reported, but every remaining close still
// runs: the process must release what it holds before it exits.
func TestShutdownRunsEveryCloseWhenTheBatchDrainTimesOut(t *testing.T) {
	srv, store := newDrainTestServer(t)
	defer close(store.release)
	var steps []string
	srv.onCloseStep = func(name string) { steps = append(steps, name) }

	ctx, cancel := context.WithTimeout(context.Background(), 200*time.Millisecond)
	defer cancel()
	err := srv.Shutdown(ctx)
	if !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("Shutdown = %v, want the drain timeout reported", err)
	}
	want := []string{"video_audit", "video_exporter", "video_service", "registry"}
	if !slices.Equal(steps, want) {
		t.Fatalf("close steps run = %v, want %v", steps, want)
	}
}

// Shutdown returns only after the batch drain: the caller closes the shared
// Redis client once Shutdown returns, so in-flight work must be written first.
func TestShutdownDrainsBatchesBeforeItReturns(t *testing.T) {
	srv, store := newDrainTestServer(t)

	done := make(chan error, 1)
	go func() {
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		done <- srv.Shutdown(ctx)
	}()
	select {
	case err := <-done:
		t.Fatalf("Shutdown returned (%v) while a batch submission was still in flight", err)
	case <-time.After(150 * time.Millisecond):
	}

	close(store.release)
	select {
	case err := <-done:
		if err != nil {
			t.Fatalf("Shutdown = %v", err)
		}
	case <-time.After(5 * time.Second):
		t.Fatal("Shutdown did not return after the in-flight submission finished")
	}
	if !store.registered.Load() {
		t.Fatal("Shutdown returned before the in-flight submission finished writing to the store")
	}
}
