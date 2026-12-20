package server

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
	"go.opentelemetry.io/collector/pdata/ptrace"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

const decodeEchoCanary = "violet-canary-731"

// A refusal must actually have been logged. Check all captured records for
// the canary, not just the diagnostics on the expected line.
func checkDecodeDiagnostic(t *testing.T, logs, class string, offset int) {
	t.Helper()
	if strings.Contains(logs, decodeEchoCanary) {
		t.Fatal("request value in log")
	}
	for _, line := range strings.Split(strings.TrimSpace(logs), "\n") {
		var record map[string]any
		if json.Unmarshal([]byte(line), &record) != nil {
			t.Fatal("invalid log record")
		}
		if record["msg"] != "OTLP request refused" {
			continue
		}
		if record["error_class"] != class || record["byte_offset"] != float64(offset) {
			t.Fatal("missing or incorrect decode diagnostic")
		}
		for k := range record {
			switch k {
			case "time", "level", "msg", "error_class", "byte_offset":
			default:
				t.Fatal("unexpected field on decode diagnostic")
			}
		}
		return
	}
	t.Fatal("missing refusal log")
}

func TestHTTPDecodeDiagnostic(t *testing.T) {
	// The scanner sees the missing colon; invalid base64 is left to pdata.
	syntax := `{"` + decodeEchoCanary + `" 42}`
	badBytes := `{"resourceSpans":[{"resource":{"attributes":[{"key":"k","value":{"bytesValue":"!` + decodeEchoCanary + `"}}]}}]}`
	for _, tc := range []struct {
		class, ct string
		body      []byte
		offset    int
	}{
		{"json_scan", "application/json", []byte(syntax), strings.Index(syntax, "42")},
		{"json_decode", "application/json", []byte(badBytes), 10}, // jsoniter context-window offset
		{"protobuf_scan", "application/x-protobuf", append(pbField(2, []byte(decodeEchoCanary)), 0xff), -1},
		{"protobuf_decode", "application/x-protobuf", pbOneSpan(pbCat(pbField(5, []byte(decodeEchoCanary)), pbVarint(5, 1))), -1},
	} {
		t.Run(tc.class, func(t *testing.T) {
			s := directServer()
			var logs lockedBuffer
			s.log = slog.New(slog.NewJSONHandler(&logs, nil))
			rec := postBody(s, tc.ct, false, nil, tc.body)
			if rec.Code != http.StatusBadRequest || strings.Contains(rec.Body.String(), decodeEchoCanary) {
				t.Fatal("expected a bad request without the request value")
			}
			if code, msg := decodeStatus(t, rec); code != codes.InvalidArgument || msg != "could not decode OTLP request" {
				t.Fatal("unexpected OTLP status")
			}
			checkDecodeDiagnostic(t, logs.String(), tc.class, tc.offset)
		})
	}
}

func TestHTTPGzipBodyDiagnostic(t *testing.T) {
	s := directServer()
	var logs lockedBuffer
	s.log = slog.New(slog.NewJSONHandler(&logs, nil))
	rec := postBody(s, "application/json", true, nil, []byte(decodeEchoCanary))
	if rec.Code != http.StatusBadRequest || strings.Contains(rec.Body.String(), decodeEchoCanary) {
		t.Fatal("unexpected HTTP gzip refusal")
	}
	if code, msg := decodeStatus(t, rec); code != codes.InvalidArgument || msg != "could not read gzip request body" {
		t.Fatal("unexpected OTLP gzip status")
	}
	checkDecodeDiagnostic(t, logs.String(), "gzip_body", -1)
}

