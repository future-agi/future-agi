package logging

import (
	"context"
	"encoding/json"
	"errors"
	"strings"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/routing"
)

// attemptLeakHost is the host every synthetic URL names; it must stay
// readable after redaction.
const attemptLeakHost = "provider.invalid"

// attemptFailures are the two shapes a failed provider call yields for one
// error text: a plain error (a transport failure the adapter passes on) and
// an upstream error body, an APIError built without a constructor.
func attemptFailures(text string) map[string]error {
	return map[string]error{
		"plain error": errors.New(text),
		"upstream error": &models.APIError{
			Status:  502,
			Type:    models.ErrTypeUpstream,
			Code:    "provider_error",
			Message: text,
		},
	}
}

// attemptLogBody records one failed attempt on a request the way the
// gateway's attempt hook finishes it (routing's outcome, status and error
// message), runs the request through the logging plugin and returns the
// bytes the flusher would post to the control plane, with the attempt's
// error_message as decoded from them.
func attemptLogBody(t *testing.T, failure error) ([]byte, string) {
	t.Helper()
	rc := newRC()
	rc.Privacy.ContentMode = models.ContentModeFull
	a := rc.AddAttempt(models.Attempt{
		Kind:      models.AttemptPrimary,
		Provider:  "p1",
		Model:     rc.Model,
		Outcome:   models.OutcomeError,
		StartedAt: time.Now(),
		InFlight:  true,
	})
	ctx := context.Background()
	outcome, class, origin := routing.AttemptResult(ctx, failure)
	status, msg := routing.AttemptStatus(failure), routing.AttemptErrorMessage(failure)
	if !rc.UpdateAttempt(a.AttemptID, func(a *models.Attempt) {
		a.InFlight = false
		a.Outcome, a.ErrorClass, a.ErrorOrigin = outcome, class, origin
		a.StatusCode, a.ErrorMessage = status, msg
		a.LatencyMs = 12
	}) {
		t.Fatal("attempt not recorded")
	}

	cfg := config.RequestLoggingConfig{Enabled: true, IncludeBodies: true}
	e := &TraceEmitter{ch: make(chan TraceRecord, 1), cfg: cfg}
	f := NewLogFlusher("http://127.0.0.1:1/never", "", time.Hour, 100)
	p := &Plugin{cfg: cfg, emitter: e, flusher: f}
	p.ProcessResponse(ctx, rc)
	records := f.take()
	if len(records) != 1 {
		t.Fatalf("queued records = %d, want one", len(records))
	}
	body, err := f.encodeLogs(records, nil)
	if err != nil {
		t.Fatal(err)
	}
	var batch struct {
		Logs []struct {
			Attempts []struct {
				ErrorMessage string `json:"error_message"`
			} `json:"attempts"`
		} `json:"logs"`
	}
	if err := json.Unmarshal(body, &batch); err != nil || len(batch.Logs) != 1 || len(batch.Logs[0].Attempts) != 1 {
		t.Fatalf("webhook payload = %s, error = %v", body, err)
	}
	return body, batch.Logs[0].Attempts[0].ErrorMessage
}

// A provider that cannot be reached, or whose error body echoes the URL it
// was called at, puts that URL in the attempt's error; a URL can carry a
// credential as a query key, a bearer-style query token, a user:password, a
// user-only token, or in a query that does not parse. The attempt's
// error_message is posted to the control plane in attempts[] of the request
// log, so the credential must not leave the gateway, while the host stays.
func TestRequestLogAttemptErrorMessageRedactsCredentials(t *testing.T) {
	forms := []struct {
		name, url, secret string
	}{
		{"query key", "https://provider.invalid/v1/chat?alt=sse&key=SYNTHQK0001", "SYNTHQK0001"},
		{"query access token", "https://provider.invalid/v1/chat?access_token=SYNTHAT0002", "SYNTHAT0002"},
		{"userinfo user and password", "https://svc-acct:SYNTHPW0003@provider.invalid/v1/chat", "SYNTHPW0003"},
		{"userinfo user-only token", "https://SYNTHUT0004@provider.invalid/v1/chat", "SYNTHUT0004"},
		{"bad percent escape", "https://provider.invalid/v1/chat?q=SYNTHBE0005%zz", "SYNTHBE0005"},
	}
	for _, form := range forms {
		text := `Post "` + form.url + `": dial tcp 10.0.0.1:443: connect: connection refused`
		for kind, failure := range attemptFailures(text) {
			t.Run(form.name+"/"+kind, func(t *testing.T) {
				body, msg := attemptLogBody(t, failure)
				if strings.Contains(string(body), form.secret) {
					t.Errorf("the request-log payload carries the credential %s: %s", form.secret, body)
				}
				if !strings.Contains(msg, attemptLeakHost) || !strings.Contains(msg, "connection refused") {
					t.Errorf("attempts[].error_message lost the host or the failure: %q", msg)
				}
			})
		}
	}
}

// An attempt error with no credential in it reaches attempts[].error_message
// exactly as the provider gave it.
func TestRequestLogAttemptErrorMessageKeepsPlainErrors(t *testing.T) {
	texts := map[string]string{
		"rate limit":           "provider error (HTTP 429): rate limit reached, retry in 30s",
		"url without userinfo": `Post "https://provider.invalid/v1/chat": EOF`,
	}
	for name, text := range texts {
		for kind, failure := range attemptFailures(text) {
			t.Run(name+"/"+kind, func(t *testing.T) {
				_, msg := attemptLogBody(t, failure)
				if msg != text {
					t.Errorf("attempts[].error_message = %q, want %q", msg, text)
				}
			})
		}
	}
}
