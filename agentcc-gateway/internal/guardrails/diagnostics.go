package guardrails

import (
	"context"
	"fmt"
	"log/slog"
	"sync"
)

// postDiagnostics holds framework diagnostic emissions until the sequential
// post phase accepts the response. Async checks can finish on either side of
// that decision without blocking, and diagnostics for denied responses are
// discarded.
type postDiagnostics struct {
	mu                 sync.Mutex
	finished, accepted bool
	pending            []func()
}

func (d *postDiagnostics) record(emit func()) {
	d.mu.Lock()
	if !d.finished {
		d.pending = append(d.pending, emit)
		d.mu.Unlock()
		return
	}
	accepted := d.accepted
	d.mu.Unlock()
	if accepted {
		emit()
	}
}

func (d *postDiagnostics) finalize(accepted bool) {
	d.mu.Lock()
	d.finished, d.accepted = true, accepted
	pending := d.pending
	d.pending = nil
	d.mu.Unlock()
	if accepted {
		for _, emit := range pending {
			emit()
		}
	}
}

func logDiagnostic(input *CheckInput, level slog.Level, message string, args ...any) {
	if input == nil || input.postDiagnostics == nil {
		slog.Log(context.Background(), level, message, args...)
		return
	}
	// Freeze panic values as text when captured rather than retaining arbitrary
	// objects across the post phase.
	for i := 0; i+1 < len(args); i += 2 {
		if args[i] == "panic" {
			args[i+1] = fmt.Sprint(args[i+1])
		}
	}
	input.postDiagnostics.record(func() {
		slog.Log(context.Background(), level, message, args...)
	})
}
