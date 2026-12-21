package models

import (
	"context"
	"strings"
	"testing"
	"time"
)

func TestRequestContextPool(t *testing.T) {
	// Acquire and release multiple times to test pool reuse.
	for i := 0; i < 100; i++ {
		rc := AcquireRequestContext()
		if rc == nil {
			t.Fatal("AcquireRequestContext returned nil")
		}
		if rc.StartTime.IsZero() {
			t.Error("StartTime should be set on acquire")
		}

		rc.RequestID = "test-id"
		rc.Model = "gpt-4o"
		rc.Metadata["key"] = "value"
		rc.Timings["test"] = time.Millisecond
		rc.AddError(ErrInternal("test"))

		rc.Release()
	}
}

func TestRequestContextReleaseClearsFields(t *testing.T) {
	rc := AcquireRequestContext()
	rc.RequestID = "test"
	rc.Model = "gpt-4o"
	rc.RequestedModel = "org-alias"
	rc.Metadata["key"] = "value"
	rc.Timings["test"] = time.Millisecond
	rc.AddError(ErrInternal("test"))
	rc.Flags.CacheHit = true

	rc.Release()

	// Get it back from the pool.
	rc2 := AcquireRequestContext()
	defer rc2.Release()

	if rc2.RequestID != "" {
		t.Errorf("RequestID should be empty, got %q", rc2.RequestID)
	}
	if rc2.Model != "" {
		t.Errorf("Model should be empty, got %q", rc2.Model)
	}
	if rc2.RequestedModel != "" {
		t.Errorf("RequestedModel should be empty, got %q", rc2.RequestedModel)
	}
	if len(rc2.Metadata) != 0 {
		t.Errorf("Metadata should be empty, got %v", rc2.Metadata)
	}
	if len(rc2.Timings) != 0 {
		t.Errorf("Timings should be empty, got %v", rc2.Timings)
	}
	if len(rc2.Errors) != 0 {
		t.Errorf("Errors should be empty, got %v", rc2.Errors)
	}
	if rc2.Flags.CacheHit {
		t.Error("Flags should be zeroed")
	}
}

func TestContextHelpers(t *testing.T) {
	ctx := context.Background()

	// RequestID
	ctx = WithRequestID(ctx, "req-123")
	if id := GetRequestID(ctx); id != "req-123" {
		t.Errorf("GetRequestID = %q, want %q", id, "req-123")
	}

	// RequestContext
	rc := AcquireRequestContext()
	defer rc.Release()
	rc.RequestID = "test"

	ctx = WithRequestContext(ctx, rc)
	got := GetRequestContext(ctx)
	if got == nil || got.RequestID != "test" {
		t.Error("GetRequestContext should return the stored context")
	}

	// Missing values return defaults.
	if id := GetRequestID(context.Background()); id != "" {
		t.Errorf("GetRequestID on empty ctx = %q, want empty", id)
	}
	if rc := GetRequestContext(context.Background()); rc != nil {
		t.Error("GetRequestContext on empty ctx should return nil")
	}
}

func TestRequestContextElapsed(t *testing.T) {
	rc := AcquireRequestContext()
	defer rc.Release()

	time.Sleep(5 * time.Millisecond)
	elapsed := rc.Elapsed()

	if elapsed < 5*time.Millisecond {
		t.Errorf("Elapsed = %v, want >= 5ms", elapsed)
	}
}

func TestContextLogSecretsAndRedactForContext(t *testing.T) {
	rcSecret := "org-rc-unshaped-secret-" + strings.Repeat("a", 16)
	bagSecret := "org-bag-unshaped-secret-" + strings.Repeat("b", 16)
	extraSecret := "org-extra-unshaped-secret-" + strings.Repeat("c", 16)

	rc := AcquireRequestContext()
	defer rc.Release()
	rc.AddLogSecrets(rcSecret)

	ctx := WithLogSecretBag(WithRequestContext(context.Background(), rc))
	AddContextLogSecrets(ctx, bagSecret)

	msg := "failed with " + rcSecret + " and " + bagSecret + " and " + extraSecret
	got := RedactForContext(ctx, msg, extraSecret)
	for name, secret := range map[string]string{
		"rc":    rcSecret,
		"bag":   bagSecret,
		"extra": extraSecret,
	} {
		if strings.Contains(got, secret) {
			t.Errorf("RedactForContext kept %s secret: %q", name, got)
		}
	}
	if !strings.Contains(got, "failed with") {
		t.Errorf("RedactForContext lost diagnosis: %q", got)
	}

	// Child WithLogSecrets must not mutate parent bag.
	parent := WithLogSecretBag(context.Background())
	child := WithLogSecrets(parent, bagSecret)
	if len(LogSecretsFromContext(parent)) != 0 {
		t.Error("child WithLogSecrets mutated parent bag")
	}
	if gotChild := RedactForContext(child, "err "+bagSecret); strings.Contains(gotChild, bagSecret) {
		t.Error("child WithLogSecrets did not redact secret")
	}
}

func TestRequestContextCloneCopiesLogSecrets(t *testing.T) {
	orgSecret := "org-clone-unshaped-secret-" + strings.Repeat("d", 16)
	rc := AcquireRequestContext()
	rc.AddLogSecrets(orgSecret)

	clone := rc.CloneRequest()
	rc.Release()

	if got := clone.RedactForLog("upstream rejected " + orgSecret); strings.Contains(got, orgSecret) {
		clone.Release()
		t.Fatalf("CloneRequest did not preserve log secrets across source Release(): %q", got)
	}
	clone.Release()

	reused := AcquireRequestContext()
	defer reused.Release()
	if len(reused.LogSecrets()) != 0 {
		t.Fatalf("Release did not clear cloned log secrets: %v", reused.LogSecrets())
	}
}
