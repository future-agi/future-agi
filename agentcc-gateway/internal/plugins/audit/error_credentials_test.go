package audit

import (
	"context"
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
// string. The audit record's reason must not carry the key.
func TestPlugin_ErrorReasonRedactsCredentials(t *testing.T) {
	for _, endpoint := range []string{"chat", "decision"} {
		t.Run(endpoint, func(t *testing.T) {
			sink := &testSink{}
			p := New(testLogger(sink), true)

			rc := makeRC("gemini-3-flash-preview", "gemini", nil)
			rc.EndpointType = endpoint
			rc.Errors = append(rc.Errors, &url.Error{
				Op:  "Post",
				URL: "https://user:" + syntheticKey + "@llm.example.test/v1beta/models/gemini-3-flash-preview:generateContent?key=" + syntheticKey,
				Err: errors.New("dial tcp 192.0.2.1:443: connect: connection refused"),
			})

			p.ProcessResponse(context.Background(), rc)
			p.Close()
			if !waitFor(sink, 1) {
				t.Fatal("expected 1 event")
			}
			e := sink.find("request", "request_completed")
			if e == nil {
				t.Fatal("request_completed event not found")
			}
			if e.Outcome != "error" {
				t.Errorf("outcome = %q", e.Outcome)
			}
			if strings.Contains(e.Reason, syntheticKey) {
				t.Errorf("the audit reason carries the credential: %s", e.Reason)
			}
			if !strings.Contains(e.Reason, "llm.example.test") {
				t.Errorf("the audit reason lost the host it failed to reach: %s", e.Reason)
			}
		})
	}
}
