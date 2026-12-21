package otel

import (
	"context"
	"encoding/json"
	"errors"
	"net/url"
	"strings"
	"testing"
)

// syntheticKey has the shape of the key models' redaction tests use; it is
// not a credential.
const syntheticKey = "AIzaSyD-ThisIsTheShapeOfARealGoogleKey_123456"

// A provider that cannot be reached fails with a *url.Error naming the URL it
// called, which carries the key of a provider that takes it in the query
// string. The span is exported off the gateway, so its error must not carry
// the key.
func TestErrorSpanRedactsCredentials(t *testing.T) {
	for _, endpoint := range []string{"chat", "decision"} {
		t.Run(endpoint, func(t *testing.T) {
			exp := &captureExporter{}
			p := NewWithExporter(exp, 1.0, true)
			ctx := context.Background()

			rc := newTestRC()
			rc.EndpointType = endpoint
			rc.Errors = append(rc.Errors, &url.Error{
				Op:  "Post",
				URL: "https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash-preview:generateContent?key=" + syntheticKey,
				Err: errors.New("dial tcp 192.0.2.1:443: connect: connection refused"),
			})

			p.ProcessRequest(ctx, rc)
			p.ProcessResponse(ctx, rc)

			spans := exp.Spans()
			if len(spans) != 1 {
				t.Fatalf("expected 1 span, got %d", len(spans))
			}
			if spans[0].Status != "ERROR" {
				t.Fatalf("Status = %q, want ERROR", spans[0].Status)
			}
			msg, _ := spans[0].Attributes["error.message"].(string)
			if strings.Contains(msg, syntheticKey) {
				t.Errorf("the span's error.message carries the credential: %s", msg)
			}
			if !strings.Contains(msg, "generativelanguage.googleapis.com") {
				t.Errorf("the span's error.message lost the host it failed to reach: %s", msg)
			}
			exported, err := json.Marshal(spans[0])
			if err != nil {
				t.Fatal(err)
			}
			if strings.Contains(string(exported), syntheticKey) {
				t.Errorf("the exported span carries the credential: %s", exported)
			}
		})
	}
}
