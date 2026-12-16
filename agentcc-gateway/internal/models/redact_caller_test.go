package models

import (
	"context"
	"encoding/json"
	"net/http"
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

	want := "provider rejected " + redacted + " and " + redacted + " for caller " + callerKey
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
