package mcp

import (
	"encoding/json"
	"fmt"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/mcp/telemetry"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/otel"
	"github.com/futureagi/agentcc-gateway/internal/tenant"
)

// The record and the trace of a call take a turn each for a large result, and only when
// they keep it.
func TestTheResultInARecordAndATraceTakesTurns(t *testing.T) {
	for _, tc := range []struct {
		mode models.ContentMode
		size int
		want int
	}{
		{models.ContentModeFull, 100_000, 1},
		{models.ContentModeFull, 100, 0},
		{models.ContentModeMetadata, 100_000, 0},
		{models.ContentModeNone, 100_000, 0},
	} {
		t.Run(fmt.Sprintf("%s, %d bytes", tc.mode, tc.size), func(t *testing.T) {
			turns, held := 0, false
			cc := &CallContext{
				Executed:  true,
				OrgConfig: &tenant.OrgConfig{Privacy: &tenant.PrivacyConfig{ContentMode: string(tc.mode), TraceContent: true}},
				Result:    json.RawMessage(`{"content":[{"type":"text","text":"` + strings.Repeat("a ", tc.size/2) + `"}]}`),
				ctx: answer.WithTurns(t.Context(), func(int) func() {
					turns, held = turns+1, true
					return func() { held = false }
				}),
			}
			rec := (&Server{}).buildRecord(cc, time.Now(), time.Now())
			if turns != tc.want || (len(rec.Result) > 0) != (tc.mode == models.ContentModeFull) {
				t.Errorf("record: %d turns, want %d; %d bytes of the result", turns, tc.want, len(rec.Result))
			}

			turns = 0
			exported := false
			NewToolTracer(telemetry.Options{IncludeBodies: true, Export: func([]*otel.Span) error {
				exported = true
				if held {
					t.Error("the trace is exported in the turn")
				}
				return nil
			}}).Start(cc)()
			if turns != tc.want || !exported {
				t.Errorf("trace: %d turns, want %d; exported %v", turns, tc.want, exported)
			}
		})
	}
}
