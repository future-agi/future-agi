package server

import (
	"context"
	"strings"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
)

// payloadMeter records the bytes the byte quota is asked about.
type payloadMeter struct {
	NoopMetering
	bytes []int64
}

func (m *payloadMeter) CheckIngestBytes(_ context.Context, _ string, n int64) auth.CheckResult {
	m.bytes = append(m.bytes, n)
	return auth.CheckResult{Allowed: true}
}

// A Langfuse span is measured as it was sent: usage and the byte quota count
// the same bytes as for a span whose attributes are not mapped, here one whose
// prefix is as long but unknown. The attributes the mapping adds are stored,
// not counted.
func TestLangfuseSpanIsMeasuredAsSent(t *testing.T) {
	question := `[{"role":"user","content":"` + strings.Repeat("What is the capital of France? ", 200) + `"}]`
	answer := `{"role":"assistant","content":"` + strings.Repeat("Paris. ", 200) + `"}`
	body := func(prefix string) []byte {
		traces := makeTraces("generation", testProjectID)
		rs := traces.ResourceSpans().At(0)
		rs.Resource().Attributes().PutStr("project_name", "agent-proj")
		attrs := rs.ScopeSpans().At(0).Spans().At(0).Attributes()
		attrs.PutStr(prefix+"observation.type", "generation")
		attrs.PutStr(prefix+"observation.model.name", "gpt-4o-mini")
		attrs.PutStr(prefix+"observation.usage_details", `{"input": 12, "output": 9}`)
		attrs.PutStr(prefix+"observation.input", question)
		attrs.PutStr(prefix+"observation.output", answer)
		attrs.PutStr(prefix+"observation.metadata.team", `"search"`)
		attrs.PutStr("user.id", "user-1")
		return protoBody(t, traces)
	}

	usage, meter := &payloadUsage{}, &payloadMeter{}
	ch, writer := newCHBodies(t)
	s := New(Config{BatchMaxRows: 1 << 30}, writer, nil, usage, meter)
	postTestOTLP(t, s, testOrgID, testProjectID, body("langfuse."))
	postTestOTLP(t, s, testOrgID, testProjectID, body("othertool"))
	if len(usage.bytes) != 2 || usage.bytes[0] != usage.bytes[1] {
		t.Errorf("usage bytes = %v, want two equal amounts", usage.bytes)
	}
	if len(meter.bytes) != 2 || meter.bytes[0] != meter.bytes[1] {
		t.Errorf("quota bytes = %v, want two equal amounts", meter.bytes)
	}

	s.drainNow(context.Background())
	ch.mu.Lock()
	defer ch.mu.Unlock()
	stored := ""
	for _, b := range ch.tables["spans"] {
		stored += string(b)
	}
	if !strings.Contains(stored, `"prompt_tokens":12`) || !strings.Contains(stored, `"model":"gpt-4o-mini"`) {
		t.Error("the mapped model and token counts are not stored")
	}
}
