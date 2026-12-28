package catalog

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"sync"
	"testing"
)

type captureErrorHandler struct {
	mu      sync.Mutex
	records []slog.Record
}

func (h *captureErrorHandler) Enabled(_ context.Context, level slog.Level) bool {
	return level >= slog.LevelError
}

func (h *captureErrorHandler) Handle(_ context.Context, r slog.Record) error {
	h.mu.Lock()
	defer h.mu.Unlock()
	h.records = append(h.records, r.Clone())
	return nil
}

func (h *captureErrorHandler) WithAttrs(_ []slog.Attr) slog.Handler { return h }
func (h *captureErrorHandler) WithGroup(_ string) slog.Handler      { return h }

func (h *captureErrorHandler) count() int {
	h.mu.Lock()
	defer h.mu.Unlock()
	return len(h.records)
}

func makeOpenRouterList(t *testing.T, total, unpriced int) []byte {
	t.Helper()
	type modelEntry struct {
		ID      string            `json:"id"`
		Name    string            `json:"name"`
		Pricing map[string]string `json:"pricing"`
	}
	list := make([]modelEntry, 0, total)
	for i := range total {
		pricing := map[string]string{
			"prompt":     "0.000001",
			"completion": "0.000002",
		}
		if i < unpriced {
			// An unknown price line next to zero prompt/completion makes the
			// model unpriced (completePricing returns false, ManagedBillable=false).
			pricing = map[string]string{
				"prompt":              "0",
				"completion":          "0",
				"unknown_future_line": "0.000005",
			}
		}
		list = append(list, modelEntry{
			ID:      fmt.Sprintf("acme/model-%d", i),
			Name:    fmt.Sprintf("Model %d", i),
			Pricing: pricing,
		})
	}
	body, err := json.Marshal(map[string]any{"data": list})
	if err != nil {
		t.Fatal(err)
	}
	return body
}

func TestRefreshLogsErrorOnBillableDropOverTenPercentAndKeepsNewSnapshot(t *testing.T) {
	handler := &captureErrorHandler{}
	prevLogger := slog.Default()
	slog.SetDefault(slog.New(handler))
	t.Cleanup(func() { slog.SetDefault(prevLogger) })

	u := newFakeUpstream(t, makeOpenRouterList(t, 10, 0))
	s, r, _ := newTestRefresher(t, u, newFakeClock(), Options{})

	r.RefreshModels("or")
	if got := managedBillableCount(s.Load(), "or"); got != 10 {
		t.Fatalf("initial billable count = %d, want 10", got)
	}
	if handler.count() != 0 {
		t.Fatalf("unexpected error logs on initial refresh: %d", handler.count())
	}

	// Exactly 10% drop (10 -> 9): should NOT trigger the >10% error alarm.
	u.set(func(u *fakeUpstream) { u.models = makeOpenRouterList(t, 10, 1) })
	r.RefreshModels("or")
	if got := managedBillableCount(s.Load(), "or"); got != 9 {
		t.Fatalf("billable count after 10%% drop = %d, want 9", got)
	}
	if handler.count() != 0 {
		t.Fatalf("10%% drop should not log error, got %d", handler.count())
	}

	// Reset back to 10 billable models, then drop to 8 (20% drop > 10%).
	u.set(func(u *fakeUpstream) { u.models = makeOpenRouterList(t, 10, 0) })
	r.RefreshModels("or")
	u.set(func(u *fakeUpstream) { u.models = makeOpenRouterList(t, 10, 2) })
	r.RefreshModels("or")

	// New snapshot MUST be kept (not reverted to old prices) and error logged.
	if got := managedBillableCount(s.Load(), "or"); got != 8 {
		t.Fatalf("billable count after 20%% drop = %d, want 8 (new list must be kept)", got)
	}
	if handler.count() != 1 {
		t.Fatalf("error log count after 20%% drop = %d, want 1", handler.count())
	}
}