func TestGRPCDecodeDiagnostic(t *testing.T) {
	for _, tc := range []struct {
		class string
		body  []byte
	}{
		{"protobuf_scan", append(pbField(2, []byte(decodeEchoCanary)), 0xff)},
		{"decode", pbOneSpan(pbCat(pbField(5, []byte(decodeEchoCanary)), pbVarint(5, 1)))},
	} {
		t.Run(tc.class, func(t *testing.T) {
			var logs lockedBuffer
			_, conn, _ := startGRPCServer(t, Config{}, func(s *Server) {
				s.log = slog.New(slog.NewJSONHandler(&logs, nil))
			})
			st := status.Convert(exportRaw(conn, context.Background(), tc.body))
			if st.Code() != codes.InvalidArgument || st.Message() != "could not decode OTLP request" {
				t.Fatal("unexpected gRPC status")
			}
			checkDecodeDiagnostic(t, logs.String(), tc.class, -1)
		})
	}
}

// Only Context and ReadMessageHeader should be needed to refuse these messages.
// Leave the other stream methods unimplemented to catch an unexpected read.
type diagnosticServerStream struct {
	grpc.ServerStream
	ctx context.Context
}

func (s diagnosticServerStream) Context() context.Context { return s.ctx }

type diagnosticTransportStream struct {
	grpc.ServerTransportStream
	transportMsgReader
	flag byte
	err  error
}

func (s diagnosticTransportStream) ReadMessageHeader(header []byte) error {
	header[0] = s.flag
	return s.err
}

func TestGRPCMessageHeaderDiagnostic(t *testing.T) {
	for _, tc := range []struct {
		name, class string
		flag        byte
		err         error
	}{
		{"compressed flag", "compressed_without_encoding", 1, nil},
		{"missing header", "incomplete_message", 0, io.EOF},
		{"partial header", "incomplete_message", 0, io.ErrUnexpectedEOF},
	} {
		t.Run(tc.name, func(t *testing.T) {
			s := directServer()
			var logs lockedBuffer
			s.log = slog.New(slog.NewJSONHandler(&logs, nil))
			tr := diagnosticTransportStream{flag: tc.flag, err: tc.err}
			ctx := grpc.NewContextWithServerTransportStream(context.Background(), tr)
			_, _, err := s.recvGRPCMessage(ctx, diagnosticServerStream{ctx: ctx})
			st := status.Convert(err)
			if st.Code() != codes.InvalidArgument || st.Message() != "could not decode OTLP request" {
				t.Fatal("unexpected gRPC framing status")
			}
			checkDecodeDiagnostic(t, logs.String(), tc.class, -1)
		})
	}
}

func TestPreparedShapeDiagnostic(t *testing.T) {
	// A real limit carries only the fixed admission explanation, even though
	// the attribute responsible for it is still present in the prepared data.
	td := ptrace.NewTraces()
	td.ResourceSpans().AppendEmpty().Resource().Attributes().PutStr("large", strings.Repeat("x", maxResourceAttrBytes)+decodeEchoCanary)
	limit := directServer().pricePreparedExport(context.Background(), td, nil)

	// Well-formed pdata cannot express an unsupported value type. Check the
	// real preparation limit and the malformed-error boundary on both transports.
	for _, tc := range []struct {
		name string
		rej  *rejection
		http int
		msg  string
	}{
		{"resource limit", limit, http.StatusRequestEntityTooLarge, "prepared request: " + errResourceTooLarge.msg},
		{"malformed", scanRejection(errMalformed("invalid value: %s", decodeEchoCanary), "prepared_shape", -1), http.StatusBadRequest, "could not decode OTLP request"},
		{"unknown error", scanRejection(errors.New(decodeEchoCanary), "prepared_shape", -1), http.StatusBadRequest, "could not decode OTLP request"},
	} {
		for _, transport := range []string{"http", "grpc"} {
			t.Run(tc.name+"/"+transport, func(t *testing.T) {
				if tc.rej == nil {
					t.Fatal("expected a prepared shape refusal")
				}
				s := directServer()
				var logs lockedBuffer
				s.log = slog.New(slog.NewJSONHandler(&logs, nil))
				if transport == "grpc" {
					st := status.Convert(s.rejectGRPC(tc.rej))
					if st.Code() != codes.InvalidArgument || st.Message() != tc.msg {
						t.Fatal("unexpected gRPC shape refusal")
					}
				} else {
					rec := httptest.NewRecorder()
					s.rejectHTTP(rec, "application/json", tc.rej)
					if rec.Code != tc.http || strings.Contains(rec.Body.String(), decodeEchoCanary) {
						t.Fatal("unexpected HTTP shape refusal")
					}
					if code, msg := decodeStatus(t, rec); code != codes.InvalidArgument || msg != tc.msg {
						t.Fatal("unexpected OTLP shape status")
					}
				}
				checkDecodeDiagnostic(t, logs.String(), "prepared_shape", -1)
			})
		}
	}
}

