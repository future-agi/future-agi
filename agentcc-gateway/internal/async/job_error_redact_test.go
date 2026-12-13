package async

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

// jobErrorRedactHost is the host every synthetic URL names: the diagnosis a
// redacted message must keep.
const jobErrorRedactHost = "provider.invalid"

// jobErrorRedactForms are transport failures whose URL carries a synthetic
// credential, one per URL shape a credential can take.
var jobErrorRedactForms = []struct {
	name, secret, text string
}{
	{"query key", "SYNTHQK0001", `Post "https://provider.invalid/v1/chat?alt=sse&key=SYNTHQK0001": dial tcp 10.0.0.1:443: connect: connection refused`},
	{"query access_token", "SYNTHAT0002", `Post "https://provider.invalid/v1/chat?access_token=SYNTHAT0002": dial tcp 10.0.0.1:443: connect: connection refused`},
	{"userinfo user and password", "SYNTHPW0003", `Post "https://svc-acct:SYNTHPW0003@provider.invalid/v1/chat": dial tcp 10.0.0.1:443: connect: connection refused`},
	{"userinfo token only", "SYNTHUT0004", `Post "https://SYNTHUT0004@provider.invalid/v1/chat": dial tcp 10.0.0.1:443: connect: connection refused`},
	{"query with bad escape", "SYNTHBE0005", `Post "https://provider.invalid/v1/chat?q=SYNTHBE0005%zz": dial tcp 10.0.0.1:443: connect: connection refused`},
}

// jobErrorRedactControls carry no credential and must come out unchanged.
var jobErrorRedactControls = []struct{ name, text string }{
	{"provider rate limit text", "provider error (HTTP 429): rate limit reached, retry in 30s"},
	{"url without credentials", `Post "https://provider.invalid/v1/chat": EOF`},
}

// runFailingJob submits a job whose executor fails with err and returns the
// finished job and its client-facing JSON (ToResponse, as GET
// /v1/async/{job_id} encodes it).
func runFailingJob(t *testing.T, err error) (*Job, string) {
	t.Helper()
	s := NewStore()
	w := NewWorker(s, WorkerConfig{MaxWorkers: 1})
	w.Start()
	t.Cleanup(w.Stop)

	if apiErr := w.Submit(newTestJob("job-redact", "org-a", func(context.Context) (*Execution, error) {
		return &Execution{Provider: "fixture"}, err
	})); apiErr != nil {
		t.Fatalf("submit: %v", apiErr)
	}
	job := waitDone(t, s, "job-redact")
	if job.Status != StatusFailed || job.Error == nil {
		t.Fatalf("status %s error %v, want failed with an error", job.Status, job.Error)
	}
	body, mErr := json.Marshal(job.ToResponse())
	if mErr != nil {
		t.Fatal(mErr)
	}
	return job, string(body)
}

// expectJobErrorRedacted fails if the job's error or its response JSON holds
// secret, or the error lost the host it failed to reach.
func expectJobErrorRedacted(t *testing.T, job *Job, body, secret string) {
	t.Helper()
	if strings.Contains(job.Error.Message, secret) {
		t.Errorf("job error message holds the credential %q: %s", secret, job.Error.Message)
	}
	if !strings.Contains(job.Error.Message, jobErrorRedactHost) {
		t.Errorf("job error message lost the host %q: %s", jobErrorRedactHost, job.Error.Message)
	}
	if strings.Contains(body, secret) {
		t.Errorf("job response JSON holds the credential %q: %s", secret, body)
	}
}

// A job whose executor fails with a plain (non-API) error is recorded by the
// worker as models.ErrInternal(err.Error()) (worker.go processJob). A
// transport failure's text names the URL it called, so a credential in that
// URL would reach the job's error and the job result a client reads.
func TestWorker_PlainJobErrorHoldsNoURLCredential(t *testing.T) {
	for _, tc := range jobErrorRedactForms {
		t.Run(tc.name, func(t *testing.T) {
			job, body := runFailingJob(t, errors.New(tc.text))
			expectJobErrorRedacted(t, job, body, tc.secret)
		})
	}
	for _, tc := range jobErrorRedactControls {
		t.Run("control "+tc.name, func(t *testing.T) {
			job, _ := runFailingJob(t, errors.New(tc.text))
			if job.Error.Message != tc.text {
				t.Errorf("job error message %q, want it unchanged: %q", job.Error.Message, tc.text)
			}
		})
	}
}

// A job whose executor fails with an *models.APIError is recorded as that
// error as-is (worker.go processJob). An APIError built as a struct literal,
// as a provider adapter builds one from a parsed error body, never passes
// through newAPIError's redaction, so a credential-bearing URL in its
// Message reaches the job's error and the job result a client reads.
func TestWorker_APIJobErrorHoldsNoURLCredential(t *testing.T) {
	literal := func(text string) *models.APIError {
		return &models.APIError{
			Status:  http.StatusBadGateway,
			Type:    models.ErrTypeUpstream,
			Code:    "provider_502",
			Message: text,
		}
	}
	for _, tc := range jobErrorRedactForms {
		t.Run(tc.name, func(t *testing.T) {
			job, body := runFailingJob(t, literal(tc.text))
			expectJobErrorRedacted(t, job, body, tc.secret)
		})
	}
	for _, tc := range jobErrorRedactControls {
		t.Run("control "+tc.name, func(t *testing.T) {
			job, _ := runFailingJob(t, literal(tc.text))
			if job.Error.Message != tc.text {
				t.Errorf("job error message %q, want it unchanged: %q", job.Error.Message, tc.text)
			}
		})
	}
}
