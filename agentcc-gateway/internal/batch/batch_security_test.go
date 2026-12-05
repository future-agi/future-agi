package batch

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"

	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/redisstate"
)

// ---------------------------------------------------------------------------
// Batch ids
// ---------------------------------------------------------------------------

func TestBatchIDsAreLongAndRandom(t *testing.T) {
	seen := map[string]bool{}
	for i := 0; i < 200; i++ {
		id := generateBatchID()
		hexPart, ok := strings.CutPrefix(id, "batch-")
		if !ok || len(hexPart) != 32 {
			t.Fatalf("id %q: want batch- and 128 bits (32 hex characters)", id)
		}
		if seen[id] {
			t.Fatalf("id %q was generated twice", id)
		}
		seen[id] = true
	}
}

// ---------------------------------------------------------------------------
// Owner checks: the id alone opens nothing
// ---------------------------------------------------------------------------

func blockingHandler(release <-chan struct{}) BatchHandler {
	return func(ctx context.Context, req *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		select {
		case <-release:
			return successHandler(ctx, req)
		case <-ctx.Done():
			return nil, nil, ctx.Err()
		}
	}
}

func TestSharedBatchOfAnotherOwnerIsNotFoundAndUntouched(t *testing.T) {
	forEachStore(t, func(t *testing.T, store SharedStore) {
		ctx := context.Background()
		release := make(chan struct{})
		a := fastReplica(t, blockingHandler(release), store)
		b := fastReplica(t, successHandler, store)

		created, err := a.SubmitCtx(ctx, "org-a", namedRequests(2), 1)
		if err != nil {
			t.Fatal(err)
		}

		// Org B, another replica, holding A's id; and a caller that names no owner.
		for _, owner := range []string{"org-b", ""} {
			if _, err := b.Lookup(ctx, owner, created.ID); !errors.Is(err, ErrNotFound) {
				t.Fatalf("Lookup as %q = %v, want ErrNotFound (same as an unknown batch)", owner, err)
			}
			if _, err := b.CancelByID(ctx, owner, created.ID); !errors.Is(err, ErrNotFound) {
				t.Fatalf("CancelByID as %q = %v, want ErrNotFound", owner, err)
			}
		}
		// A's batch was not touched.
		m, err := store.Meta(ctx, created.ID)
		if err != nil || m.Status != "processing" || m.CancelRequested || m.Owner != "org-a" {
			t.Fatalf("batch after the foreign attempts = %+v, %v; want processing, not cancelled, owner org-a", m, err)
		}

		// A still reads it, and it runs to completion.
		if got, err := b.Lookup(ctx, "org-a", created.ID); err != nil || got.Total != 2 {
			t.Fatalf("Lookup as the owner = %+v, %v", got, err)
		}
		close(release)
		done := waitDoneFor(t, b, "org-a", created.ID)
		if done.GetStatus() != "completed" {
			t.Fatalf("status = %q, want completed", done.GetStatus())
		}
	})
}

func TestLocalBatchOfAnotherOwnerIsNotFoundAndUntouched(t *testing.T) {
	ctx := context.Background()
	release := make(chan struct{})
	p := NewProcessor(blockingHandler(release))
	created, err := p.SubmitCtx(ctx, "org-a", makeRequests(2), 1)
	if err != nil {
		t.Fatal(err)
	}
	for _, owner := range []string{"org-b", ""} {
		if _, err := p.Lookup(ctx, owner, created.ID); !errors.Is(err, ErrNotFound) {
			t.Fatalf("Lookup as %q = %v, want ErrNotFound", owner, err)
		}
		if _, err := p.CancelByID(ctx, owner, created.ID); !errors.Is(err, ErrNotFound) {
			t.Fatalf("CancelByID as %q = %v, want ErrNotFound", owner, err)
		}
	}
	if status := created.GetStatus(); status != "processing" {
		t.Fatalf("status after the foreign attempts = %q, want processing", status)
	}
	if got, err := p.Lookup(ctx, "org-a", created.ID); err != nil || got != created {
		t.Fatalf("Lookup as the owner = %v, %v", got, err)
	}
	close(release)
	waitDoneFor(t, p, "org-a", created.ID)
}

