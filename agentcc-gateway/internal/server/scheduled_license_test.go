package server

import (
	"context"
	"crypto/rand"
	"crypto/rsa"
	"crypto/x509"
	"encoding/pem"
	"errors"
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/middleware"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/pipeline"
	"github.com/futureagi/agentcc-gateway/internal/scheduled"
)

func TestScheduledSubmitRefusesManagedServiceToken(t *testing.T) {
	private, err := rsa.GenerateKey(rand.Reader, 2048)
	if err != nil {
		t.Fatal(err)
	}
	der, err := x509.MarshalPKIXPublicKey(&private.PublicKey)
	if err != nil {
		t.Fatal(err)
	}
	pub := pem.EncodeToMemory(&pem.Block{Type: "PUBLIC KEY", Bytes: der})
	token := signLicenceToken(t, private, []string{"turing"}, []string{"turing_small"})

	// A licence-authorized context, as the licence middleware leaves it. The
	// middleware admits only a chat completion for a licensed model, so the
	// context comes from such a request and is then used for the submission.
	var licensed context.Context
	admit := httptest.NewRecorder()
	middleware.LicenseAuth(config.LicenseAuthConfig{Enabled: true, PublicKey: string(pub)}, nil)(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		licensed = r.Context()
	})).ServeHTTP(admit, func() *http.Request {
		r := httptest.NewRequest(http.MethodPost, "/v1/chat/completions", strings.NewReader(`{"model":"turing_small"}`))
		r.Header.Set("Content-Type", "application/json")
		r.Header.Set("Authorization", "Bearer "+token)
		return r
	}())
	if licensed == nil || !middleware.IsLicenseAuthorized(licensed) {
		t.Fatalf("could not obtain a licence-authorized context (status %d)", admit.Code)
	}

	// A job the executor would run if no authentication were configured.
	localJob := func() *scheduled.ScheduledJob {
		return &scheduled.ScheduledJob{
			Principal: "local",
			Request:   []byte(`{"model":"gpt-4o","messages":[{"role":"user","content":"test"}]}`),
			ClientIP:  scheduledAddress,
		}
	}

	// With key auth on, or with key auth off and licence auth on (the
	// licence-only gateway), the executor refuses that job before any call.
	for _, keyAuth := range []bool{true, false} {
		t.Run(fmt.Sprintf("key-auth=%t", keyAuth), func(t *testing.T) {
			f := newScheduledExecutionFixture(t, func(cfg *config.Config) {
				cfg.Auth.Enabled = keyAuth
				if !keyAuth {
					cfg.LicenseAuth = config.LicenseAuthConfig{Enabled: true, PublicKey: string(pub)}
				}
			})
			if !keyAuth && !f.srv.handlers.asyncKeyRequired {
				t.Fatal("the fixture is not a licence-only gateway; the test would prove nothing")
			}
			// Call the handler itself: the request must reach it and be refused there.
			r := httptest.NewRequest(http.MethodPost, "/v1/scheduled", strings.NewReader(`{"delay":"1h","request":{"model":"turing_small","messages":[{"role":"user","content":"test"}]}}`)).WithContext(licensed)
			r.Header.Set("Content-Type", "application/json")
			r.Header.Set("Authorization", "Bearer "+token)
			w := httptest.NewRecorder()
			f.srv.handlers.SubmitScheduled(w, r)
			if w.Code != http.StatusUnauthorized || storedScheduledJobs(t, f) != 0 {
				t.Fatalf("license-only submission: status %d, want 401 and no stored job", w.Code)
			}
			if _, err := f.srv.executeScheduled(localJob()); err != scheduled.ErrNotAuthorized || f.calls.Load() != 0 {
				t.Fatal("executor accepted local authority with authentication configured")
			}
		})
	}

	// Control: with neither key nor licence auth, the same job runs, so the
	// refusals above are the authentication modes' and not the job's.
	open := newScheduledExecutionFixture(t, func(cfg *config.Config) { cfg.Auth.Enabled = false })
	if _, err := open.srv.executeScheduled(localJob()); err != nil || open.calls.Load() != 1 {
		t.Fatalf("local job with no authentication: %v, upstream calls %d; want completion with one call", err, open.calls.Load())
	}

	// Through the router with the licence middleware on, the token is refused
	// before the handler, and no job is stored.
	f := newScheduledExecutionFixture(t, func(cfg *config.Config) {
		cfg.LicenseAuth = config.LicenseAuthConfig{Enabled: true, PublicKey: string(pub)}
	})
	w := f.request(http.MethodPost, "/v1/scheduled", token, `{"delay":"1h","request":{"model":"turing_small","messages":[{"role":"user","content":"test"}]}}`)
	if w.Code != http.StatusForbidden {
		t.Fatalf("licence token on the router: status %d, want 403", w.Code)
	}
	if n := storedScheduledJobs(t, f); n != 0 {
		t.Fatalf("licence token on the router stored %d jobs", n)
	}
}

