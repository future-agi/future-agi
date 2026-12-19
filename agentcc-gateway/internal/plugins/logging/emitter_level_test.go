package logging

import (
	"context"
	"log/slog"
	"sync"
	"testing"
	"time"
)

type capturedLogRecord struct {
	Level   slog.Level
	Message string
	Attrs   map[string]any
}

type captureHandler struct {
	mu      sync.Mutex
	records []capturedLogRecord
}

func (h *captureHandler) Enabled(_ context.Context, _ slog.Level) bool { return true }

func (h *captureHandler) Handle(_ context.Context, r slog.Record) error {
	attrs := make(map[string]any, r.NumAttrs())
	r.Attrs(func(a slog.Attr) bool {
		attrs[a.Key] = a.Value.Any()
		return true
	})
	h.mu.Lock()
	h.records = append(h.records, capturedLogRecord{
		Level:   r.Level,
		Message: r.Message,
		Attrs:   attrs,
	})
	h.mu.Unlock()
	return nil
}

func (h *captureHandler) WithAttrs(_ []slog.Attr) slog.Handler { return h }
func (h *captureHandler) WithGroup(_ string) slog.Handler      { return h }

func TestEmitToLogLevelByOutcome(t *testing.T) {
	tests := []struct {
		name      string
		rec       TraceRecord
		wantLevel slog.Level
	}{
		{
			name: "200 ok logs at INFO",
			rec: TraceRecord{
				RequestID:  "req-200",
				TraceID:    "trace-200",
				Timestamp:  time.Unix(1700000000, 0).UTC(),
				StatusCode: 200,
			},
			wantLevel: slog.LevelInfo,
		},
		{
			name: "304 redirect logs at INFO",
			rec: TraceRecord{
				RequestID:  "req-304",
				TraceID:    "trace-304",
				Timestamp:  time.Unix(1700000000, 0).UTC(),
				StatusCode: 304,
			},
			wantLevel: slog.LevelInfo,
		},
		{
			name: "403 forbidden logs at WARN",
			rec: TraceRecord{
				RequestID:  "req-403",
				TraceID:    "trace-403",
				Timestamp:  time.Unix(1700000000, 0).UTC(),
				StatusCode: 403,
				ErrorCode:  "forbidden",
			},
			wantLevel: slog.LevelWarn,
		},
		{
			name: "429 budget or rate limit logs at WARN",
			rec: TraceRecord{
				RequestID:     "req-429",
				TraceID:       "trace-429",
				Timestamp:     time.Unix(1700000000, 0).UTC(),
				StatusCode:    429,
				ErrorCode:     "budget_exceeded",
				ErrorCategory: "budget",
			},
			wantLevel: slog.LevelWarn,
		},
		{
			name: "500 internal error logs at ERROR",
			rec: TraceRecord{
				RequestID:     "req-500",
				TraceID:       "trace-500",
				Timestamp:     time.Unix(1700000000, 0).UTC(),
				StatusCode:    500,
				ErrorCode:     "internal_error",
				ErrorCategory: "provider",
			},
			wantLevel: slog.LevelError,
		},
		{
			name: "502 bad gateway logs at ERROR",
			rec: TraceRecord{
				RequestID:     "req-502",
				TraceID:       "trace-502",
				Timestamp:     time.Unix(1700000000, 0).UTC(),
				StatusCode:    502,
				ErrorCode:     "upstream_error",
				ErrorCategory: "provider",
			},
			wantLevel: slog.LevelError,
		},
		{
			name: "timeout with 408 status logs at ERROR",
			rec: TraceRecord{
				RequestID:  "req-timeout-408",
				TraceID:    "trace-timeout-408",
				Timestamp:  time.Unix(1700000000, 0).UTC(),
				StatusCode: 408,
				Timeout:    true,
				ErrorCode:  "timeout",
			},
			wantLevel: slog.LevelError,
		},
		{
			name: "upstream connection error without HTTP status logs at ERROR",
			rec: TraceRecord{
				RequestID:     "req-conn-err",
				TraceID:       "trace-conn-err",
				Timestamp:     time.Unix(1700000000, 0).UTC(),
				StatusCode:    0,
				ErrorCode:     "upstream_connection_error",
				ErrorCategory: "provider",
				ErrorMessage:  "dial tcp: connection refused",
			},
			wantLevel: slog.LevelError,
		},
	}

	orig := slog.Default()
	t.Cleanup(func() { slog.SetDefault(orig) })

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			h := &captureHandler{}
			slog.SetDefault(slog.New(h))

			emitToLog(tc.rec)

			if len(h.records) != 1 {
				t.Fatalf("expected 1 log record, got %d", len(h.records))
			}
			got := h.records[0]
			if got.Level != tc.wantLevel {
				t.Errorf("level = %v, want %v", got.Level, tc.wantLevel)
			}
			if got.Message != "request.trace" {
				t.Errorf("message = %q, want %q", got.Message, "request.trace")
			}
			if got.Attrs["status_code"] != int64(tc.rec.StatusCode) {
				t.Errorf("status_code attr = %v, want %d", got.Attrs["status_code"], tc.rec.StatusCode)
			}
			if tc.rec.ErrorCode != "" && got.Attrs["error_code"] != tc.rec.ErrorCode {
				t.Errorf("error_code attr = %v, want %q", got.Attrs["error_code"], tc.rec.ErrorCode)
			}
			if tc.rec.ErrorCategory != "" && got.Attrs["error_category"] != tc.rec.ErrorCategory {
				t.Errorf("error_category attr = %v, want %q", got.Attrs["error_category"], tc.rec.ErrorCategory)
			}
		})
	}
}