// A batch with no owner (or a caller naming none) must not match on "" == "".
func TestBatchWithNoOwnerIsNotReadableOrCancellable(t *testing.T) {
	ctx := context.Background()
	forEachStore(t, func(t *testing.T, store SharedStore) {
		p := fastReplica(t, successHandler, store)
		const id = "batch-ownerless"
		if err := store.Create(ctx, Meta{ID: id, Status: "processing", Total: 1, MaxConc: 1, CreatedAt: time.Now()}, namedRequests(1), time.Hour); err != nil {
			t.Fatal(err)
		}
		if err := store.Register(ctx, id, time.Hour); err != nil {
			t.Fatal(err)
		}
		if err := store.Confirm(ctx, id); err != nil {
			t.Fatal(err)
		}
		if _, err := p.Lookup(ctx, "", id); !errors.Is(err, ErrNotFound) {
			t.Fatalf("Lookup of an ownerless batch with no owner = %v, want ErrNotFound", err)
		}
		if _, err := p.Lookup(ctx, "org-a", id); !errors.Is(err, ErrNotFound) {
			t.Fatalf("Lookup of an ownerless batch as org-a = %v, want ErrNotFound", err)
		}
		if _, err := p.CancelByID(ctx, "", id); !errors.Is(err, ErrNotFound) {
			t.Fatalf("CancelByID of an ownerless batch with no owner = %v, want ErrNotFound", err)
		}
		if m, err := store.Meta(ctx, id); err != nil || m.CancelRequested {
			t.Fatalf("the refused cancel touched the batch: %+v, %v", m, err)
		}
	})

	t.Run("local", func(t *testing.T) {
		p := NewProcessor(successHandler)
		b := p.Submit(makeRequests(1), 1) // no owner
		if _, err := p.Lookup(ctx, "", b.ID); !errors.Is(err, ErrNotFound) {
			t.Fatalf("Lookup of an ownerless local batch with no owner = %v, want ErrNotFound", err)
		}
		if _, err := p.CancelByID(ctx, "", b.ID); !errors.Is(err, ErrNotFound) {
			t.Fatalf("CancelByID of an ownerless local batch with no owner = %v, want ErrNotFound", err)
		}
	})
}

func TestSubmitWithoutAnOwnerIsRefused(t *testing.T) {
	ctx := context.Background()
	forEachStore(t, func(t *testing.T, store SharedStore) {
		p := fastReplica(t, successHandler, store)
		if b, err := p.SubmitCtx(ctx, "", namedRequests(1), 1); !errors.Is(err, ErrOwnerRequired) || b != nil {
			t.Fatalf("SubmitCtx with no owner = %+v, %v, want ErrOwnerRequired", b, err)
		}
		if ids, _ := store.Unleased(ctx); len(ids) != 0 {
			t.Fatalf("a refused submit left %v behind", ids)
		}
	})
	t.Run("local", func(t *testing.T) {
		if b, err := NewProcessor(successHandler).SubmitCtx(ctx, "", makeRequests(1), 1); !errors.Is(err, ErrOwnerRequired) || b != nil {
			t.Fatalf("SubmitCtx with no owner = %+v, %v, want ErrOwnerRequired", b, err)
		}
	})
}

// ---------------------------------------------------------------------------
// No prompt, result, key or Redis error text in errors or logs
// ---------------------------------------------------------------------------

const (
	promptMarker = "PROMPT-SECRET-42"
	resultMarker = "RESULT-SECRET-91"
	keyMarker    = "batch-SECRETID-5d"
)