// storedScheduledJobs counts the pending jobs of every organization, so a job
// stored under an unexpected one is not missed.
func storedScheduledJobs(t *testing.T, f *scheduledExecutionFixture) int {
	t.Helper()
	pending, err := f.srv.handlers.scheduledStore.GetDueJobs(time.Now().Add(24*time.Hour), 0)
	if err != nil {
		t.Fatal(err)
	}
	return len(pending)
}

// scheduledStopPlugin ends the request in the pipeline: with a panic, or with
// the given refusal.
type scheduledStopPlugin struct {
	panics bool
	refuse *models.APIError
}

func (*scheduledStopPlugin) Name() string  { return "scheduled-stop" }
func (*scheduledStopPlugin) Priority() int { return 1001 }
func (p *scheduledStopPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	if p.panics {
		panic("synthetic handler panic")
	}
	return pipeline.ResultError(p.refuse)
}
func (*scheduledStopPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

func scheduledCreatorJob(f *scheduledExecutionFixture) *scheduled.ScheduledJob {
	k := f.srv.keyStore.Lookup(scheduledCreator)
	return &scheduled.ScheduledJob{
		Principal: storedJobPrincipal(k.ID, k.Metadata["org_id"]),
		Submitter: k.ScheduledIdentity(),
		Request:   []byte(`{"model":"gpt-4o","messages":[{"role":"user","content":"test"}]}`),
		ClientIP:  scheduledAddress,
	}
}

// A panic while replaying a scheduled run must not crash the gateway: before
// any provider call it is a retryable error, neither "not authorized", nor
// "refused by policy", nor an unknown outcome.
func TestScheduledReplayPanicBecomesARetryableError(t *testing.T) {
	f := newScheduledExecutionFixture(t, nil, &scheduledStopPlugin{panics: true})
	_, err := f.srv.executeScheduled(scheduledCreatorJob(f))
	if err == nil {
		t.Fatal("a panicking replay reported success")
	}
	if errors.Is(err, scheduled.ErrNotAuthorized) || errors.Is(err, scheduled.ErrRefusedByPolicy) || errors.Is(err, scheduled.ErrOutcomeUnknown) {
		t.Fatalf("a panic before dispatch was recorded as terminal: %v", err)
	}
	if strings.Contains(err.Error(), "synthetic handler panic") {
		t.Fatal("the panic value reached the error")
	}
	if n := f.calls.Load(); n != 0 {
		t.Fatalf("upstream calls %d; the panic must come before the call", n)
	}
}

// scheduledPanicOncePlugin panics in the pipeline, before any provider call,
// on the first request only.
type scheduledPanicOncePlugin struct{ panicked atomic.Bool }

func (*scheduledPanicOncePlugin) Name() string  { return "scheduled-panic-once" }
func (*scheduledPanicOncePlugin) Priority() int { return 1001 }
func (p *scheduledPanicOncePlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	if p.panicked.CompareAndSwap(false, true) {
		panic("synthetic handler panic")
	}
	return pipeline.ResultContinue()
}
func (*scheduledPanicOncePlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}

// End to end through the scheduler: a replay that panics before any provider
// call on its first attempt is retried, and the job completes on its second
// attempt with exactly one provider call.
func TestScheduledPanicBeforeDispatchIsRetriedByTheScheduler(t *testing.T) {
	f := newScheduledExecutionFixture(t, nil, &scheduledPanicOncePlugin{})
	id := f.submit(t, scheduledCreator, time.Second)
	f.wait(t)
	job, err := f.srv.handlers.scheduledStore.Get(id)
	if err != nil {
		t.Fatal(err)
	}
	if job.Status != scheduled.StatusCompleted || job.Attempts != 2 || job.Response == nil {
		t.Fatalf("job after a panic before dispatch: status %q, error %q, attempts %d; want completion on the second attempt", job.Status, job.Error, job.Attempts)
	}
	if n := f.calls.Load(); n != 1 {
		t.Fatalf("upstream calls %d, want exactly 1", n)
	}
}

// scheduledResponsePanicPlugin panics after the provider has answered.
type scheduledResponsePanicPlugin struct{}

func (*scheduledResponsePanicPlugin) Name() string  { return "scheduled-response-panic" }
func (*scheduledResponsePanicPlugin) Priority() int { return 1001 }
func (*scheduledResponsePanicPlugin) ProcessRequest(context.Context, *models.RequestContext) pipeline.PluginResult {
	return pipeline.ResultContinue()
}
func (*scheduledResponsePanicPlugin) ProcessResponse(context.Context, *models.RequestContext) pipeline.PluginResult {
	panic("synthetic response panic")
}

// A panic after the provider call is terminal: the call may have completed
// upstream, so repeating it could run it twice.
func TestScheduledReplayPanicAfterDispatchIsTerminal(t *testing.T) {
	f := newScheduledExecutionFixture(t, nil, &scheduledResponsePanicPlugin{})
	_, err := f.srv.executeScheduled(scheduledCreatorJob(f))
	if !errors.Is(err, scheduled.ErrOutcomeUnknown) {
		t.Fatalf("a panic after the provider call: %v, want a terminal unknown outcome", err)
	}
	if f.calls.Load() != 1 {
		t.Fatalf("upstream calls %d, want 1: the panic must come after the call", f.calls.Load())
	}
	if strings.Contains(err.Error(), "synthetic response panic") {
		t.Fatal("the panic value reached the error")
	}
}

// End to end through the scheduler: a panic after the provider call ends the
// job as an unknown outcome on its first attempt, with exactly one upstream
// call. Attempts remain, but the scheduler does not retry it.
func TestScheduledPanicAfterDispatchIsNotRetriedByTheScheduler(t *testing.T) {
	f := newScheduledExecutionFixture(t, nil, &scheduledResponsePanicPlugin{})
	id := f.submit(t, scheduledCreator, time.Second)
	f.wait(t)
	job, err := f.srv.handlers.scheduledStore.Get(id)
	if err != nil {
		t.Fatal(err)
	}
	if job.MaxAttempts < 2 {
		t.Fatalf("max attempts %d leaves no room for a retry; the test would prove nothing", job.MaxAttempts)
	}
	if job.Status != scheduled.StatusFailed || job.Error != scheduled.ErrOutcomeUnknown.Error() || job.Attempts != 1 || job.Response != nil {
		t.Fatalf("job after a panic past dispatch: status %q, error %q, attempts %d; want failed, unknown outcome, 1 attempt", job.Status, job.Error, job.Attempts)
	}
	if n := f.calls.Load(); n != 1 {
		t.Fatalf("upstream calls %d, want exactly 1", n)
	}
}

// "Not authorized" is only the gateway's own key and identity refusal. Other
// refusals (a guardrail block, a vendor's 401) are "refused by policy"; both
// are terminal.
func TestScheduledRefusalsAreClassified(t *testing.T) {
	for name, tc := range map[string]struct {
		refuse *models.APIError
		want   error
	}{
		"guardrail block": {&models.APIError{Status: http.StatusForbidden, Type: models.ErrTypeGuardrail, Code: "guardrail_blocked", Message: "blocked"}, scheduled.ErrRefusedByPolicy},
		"other 403":       {models.ErrForbidden("Blocked by a content rule"), scheduled.ErrRefusedByPolicy},
		"upstream 401":    {&models.APIError{Status: http.StatusUnauthorized, Type: models.ErrTypeUpstream, Code: "provider_401", Message: "bad provider key", UpstreamStatus: http.StatusUnauthorized}, scheduled.ErrRefusedByPolicy},
		"key refusal":     {models.ErrUnauthorized("API key has been revoked"), scheduled.ErrNotAuthorized},
		"key model scope": {models.ErrForbidden("API key does not have access to model: gpt-4o"), scheduled.ErrNotAuthorized},
	} {
		t.Run(name, func(t *testing.T) {
			f := newScheduledExecutionFixture(t, nil, &scheduledStopPlugin{refuse: tc.refuse})
			_, err := f.srv.executeScheduled(scheduledCreatorJob(f))
			if !errors.Is(err, tc.want) {
				t.Fatalf("got %v, want %v", err, tc.want)
			}
		})
	}
}

// A vendor's 401 through the real adapter. The anthropic adapter maps an
// authentication_error onto the gateway's own authentication error type and
// records no upstream status, the same shape as the gateway's refusal of a
// key. The job is still refused by policy, not recorded as a refusal of its
// own key, on its first attempt, after its one call to the vendor.
func TestScheduledVendorAuthenticationErrorIsRefusedByPolicy(t *testing.T) {
	var calls atomic.Int32
	up := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Method != http.MethodPost {
			fmt.Fprint(w, `{"data":[]}`)
			return
		}
		calls.Add(1)
		w.Header().Set("Content-Type", "application/json")
		w.WriteHeader(http.StatusUnauthorized)
		fmt.Fprint(w, `{"type":"error","error":{"type":"authentication_error","message":"invalid x-api-key"}}`)
	}))
	t.Cleanup(up.Close)
	f := newScheduledExecutionFixture(t, func(cfg *config.Config) {
		cfg.Providers["sched-vendor"] = config.ProviderConfig{APIFormat: "anthropic", APIKey: "fixture-operator-sched-vendor", BaseURL: up.URL, Models: []string{"vendor-model"}}
	})
	scheduledInternalKey(t, f, nil)
	id := submitScheduledModel(t, f, scheduledPeer, "vendor-model")
	f.wait(t)
	job, err := f.srv.handlers.scheduledStore.Get(id)
	if err != nil {
		t.Fatal(err)
	}
	if job.MaxAttempts < 2 {
		t.Fatalf("max attempts %d leaves no room for a retry; the test would prove nothing", job.MaxAttempts)
	}
	if job.Status != scheduled.StatusFailed || job.Error != scheduled.ErrRefusedByPolicy.Error() || job.Attempts != 1 || job.Response != nil {
		t.Fatalf("status %q, error %q, attempts %d; want failed, refused by policy, 1 attempt", job.Status, job.Error, job.Attempts)
	}
	if n := calls.Load(); n != 1 {
		t.Fatalf("vendor calls %d, want 1", n)
	}
	if n := f.calls.Load(); n != 0 {
		t.Fatalf("other upstream calls %d, want none", n)
	}
}

func TestScheduledLocalExecutionRequiresLocalOwner(t *testing.T) {
	f := newScheduledExecutionFixture(t, func(cfg *config.Config) { cfg.Auth.Enabled = false })
	if _, err := f.srv.executeScheduled(&scheduled.ScheduledJob{}); err != scheduled.ErrNotAuthorized {
		t.Fatal("unowned job acquired local authority")
	}
	id := f.submit(t, "", time.Second)
	f.wait(t)
	job, err := f.srv.handlers.scheduledStore.GetForPrincipal(id, "local")
	if err != nil || job.Status != scheduled.StatusCompleted || f.calls.Load() != 1 {
		t.Fatal("explicit local owner could not complete a request")
	}
	select {
	case seen := <-f.observer.seen:
		if seen.keyID != "" || seen.orgID != "" || seen.hasAuthorization || seen.ip != scheduledAddress {
			t.Error("local execution acquired a key or lost the caller address")
		}
	default:
		t.Fatal("local request did not run through the pipeline")
	}
}
