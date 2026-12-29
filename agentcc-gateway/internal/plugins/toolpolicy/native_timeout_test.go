package toolpolicy

import (
	"context"
	"net/http"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/config"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/toolview"
)

type expiringNativeView struct {
	*toolview.NativeRequest
	cancel func()
}

func (v *expiringNativeView) ToolSnapshot(ctx context.Context) (toolview.Snapshot, error) {
	v.cancel()
	return toolview.Snapshot{}, ctx.Err()
}

func (v *expiringNativeView) ApplyToolFilter(ctx context.Context, _ toolview.Snapshot, _ []toolview.ToolID) error {
	return ctx.Err()
}

func TestPrepareNativeEndedContextReturnsTimeoutOrShutdown(t *testing.T) {
	for _, tc := range []struct {
		name        string
		cause       error
		wantStatus  int
		wantCode    string
		wantTimeout bool
	}{
		{
			name:        "deadline exceeded",
			cause:       context.DeadlineExceeded,
			wantStatus:  http.StatusRequestTimeout,
			wantCode:    "request_timeout",
			wantTimeout: true,
		},
		{
			name:        "client canceled",
			cause:       nil,
			wantStatus:  http.StatusRequestTimeout,
			wantCode:    "request_timeout",
			wantTimeout: true,
		},
		{
			name:        "server shutdown",
			cause:       models.ErrServerShutdown,
			wantStatus:  http.StatusServiceUnavailable,
			wantCode:    "server_shutdown",
			wantTimeout: false,
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := New(config.ToolPolicyConfig{Enabled: true}, nil)
			rc := models.AcquireRequestContext()
			defer rc.Release()
			rc.Request = nil
			rc.PassThrough = toolview.Responses([]byte(`{"tools":[]}`))

			ctx, cancel := context.WithCancelCause(context.Background())
			cancel(tc.cause)

			err := p.PrepareNative(ctx, rc)
			if err == nil {
				t.Fatal("expected error for ended context, got nil")
			}
			if err.Status != tc.wantStatus || err.Code != tc.wantCode {
				t.Fatalf("PrepareNative() = (%d, %q), want (%d, %q)", err.Status, err.Code, tc.wantStatus, tc.wantCode)
			}
			if rc.Flags.Timeout != tc.wantTimeout {
				t.Fatalf("rc.Flags.Timeout = %t, want %t", rc.Flags.Timeout, tc.wantTimeout)
			}
		})
	}
}

func TestPrepareNativeNilRequestContextStillReturnsPolicyError(t *testing.T) {
	p := New(config.ToolPolicyConfig{Enabled: true}, nil)
	err := p.PrepareNative(context.Background(), nil)
	if err == nil || err.Status != http.StatusBadRequest || err.Code != "native_tool_policy_unavailable" {
		t.Fatalf("PrepareNative(nil rc) = %+v, want 400 native_tool_policy_unavailable", err)
	}
}

func TestProcessRequestNativeDeadlineExceededReturns408(t *testing.T) {
	p := New(config.ToolPolicyConfig{Enabled: true}, nil)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Request = nil
	rc.PassThrough = toolview.Responses([]byte(`{"tools":[]}`))

	ctx, cancel := context.WithCancelCause(context.Background())
	cancel(context.DeadlineExceeded)

	res := p.ProcessRequest(ctx, rc)
	if res.Error == nil || res.Error.Status != http.StatusRequestTimeout || res.Error.Code != "request_timeout" {
		t.Fatalf("ProcessRequest() error = %+v, want 408 request_timeout", res.Error)
	}
	if !rc.Flags.Timeout {
		t.Fatal("expected rc.Flags.Timeout = true")
	}
}

func TestPrepareNativeContextExpiringDuringSnapshotReturns408(t *testing.T) {
	p := New(config.ToolPolicyConfig{Enabled: true}, nil)
	rc := models.AcquireRequestContext()
	defer rc.Release()
	rc.Request = nil

	ctx, cancel := context.WithCancelCause(context.Background())
	rc.PassThrough = &expiringNativeView{
		NativeRequest: toolview.Responses([]byte(`{"tools":[]}`)),
		cancel:        func() { cancel(context.DeadlineExceeded) },
	}

	err := p.PrepareNative(ctx, rc)
	if err == nil || err.Status != http.StatusRequestTimeout || err.Code != "request_timeout" {
		t.Fatalf("PrepareNative() = %+v, want 408 request_timeout", err)
	}
	if !rc.Flags.Timeout {
		t.Fatal("expected rc.Flags.Timeout = true")
	}
}