// A Redis failure on each store path yields an error with no body, result, key,
// batch id, prefix or owner in it, and nothing to unwrap it into.
func TestRedisStoreFailureErrorsCarryNoContent(t *testing.T) {
	const prefix = "agentcc:batch:v1:"
	detail := "WRONGTYPE on key " + prefix + "{" + keyMarker + "}:req value " + promptMarker + " " + resultMarker
	for _, failure := range []struct {
		name string
		err  error
		want string
	}{
		{"redis error", errors.New(detail), "operation failed"},
		{"circuit open", redisstate.ErrCircuitOpen, "circuit open"},
	} {
		t.Run(failure.name, func(t *testing.T) {
			s := &RedisStore{prefix: prefix, exec: func(func(redis.UniversalClient) error) error { return failure.err }}
			ctx := context.Background()
			l := Lease{ID: keyMarker, Owner: "replica-x", Fence: 1}
			reqs := []*models.ChatCompletionRequest{{Model: "m", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"` + promptMarker + `"`)}}}}
			res := &Result{Index: 0, Status: "error", Error: resultMarker}

			calls := map[string]func() error{
				"Create":      func() error { return s.Create(ctx, Meta{ID: keyMarker, Owner: "org-SECRET", Status: "processing"}, reqs, time.Hour) },
				"Meta":        func() error { _, err := s.Meta(ctx, keyMarker); return err },
				"Results":     func() error { _, err := s.Results(ctx, keyMarker); return err },
				"Started":     func() error { _, err := s.Started(ctx, keyMarker); return err },
				"Requests":    func() error { _, err := s.Requests(ctx, keyMarker); return err },
				"Claim":       func() error { _, err := s.Claim(ctx, keyMarker, "replica-x", time.Minute); return err },
				"Renew":       func() error { return s.Renew(ctx, l, time.Minute, time.Hour) },
				"Register":    func() error { return s.Register(ctx, keyMarker, time.Hour) },
				"Confirm":     func() error { return s.Confirm(ctx, keyMarker) },
				"Discard":     func() error { return s.Discard(ctx, keyMarker, time.Now(), time.Minute) },
				"Release":     func() error { return s.Release(ctx, l) },
				"Unleased":    func() error { _, err := s.Unleased(ctx); return err },
				"MarkStarted": func() error { _, err := s.MarkStarted(ctx, l, 0, time.Hour); return err },
				"SetResult":   func() error { return s.SetResult(ctx, l, 0, res, time.Hour) },
				"Cancel":      func() error { _, err := s.Cancel(ctx, keyMarker); return err },
				"Finish":      func() error { return s.Finish(ctx, l, time.Now(), time.Hour) },
			}
			for name, call := range calls {
				err := call()
				var storeErr *StoreError
				if !errors.As(err, &storeErr) {
					t.Errorf("%s: error = %v, want a *StoreError", name, err)
					continue
				}
				text := err.Error()
				for _, leak := range []string{promptMarker, resultMarker, keyMarker, "org-SECRET", "agentcc:batch", "WRONGTYPE"} {
					if strings.Contains(text, leak) {
						t.Errorf("%s: the error text leaks %q: %s", name, leak, text)
					}
				}
				if !strings.Contains(text, failure.want) {
					t.Errorf("%s: error %q does not say %q", name, text, failure.want)
				}
				if errors.Unwrap(err) != nil {
					t.Errorf("%s: the error wraps another, which a reporter would unwrap", name)
				}
			}
		})
	}
}

// A stored value that does not decode is an error that does not quote it.
func TestDecodeErrorsDoNotQuoteTheDocument(t *testing.T) {
	garbage := `{"index": ` + promptMarker + resultMarker
	if _, err := decodeRequests(garbage); err == nil || strings.Contains(err.Error(), promptMarker) || strings.Contains(err.Error(), resultMarker) {
		t.Fatalf("decodeRequests error = %v", err)
	}
	if _, err := decodeResult(garbage); err == nil || strings.Contains(err.Error(), promptMarker) || strings.Contains(err.Error(), resultMarker) {
		t.Fatalf("decodeResult error = %v", err)
	}
}

type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

// failResultStore cannot store results, so the processor takes its failure paths.
type failResultStore struct{ *memStore }

func (failResultStore) SetResult(context.Context, Lease, int, *Result, time.Duration) error {
	return &StoreError{Op: "set result"}
}

// The processor's own log lines (here its failure paths) carry no prompt and no
// provider result or error text.
func TestProcessorLogsCarryNoPromptOrResult(t *testing.T) {
	var logs syncBuffer
	old := slog.Default()
	slog.SetDefault(slog.New(slog.NewTextHandler(&logs, &slog.HandlerOptions{Level: slog.LevelDebug})))
	t.Cleanup(func() { slog.SetDefault(old) })

	handler := func(context.Context, *models.ChatCompletionRequest) (*models.ChatCompletionResponse, map[string]string, error) {
		return nil, nil, errors.New("provider said " + resultMarker)
	}
	p := fastReplica(t, handler, failResultStore{newMemStore()})
	reqs := []*models.ChatCompletionRequest{{Model: "m", Messages: []models.Message{{Role: "user", Content: json.RawMessage(`"` + promptMarker + `"`)}}}}
	if _, err := p.SubmitCtx(context.Background(), "org-a", reqs, 1); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "the failure path to log", func() bool { return strings.Contains(logs.String(), "could not store an item result") })
	p.Stop()

	out := logs.String()
	for _, leak := range []string{promptMarker, resultMarker, "org-a"} {
		if strings.Contains(out, leak) {
			t.Fatalf("the log leaks %q:\n%s", leak, out)
		}
	}
}