// Use the real gate's failure reporting, without running a topology probe.
type openDiagnosticGate struct{ *trajectory.Gate }

func (openDiagnosticGate) Open() bool { return true }

func TestTrajectoryBreakerReason(t *testing.T) {
	for _, tc := range []struct {
		err    error
		reason string
	}{
		{gateWriteError(context.Canceled), "context_ended"},
		{gateWriteError(errors.New(decodeEchoCanary)), "not_inserted"},
		{errors.New(decodeEchoCanary), "items_insert_failed"},
	} {
		var logs lockedBuffer
		gate := trajectory.NewGate(trajectory.GateConfig{Log: slog.New(slog.NewJSONHandler(&logs, nil))})
		gate.ReportItemsFailure(tc.err)
		out := logs.String()
		if strings.Contains(out, decodeEchoCanary) {
			t.Fatal("unexpected error text in gate event")
		}
		lines := logEvents(t, out, "trajectory_breaker_open")
		if len(lines) != 1 || lines[0]["reason"] != tc.reason {
			t.Errorf("missing gate reason %s", tc.reason)
		}
	}
}

func TestTrajectoryWriteDiagnostics(t *testing.T) {
	for _, target := range []string{"items", "spans"} {
		t.Run(target, func(t *testing.T) {
			ch := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				q := r.URL.Query()
				if (target == "items" && strings.Contains(q.Get("query"), "INTO trajectory_items")) ||
					(target == "spans" && q.Get("input_format_skip_unknown_fields") == "0") {
					http.Error(w, "Code: 117. DB::Exception: Unknown field: "+decodeEchoCanary, http.StatusBadRequest)
				}
			}))
			defer ch.Close()
			writer := newSpanTestWriter(t, ch.URL, t.TempDir()+"/dl.jsonl")
			defer writer.Close()
			var logs lockedBuffer
			log := slog.New(slog.NewJSONHandler(&logs, nil))
			writer.SetLogger(log)
			gate := openDiagnosticGate{trajectory.NewGate(trajectory.GateConfig{Log: log})}
			s := New(Config{}, writer, nil, nil, nil, WithLogger(log), WithTrajectoryGate(gate))
			row := map[string]any{"id": "span"}
			batch := trajectory.NewBatch()
			batch.AddFallback(trajectory.SpanFallback{Row: row})
			if target == "items" {
				batch.AddItem(trajectory.Item{ProjectID: "p", ScopeID: "s", ItemHash: "h"})
			}
			s.enqueueParcels(parcel{rows: []map[string]any{row}, traj: batch})
			s.drainNow(context.Background())
			out := logs.String()
			if strings.Contains(out, decodeEchoCanary) {
				t.Fatal("database response text in logs")
			}
			event, reason := "trajectory_dedup_gate_closed", "spans_schema_error"
			if target == "items" {
				lines := logEvents(t, out, "trajectory_items_fallback_inline")
				if len(lines) != 1 || lines[0]["err"] != "clickhouse_error [status 400 code 117]" {
					t.Error("missing classified diagnostic for inline fallback")
				}
				event, reason = "trajectory_breaker_open", "clickhouse_error"
			}
			lines := logEvents(t, out, event)
			if len(lines) != 1 || lines[0]["reason"] != reason {
				t.Fatalf("missing gate reason for %s", event)
			}
			if _, ok := lines[0]["err"]; ok {
				t.Errorf("unexpected error field on %s", event)
			}
		})
	}
}
