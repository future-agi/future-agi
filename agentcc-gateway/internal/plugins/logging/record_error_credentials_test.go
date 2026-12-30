package logging

import (
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// syntheticKey has the shape of the key models' redaction tests use; it is
// not a credential.
const syntheticKey = "AIzaSyD-ThisIsTheShapeOfARealGoogleKey_123456"

// A provider that cannot be reached fails with a *url.Error naming the URL it
// called, not an APIError, and a provider that takes its key in the query
// string puts the key in that URL. The request log's error_message is posted
// to the platform, where the dashboard shows it: it must not carry the key.
func TestRequestLogErrorMessageRedactsCredentials(t *testing.T) {
	keyed := "https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash-preview:generateContent?key=" + syntheticKey
	transport := &url.Error{Op: "Post", URL: keyed, Err: errors.New("dial tcp 192.0.2.1:443: connect: connection refused")}
	failures := map[string]error{
		"a transport error":         transport,
		"a wrapped transport error": fmt.Errorf("gemini: request failed: %w", transport),
		"a password in the URL":     &url.Error{Op: "Post", URL: "https://user:" + syntheticKey + "@llm.example.test/v1/chat/completions", Err: errors.New("EOF")},
		// A provider's parsed error body is an APIError built without a
		// constructor, so nothing redacted the upstream's text.
		"an upstream error body": &models.APIError{Status: 502, Type: models.ErrTypeUpstream, Code: "provider_error", Message: transport.Error()},
	}
	for name, failure := range failures {
		t.Run(name, func(t *testing.T) {
			rc := newRC()
			rc.Errors = []error{failure}

			rec := buildRecord(rc, enabledCfg())
			if strings.Contains(rec.ErrorMessage, syntheticKey) {
				t.Errorf("the request log's error_message carries the credential: %s", rec.ErrorMessage)
			}
			if !strings.Contains(rec.ErrorMessage, "connection refused") && !strings.Contains(rec.ErrorMessage, "EOF") {
				t.Errorf("the request log's error_message lost the failure: %s", rec.ErrorMessage)
			}

			// What the gateway posts to the platform.
			record, entry := w2B1Log(t, rc, nil, nil)
			if strings.Contains(record.ErrorMessage, syntheticKey) {
				t.Errorf("the buffered record's error_message carries the credential: %s", record.ErrorMessage)
			}
			body, err := json.Marshal(entry)
			if err != nil {
				t.Fatal(err)
			}
			if strings.Contains(string(body), syntheticKey) {
				t.Errorf("the request-log payload carries the credential: %s", body)
			}
			if entry["error_message"] == nil {
				t.Errorf("the request-log payload has no error_message: %s", body)
			}
		})
	}
}
