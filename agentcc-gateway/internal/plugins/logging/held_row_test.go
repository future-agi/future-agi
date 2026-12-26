package logging

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// Only the row of a request that failed before it was sent to a model is given to
// the caller that asked for it. Every other row is sent at once, with its bodies.
func TestOnlyARowOfAnUnsentFailureIsGivenToItsCaller(t *testing.T) {
	for _, tc := range []struct {
		name                     string
		failed, dispatched, asks bool
		given                    bool
	}{
		{"failed before it was sent", true, false, true, true},
		{"failed after it was sent", true, true, true, false},
		{"an answer without a call", false, false, true, false},
		{"an answer", false, true, true, false},
		{"nobody asks", true, false, false, false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := New(config.RequestLoggingConfig{Enabled: true, IncludeBodies: true}, nil)
			f := NewLogFlusher("", "", time.Hour, 10)
			p.SetFlusher(f)
			t.Cleanup(p.emitter.Close)
			ctx, _ := models.WithRequestScope(context.Background(), "r1")
			if tc.dispatched {
				models.MarkDispatched(ctx)
			}
			var given models.LogRow
			if tc.asks {
				ctx = models.WithLogRowTaker(ctx, func(row models.LogRow) { given = row })
			}
			rc := &models.RequestContext{RequestID: "r1", Model: "m", StartTime: time.Now(), Request: &models.ChatCompletionRequest{Model: "m"}}
			if tc.failed {
				rc.Errors = []error{errors.New("no")}
			}
			p.ProcessResponse(ctx, rc)
			if (given != nil) != tc.given {
				t.Fatalf("row given: %v, want %v", given != nil, tc.given)
			}
			if tc.given {
				if len(f.buffer) != 0 {
					t.Fatal("the row was sent too")
				}
				given.DropBodies()
				given.Send()
			}
			if len(f.buffer) != 1 || f.states["r1"] == nil {
				t.Fatalf("%d rows sent, want 1 with its state", len(f.buffer))
			}
			if body := f.buffer[0].RequestBody != nil; body == tc.given {
				t.Errorf("the row has a request body: %v, want %v", body, !tc.given)
			}
		})
	}
}
