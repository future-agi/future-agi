package models

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestRedactForCallerWithSecretsAndRequestContext(t *testing.T) {
	orgKey := "caller-org-provider-key-" + strings.Repeat("a", 16)
	quotedKey := `caller"org\key-` + strings.Repeat("b", 16)
	callerKey := "sk-proj-" + strings.Repeat("Xy9", 10)

	escapedJSON, err := json.Marshal(quotedKey)
	if err != nil {
		t.Fatal(err)
	}
	escapedForm := string(escapedJSON[1 : len(escapedJSON)-1])
	message := "provider rejected " + orgKey + " and " + escapedForm + " for caller " + callerKey

	// Without the org keys recorded, they stay untouched.
	if got := (*RequestContext)(nil).RedactForCaller(message); !strings.Contains(got, orgKey) {
		t.Fatalf("nil RequestContext unexpectedly removed unconfigured key: %q", got)
	}

	rc := AcquireRequestContext()
	rc.AddLogSecrets(orgKey, quotedKey)

	want := "provider rejected " + redacted + " and " + redacted + " for caller " + redacted
	if got := rc.RedactForCaller(message); got != want {
		t.Errorf("rc.RedactForCaller = %q, want %q", got, want)
	}
	if got := RedactForCallerWithSecrets(message, orgKey, quotedKey); got != want {
		t.Errorf("RedactForCallerWithSecrets = %q, want %q", got, want)
	}

	// RedactAPIErrorForCaller returns a redacted copy without mutating the original.
	orig := &APIError{
		Status:  http.StatusUnauthorized,
		Type:    ErrTypeAuthentication,
		Code:    "provider_401",
		Message: message,
	}
	redactedErr := rc.RedactAPIErrorForCaller(orig)
	if redactedErr == orig {
		t.Fatal("expected a redacted copy, got original pointer")
	}
	if redactedErr.Message != want {
		t.Errorf("redactedErr.Message = %q, want %q", redactedErr.Message, want)
	}
	if orig.Message != message {
		t.Error("RedactAPIErrorForCaller mutated original APIError")
	}
	if rc.RedactAPIErrorForCaller(nil) != nil {
		t.Error("RedactAPIErrorForCaller(nil) should return nil")
	}

	// Clean error returns the original pointer untouched.
	clean := &APIError{Status: http.StatusBadGateway, Message: "upstream unavailable"}
	if rc.RedactAPIErrorForCaller(clean) != clean {
		t.Error("expected unchanged APIError pointer for clean message")
	}

	// CallerRedactor detaches secrets before Release so recycled contexts cannot
	// race or lose the captured credentials.
	direct := CallerRedactor(context.Background(), rc)
	fromCtx := CallerRedactor(WithRequestContext(context.Background(), rc), nil)
	rc.Release()

	reused := AcquireRequestContext()
	defer reused.Release()
	reused.AddLogSecrets("other-tenant-key-" + strings.Repeat("z", 16))

	for name, fn := range map[string]func(string) string{"direct": direct, "ctx": fromCtx} {
		if got := fn(message); got != want {
			t.Errorf("%s CallerRedactor after Release = %q, want %q", name, got, want)
		}
	}
}

func TestRedactForCaller_KeyShapedPathSegmentAndUpstreamBody(t *testing.T) {
	openAIKey := "sk-proj-" + strings.Repeat("Ab9", 10)
	googleKey := "AIzaSyD-" + strings.Repeat("Cd8", 12)
	groqKey := "gsk_" + strings.Repeat("Ef7", 10)

	cases := []struct {
		name     string
		message  string
		mustDrop string
		want     string
	}{
		{
			name:     "key-shaped URL path segment",
			message:  `Post "https://api.example.com/v1/keys/` + openAIKey + `/chat": connection reset`,
			mustDrop: openAIKey,
			want:     `Post "https://api.example.com/v1/keys/` + redacted + `/chat": connection reset`,
		},
		{
			name:     "google key-shaped URL path segment",
			message:  `GET https://generativelanguage.googleapis.com/v1/` + googleKey + `/models: 502`,
			mustDrop: googleKey,
			want:     `GET https://generativelanguage.googleapis.com/v1/` + redacted + `/models: 502`,
		},
		{
			name:     "JSON-escaped URL path segment",
			message:  `{"url":"https:\/\/api.example.com\/v1\/` + openAIKey + `\/chat"}`,
			mustDrop: openAIKey,
			want:     `{"url":"https:\/\/api.example.com\/v1\/` + redacted + `\/chat"}`,
		},
		{
			name:     "JSON unicode-escaped URL path segment",
			message:  `{"url":"https:\u002f\u002fapi.example.com\u002fv1\u002f` + openAIKey + `\u002fchat"}`,
			mustDrop: openAIKey,
			want:     `{"url":"https:\u002f\u002fapi.example.com\u002fv1\u002f` + redacted + `\u002fchat"}`,
		},
		{
			name:     "key in upstream error body free text",
			message:  `{"error":{"message":"Incorrect API key provided: ` + openAIKey + `. Verify your key."}}`,
			mustDrop: openAIKey,
			want:     `{"error":{"message":"Incorrect API key provided: ` + redacted + `. Verify your key."}}`,
		},
		{
			name:     "groq key in upstream error body free text",
			message:  "upstream error (HTTP 401): rejected credential " + groqKey + " for model llama-3.3-70b",
			mustDrop: groqKey,
			want:     "upstream error (HTTP 401): rejected credential " + redacted + " for model llama-3.3-70b",
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			got := RedactForCaller(tc.message)
			if strings.Contains(got, tc.mustDrop) {
				t.Errorf("RedactForCaller kept key-shaped value: %q", got)
			}
			if got != tc.want {
				t.Errorf("RedactForCaller = %q, want %q", got, tc.want)
			}

			gotWithSecrets := RedactForCallerWithSecrets(tc.message)
			if gotWithSecrets != tc.want {
				t.Errorf("RedactForCallerWithSecrets = %q, want %q", gotWithSecrets, tc.want)
			}

			gotRead := ReadForCaller(strings.NewReader(tc.message), 4096)
			if gotRead != tc.want {
				t.Errorf("ReadForCaller = %q, want %q", gotRead, tc.want)
			}

			w := httptest.NewRecorder()
			WriteError(w, &APIError{
				Status:  http.StatusBadGateway,
				Type:    ErrTypeUpstream,
				Code:    "provider_502",
				Message: tc.message,
			})
			if strings.Contains(w.Body.String(), tc.mustDrop) {
				t.Errorf("WriteError body kept key-shaped value: %s", w.Body.String())
			}
			var resp ErrorResponse
			if err := json.Unmarshal(w.Body.Bytes(), &resp); err != nil {
				t.Fatalf("decoding error body: %v", err)
			}
			if resp.Error.Message != tc.want {
				t.Errorf("WriteError message = %q, want %q", resp.Error.Message, tc.want)
			}
		})
	}
}
