package mcp

import (
	"bytes"
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/mcp/telemetry"
	otel "github.com/futureagi/agentcc-gateway/internal/otel"
)

const traceURLSigValue = "SYNTHSIGVALUE"

// A tool result that echoes a signed URL (?sig=...) is exported as the
// gen_ai.tool.call.result span attribute under full capture. The signature is
// the credential; the rest of the URL is diagnostic and stays.
func TestTraceToolResultURLSignature(t *testing.T) {
	signed := "https://provider.invalid/blob/object?alt=sse&sig=" + traceURLSigValue
	result, err := json.Marshal(map[string]any{
		"content":           []any{map[string]any{"type": "text", "text": "download " + signed}},
		"structuredContent": map[string]any{"url": signed},
	})
	if err != nil {
		t.Fatal("fixture did not encode")
	}

	e := &traceCapture{}
	h := tracedHarness(t, e)
	d := *h.s.Deps()
	d.Tracer = NewToolTracer(telemetry.Options{Export: e.Export, IncludeBodies: true})
	h.s.SetDeps(d)
	h.onHook(func(hook string, cc *CallContext) {
		attribute("full")(hook, cc)
		if hook == hookEvidenceMeta {
			cc.Result = result
		}
	})
	resp := h.call(t, "up_ok", map[string]any{"q": "plain"})
	if resp.Error != nil || h.sink.only(t).Outcome != "success" {
		t.Fatal("synthetic call did not succeed")
	}
	server, client := spanPair(t, e)

	seen := false
	for _, span := range []*otel.Span{server, client} {
		body, ok := span.Attributes["gen_ai.tool.call.result"].(string)
		if !ok {
			continue
		}
		seen = true
		if strings.Contains(body, traceURLSigValue) {
			t.Errorf("gen_ai.tool.call.result kept the sig value:\n%s", body)
		}
		if !strings.Contains(body, "provider.invalid/blob/object") {
			t.Errorf("gen_ai.tool.call.result lost the URL itself:\n%s", body)
		}
	}
	if !seen {
		t.Fatal("full capture exported no gen_ai.tool.call.result")
	}
	raw, err := json.Marshal(e.spans)
	if err != nil {
		t.Fatal("spans did not encode")
	}
	if bytes.Contains(raw, []byte(traceURLSigValue)) {
		t.Error("sig value present in exported spans")
	}
}
