package server

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/piiscrub"
	"github.com/future-agi/future-agi/fi-collector/pkg/piiscrub/recognize"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
	"go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// piiSecret matches the in-repo API key recognizer, so the expected token
// does not depend on any Presidio built-in.
const piiSecret = "sk-live-abcdefghij0123456789XY"

const (
	piiOnProject      = "aaaaaaaa-0000-4000-8000-000000000001"
	piiOffProject     = "aaaaaaaa-0000-4000-8000-000000000002"
	piiUnknownProject = "aaaaaaaa-0000-4000-8000-000000000003"
)

func piiText() string { return "use key " + piiSecret + " now" }

// piiTestResolver is a Resolver and a PII settings reader: pii-on has
// redaction on, pii-off has it off, and pii-unknown has no setting.
type piiTestResolver struct {
	readErr atomic.Bool
	reads   atomic.Int64
}

func (r *piiTestResolver) ValidateKey(_ context.Context, key, secret string) (*auth.ResolveResult, error) {
	if key != "k" || secret != "s" {
		return nil, nil
	}
	return &auth.ResolveResult{OrgID: calOrg, WorkspaceID: calWS, Projects: map[string]string{}}, nil
}

func (r *piiTestResolver) ResolveProjects(context.Context, string, string, []string) (map[string]string, error) {
	return nil, nil
}

func (r *piiTestResolver) GetOrCreateProject(_ context.Context, _, _, name, _ string) (string, error) {
	switch name {
	case "pii-on":
		return piiOnProject, nil
	case "pii-off":
		return piiOffProject, nil
	case "pii-unknown":
		return piiUnknownProject, nil
	}
	return "", errors.New("unexpected test project name")
}

func (r *piiTestResolver) ReadProjectPIIRedaction(_ context.Context, ids []string) (map[string]auth.PIIRead, error) {
	r.reads.Add(1)
	if r.readErr.Load() {
		return nil, errors.New("primary unavailable")
	}
	out := make(map[string]auth.PIIRead, len(ids))
	for _, id := range ids {
		switch id {
		case piiOnProject:
			out[id] = auth.PIIRead{Enabled: true, Known: true}
		case piiOffProject:
			out[id] = auth.PIIRead{Known: true}
		}
	}
	return out, nil
}

func (r *piiTestResolver) ReadProjectPIIRedactionIfIdle(ctx context.Context, ids []string) (map[string]auth.PIIRead, error) {
	return r.ReadProjectPIIRedaction(ctx, ids)
}

func piiTestAuth(t *testing.T, r *piiTestResolver) *auth.Authenticator {
	t.Helper()
	a, err := auth.NewWithResolver(auth.Config{CacheTTL: time.Minute, WarmTTL: time.Minute}, r, nil, slog.New(slog.NewTextHandler(io.Discard, nil)))
	if err != nil || a == nil {
		t.Fatalf("authenticator: %v", err)
	}
	t.Cleanup(a.Close)
	return a
}

var piiEnforce = PIIScrubConfig{Mode: PIIScrubEnforce}

// piiHTTPServer is an authenticated server with no writer: rows stay parked
// in s.pend.
func piiHTTPServer(t *testing.T, r *piiTestResolver, cfg PIIScrubConfig, opts ...Option) *Server {
	t.Helper()
	opts = append([]Option{WithPIIScrub(cfg)}, opts...)
	return New(Config{}, nil, piiTestAuth(t, r), NoopUsageEmitter{}, NoopMetering{}, opts...)
}

// piiTraces is one root span per project name, each with content in a
// content attribute, an event attribute and the status message.
func piiTraces(names ...string) ptrace.Traces {
	return piiTracesWith("project_name", names...)
}

func piiTracesWith(resourceKey string, values ...string) ptrace.Traces {
	td := ptrace.NewTraces()
	now := time.Now()
	for i, v := range values {
		rs := td.ResourceSpans().AppendEmpty()
		rs.Resource().Attributes().PutStr(resourceKey, v)
		rs.Resource().Attributes().PutStr("service.name", "pii-test")
		sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
		sp.SetName("llm.call")
		sp.SetTraceID([16]byte{0xaa, byte(i + 1)})
		sp.SetSpanID([8]byte{0xbb, byte(i + 1)})
		sp.SetStartTimestamp(pcommon.NewTimestampFromTime(now))
		sp.SetEndTimestamp(pcommon.NewTimestampFromTime(now.Add(50 * time.Millisecond)))
		sp.Attributes().PutStr("input.value", piiText())
		sp.Status().SetCode(ptrace.StatusCodeError)
		sp.Status().SetMessage(piiText())
		ev := sp.Events().AppendEmpty()
		ev.SetName("exception")
		ev.SetTimestamp(pcommon.NewTimestampFromTime(now))
		// error.type is kept by normalization, so it reaches the row.
		ev.Attributes().PutStr("error.type", piiText())
	}
	return td
}

func piiBody(t *testing.T, ct string, td ptrace.Traces) []byte {
	t.Helper()
	req := ptraceotlp.NewExportRequestFromTraces(td)
	var b []byte
	var err error
	if ct == "application/json" {
		b, err = req.MarshalJSON()
	} else {
		b, err = req.MarshalProto()
	}
	if err != nil {
		t.Fatal(err)
	}
	return b
}

func piiPost(s *Server, ct string, body []byte) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, "/v1/traces", bytes.NewReader(body))
	req.Header.Set("Content-Type", ct)
	req.Header.Set("X-Api-Key", "k")
	req.Header.Set("X-Secret-Key", "s")
	rec := httptest.NewRecorder()
	s.auth.HTTPMiddleware(http.HandlerFunc(s.handleHTTPTraces)).ServeHTTP(rec, req)
	return rec
}

func piiDecodeResponse(t *testing.T, ct string, rec *httptest.ResponseRecorder) ptraceotlp.ExportResponse {
	t.Helper()
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200: %s", rec.Code, rec.Body.String())
	}
	resp := ptraceotlp.NewExportResponse()
	var err error
	if ct == "application/json" {
		err = resp.UnmarshalJSON(rec.Body.Bytes())
	} else {
		err = resp.UnmarshalProto(rec.Body.Bytes())
	}
	if err != nil {
		t.Fatalf("decode response: %v", err)
	}
	return resp
}

// piiRows returns the parked rows by project id.
func piiRows(s *Server) map[string][]map[string]any {
	s.pendMu.Lock()
	defer s.pendMu.Unlock()
	out := map[string][]map[string]any{}
	for _, row := range s.pend {
		id, _ := row["project_id"].(string)
		out[id] = append(out[id], row)
	}
	return out
}

func piiRowJSON(t *testing.T, row map[string]any) string {
	t.Helper()
	var b bytes.Buffer
	enc := json.NewEncoder(&b)
	enc.SetEscapeHTML(false)
	if err := enc.Encode(row); err != nil {
		t.Fatal(err)
	}
	return b.String()
}

// piiAssertScrubbedRow checks a redacting project's row: the content
// attribute, the event attribute and the status message hold the token, and
// the secret is nowhere in the row.
func piiAssertScrubbedRow(t *testing.T, row map[string]any) {
	t.Helper()
	if all := piiRowJSON(t, row); strings.Contains(all, piiSecret) {
		t.Fatalf("row of a redacting project holds the secret: %s", all)
	}
	for _, col := range []string{"input", "status_message", "span_events"} {
		v, _ := row[col].(string)
		if !strings.Contains(v, "API_KEY") {
			t.Errorf("row %s = %q, want the API_KEY token", col, v)
		}
	}
	if msg, _ := row["status_message"].(string); !strings.Contains(msg, "<API_KEY>") {
		t.Errorf("status_message = %q, want <API_KEY>", msg)
	}
}

// piiAssertRawRow checks a row stored as sent.
func piiAssertRawRow(t *testing.T, row map[string]any) {
	t.Helper()
	for _, col := range []string{"input", "status_message", "span_events"} {
		v, _ := row[col].(string)
		if !strings.Contains(v, piiSecret) {
			t.Errorf("row %s = %q, want it as sent", col, v)
		}
	}
}

// piiCountingWalk wraps the real walk and records the projects walked.
type piiCountingWalk struct {
	mu       sync.Mutex
	projects []string
}

func (w *piiCountingWalk) walk(rs ptrace.ResourceSpans, c *piiscrub.Cache) (piiscrub.ResourceStats, error) {
	w.mu.Lock()
	w.projects = append(w.projects, piiProjectID(rs))
	w.mu.Unlock()
	return piiscrub.ScrubResourceSpansWithStats(rs, c)
}

func (w *piiCountingWalk) walked() []string {
	w.mu.Lock()
	defer w.mu.Unlock()
	return append([]string(nil), w.projects...)
}

func TestPIIScrubHTTPProtoAndJSON(t *testing.T) {
	for _, ct := range []string{"application/x-protobuf", "application/json"} {
		t.Run(ct, func(t *testing.T) {
			r := &piiTestResolver{}
			s := piiHTTPServer(t, r, piiEnforce)
			resp := piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, piiTraces("pii-on"))))
			if resp.PartialSuccess().RejectedSpans() != 0 {
				t.Fatalf("rejected spans = %d", resp.PartialSuccess().RejectedSpans())
			}
			rows := piiRows(s)
			if len(rows[piiOnProject]) != 1 {
				t.Fatalf("rows = %v, want one row of the redacting project", rows)
			}
			piiAssertScrubbedRow(t, rows[piiOnProject][0])
			if got := s.PIIScrubStats().Projects[piiOnProject]; got.ScrubbedSpans != 1 {
				t.Fatalf("stats = %+v, want 1 scrubbed span", got)
			}
		})
	}
}

func TestPIIScrubGRPC(t *testing.T) {
	r := &piiTestResolver{}
	a := piiTestAuth(t, r)
	s, conn, _ := startGRPCServer(t, Config{}, func(s *Server) {
		attachRealAuth(s, a)
		s.usage = NoopUsageEmitter{}
		s.pii.cfg = piiEnforce
	})
	ctx, cancel := context.WithTimeout(withKeys(context.Background()), 10*time.Second)
	defer cancel()
	resp, err := ptraceotlp.NewGRPCClient(conn).Export(ctx, ptraceotlp.NewExportRequestFromTraces(piiTraces("pii-on")))
	if err != nil {
		t.Fatalf("Export: %v", err)
	}
	if resp.PartialSuccess().RejectedSpans() != 0 {
		t.Fatalf("rejected spans = %d", resp.PartialSuccess().RejectedSpans())
	}
	rows := piiRows(s)
	if len(rows[piiOnProject]) != 1 {
		t.Fatalf("rows = %v, want one row of the redacting project", rows)
	}
	piiAssertScrubbedRow(t, rows[piiOnProject][0])
}

// A project whose redaction is fresh and off is neither scrubbed nor walked.
func TestPIIScrubOffProjectIsNotWalked(t *testing.T) {
	r := &piiTestResolver{}
	s := piiHTTPServer(t, r, piiEnforce)
	w := &piiCountingWalk{}
	s.pii.walk = w.walk
	ct := "application/x-protobuf"
	piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, piiTraces("pii-off"))))
	if got := w.walked(); len(got) != 0 {
		t.Fatalf("walked %v, want nothing", got)
	}
	rows := piiRows(s)
	if len(rows[piiOffProject]) != 1 {
		t.Fatalf("rows = %v", rows)
	}
	piiAssertRawRow(t, rows[piiOffProject][0])
	if r.reads.Load() == 0 {
		t.Fatal("the setting was never read")
	}
}

// FI_PII_SCRUB=off: no setting is read and nothing is scrubbed.
func TestPIIScrubKillSwitch(t *testing.T) {
	r := &piiTestResolver{}
	s := piiHTTPServer(t, r, PIIScrubConfig{Mode: PIIScrubOff, ForceAll: true})
	w := &piiCountingWalk{}
	s.pii.walk = w.walk
	ct := "application/x-protobuf"
	piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, piiTraces("pii-on"))))
	if r.reads.Load() != 0 || len(w.walked()) != 0 {
		t.Fatalf("reads = %d, walked = %v; want neither", r.reads.Load(), w.walked())
	}
	piiAssertRawRow(t, piiRows(s)[piiOnProject][0])
	if got := s.PIIScrubStats().Mode; got != "off" {
		t.Fatalf("mode = %q", got)
	}
}

// A server built without WithPIIScrub scrubs nothing.
func TestPIIScrubDefaultIsOffWithoutOption(t *testing.T) {
	r := &piiTestResolver{}
	s := New(Config{}, nil, piiTestAuth(t, r), NoopUsageEmitter{}, NoopMetering{})
	if s.pii.cfg.Mode != PIIScrubOff {
		t.Fatalf("mode = %v", s.pii.cfg.Mode)
	}
	ct := "application/x-protobuf"
	piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, piiTraces("pii-on"))))
	piiAssertRawRow(t, piiRows(s)[piiOnProject][0])
}

// In a mixed request, the unresolved project's resources are dropped and
// reported through partial success; the others are stored per their
// settings.
func TestPIIScrubMixedRequestPartialSuccess(t *testing.T) {
	checkRows := func(t *testing.T, s *Server) {
		t.Helper()
		rows := piiRows(s)
		if len(rows[piiOnProject]) != 1 || len(rows[piiOffProject]) != 1 || len(rows[piiUnknownProject]) != 0 {
			t.Fatalf("rows by project = %d on, %d off, %d unknown; want 1, 1, 0",
				len(rows[piiOnProject]), len(rows[piiOffProject]), len(rows[piiUnknownProject]))
		}
		piiAssertScrubbedRow(t, rows[piiOnProject][0])
		piiAssertRawRow(t, rows[piiOffProject][0])
		st := s.PIIScrubStats()
		if got := st.Projects[piiUnknownProject]; got.DroppedSpans != 1 || got.Unresolved["never_read"] != 1 || got.Refusals != 0 {
			t.Fatalf("unknown project stats = %+v", got)
		}
		if got := st.Projects[piiOnProject]; got.ScrubbedSpans != 1 {
			t.Fatalf("on project stats = %+v", got)
		}
	}
	checkPartial := func(t *testing.T, resp ptraceotlp.ExportResponse) {
		t.Helper()
		partial := resp.PartialSuccess()
		if partial.RejectedSpans() != 1 || !strings.Contains(partial.ErrorMessage(), "PII redaction setting") ||
			strings.Contains(partial.ErrorMessage(), piiSecret) {
			t.Fatalf("partial success = %d %q", partial.RejectedSpans(), partial.ErrorMessage())
		}
	}
	for _, ct := range []string{"application/x-protobuf", "application/json"} {
		t.Run(ct, func(t *testing.T) {
			s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
			w := &piiCountingWalk{}
			s.pii.walk = w.walk
			resp := piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, piiTraces("pii-on", "pii-off", "pii-unknown"))))
			checkPartial(t, resp)
			checkRows(t, s)
			if got := w.walked(); len(got) != 1 || got[0] != piiOnProject {
				t.Fatalf("walked %v, want only the redacting project", got)
			}
		})
	}
	t.Run("grpc", func(t *testing.T) {
		a := piiTestAuth(t, &piiTestResolver{})
		s, conn, _ := startGRPCServer(t, Config{}, func(s *Server) {
			attachRealAuth(s, a)
			s.usage = NoopUsageEmitter{}
			s.pii.cfg = piiEnforce
		})
		ctx, cancel := context.WithTimeout(withKeys(context.Background()), 10*time.Second)
		defer cancel()
		resp, err := ptraceotlp.NewGRPCClient(conn).Export(ctx, ptraceotlp.NewExportRequestFromTraces(piiTraces("pii-on", "pii-off", "pii-unknown")))
		if err != nil {
			t.Fatalf("Export: %v", err)
		}
		checkPartial(t, resp)
		checkRows(t, s)
	})
}

// When no project's setting can be used, the request is refused as
// retryable and nothing is stored; it succeeds once the settings read again.
func TestPIIScrubAllUnresolvedIsRetryable(t *testing.T) {
	t.Run("http", func(t *testing.T) {
		r := &piiTestResolver{}
		r.readErr.Store(true)
		s := piiHTTPServer(t, r, piiEnforce)
		ct := "application/x-protobuf"
		body := piiBody(t, ct, piiTraces("pii-on", "pii-off"))
		rec := piiPost(s, ct, body)
		if rec.Code != http.StatusServiceUnavailable || rec.Header().Get("Retry-After") != "5" {
			t.Fatalf("status = %d Retry-After %q, want 503 and 5", rec.Code, rec.Header().Get("Retry-After"))
		}
		if strings.Contains(rec.Body.String(), piiSecret) {
			t.Fatal("refusal quotes the content")
		}
		if rows := piiRows(s); len(rows) != 0 {
			t.Fatalf("refused request stored rows: %v", rows)
		}
		st := s.PIIScrubStats().Projects[piiOnProject]
		if st.Refusals != 1 || st.Unresolved["refresh_failed"] != 1 {
			t.Fatalf("stats = %+v", st)
		}
		if got := s.IngestStats().Rejected["http/pii_settings/503"]; got != 1 {
			t.Fatalf("rejected counter = %d", got)
		}

		r.readErr.Store(false)
		resp := piiDecodeResponse(t, ct, piiPost(s, ct, body))
		if resp.PartialSuccess().RejectedSpans() != 0 {
			t.Fatalf("retry rejected %d spans", resp.PartialSuccess().RejectedSpans())
		}
		rows := piiRows(s)
		piiAssertScrubbedRow(t, rows[piiOnProject][0])
		piiAssertRawRow(t, rows[piiOffProject][0])
	})
	t.Run("never read", func(t *testing.T) {
		s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
		ct := "application/x-protobuf"
		if rec := piiPost(s, ct, piiBody(t, ct, piiTraces("pii-unknown"))); rec.Code != http.StatusServiceUnavailable {
			t.Fatalf("status = %d, want 503", rec.Code)
		}
		if rows := piiRows(s); len(rows) != 0 {
			t.Fatalf("refused request stored rows: %v", rows)
		}
	})
	t.Run("grpc", func(t *testing.T) {
		r := &piiTestResolver{}
		r.readErr.Store(true)
		a := piiTestAuth(t, r)
		s, conn, _ := startGRPCServer(t, Config{}, func(s *Server) {
			attachRealAuth(s, a)
			s.usage = NoopUsageEmitter{}
			s.pii.cfg = piiEnforce
		})
		ctx, cancel := context.WithTimeout(withKeys(context.Background()), 10*time.Second)
		defer cancel()
		_, err := ptraceotlp.NewGRPCClient(conn).Export(ctx, ptraceotlp.NewExportRequestFromTraces(piiTraces("pii-on")))
		if status.Code(err) != codes.Unavailable || strings.Contains(status.Convert(err).Message(), piiSecret) {
			t.Fatalf("Export = %v, want UNAVAILABLE", err)
		}
		if rows := piiRows(s); len(rows) != 0 {
			t.Fatalf("refused request stored rows: %v", rows)
		}
	})
}

func TestPIIActionFor(t *testing.T) {
	for _, tc := range []struct {
		name    string
		reading auth.PIIReading
		want    piiAction
	}{
		{"fresh on", auth.PIIReading{State: auth.PIIFresh, Enabled: true}, piiRedact},
		{"fresh off", auth.PIIReading{State: auth.PIIFresh}, piiSkip},
		{"stale on at 10m", auth.PIIReading{State: auth.PIIStale, Enabled: true, Age: 10 * time.Minute}, piiRedact},
		{"stale off at 10m", auth.PIIReading{State: auth.PIIStale, Age: 10 * time.Minute}, piiSkip},
		{"stale on past 10m", auth.PIIReading{State: auth.PIIStale, Enabled: true, Age: 10*time.Minute + time.Nanosecond}, piiUnresolved},
		{"stale off past 10m", auth.PIIReading{State: auth.PIIStale, Age: 10*time.Minute + time.Nanosecond}, piiUnresolved},
		{"never read", auth.PIIReading{State: auth.PIINeverRead}, piiUnresolved},
		{"refresh failed", auth.PIIReading{State: auth.PIIRefreshFailed, Age: time.Minute}, piiUnresolved},
		{"out of scope", auth.PIIReading{State: auth.PIIOutOfScope}, piiUnresolved},
		{"zero value", auth.PIIReading{}, piiUnresolved},
	} {
		if got := piiActionFor(tc.reading); got != tc.want {
			t.Errorf("%s: action = %d, want %d", tc.name, got, tc.want)
		}
	}
}

// A stale setting decides while its last read is at most 10 minutes old;
// past that the request is refused as retryable.
func TestPIIScrubStaleSetting(t *testing.T) {
	stale := func(age time.Duration, enabled bool) func(context.Context, string, *auth.ResolveResult, []string) map[string]auth.PIIReading {
		return func(_ context.Context, _ string, _ *auth.ResolveResult, ids []string) map[string]auth.PIIReading {
			out := make(map[string]auth.PIIReading, len(ids))
			for _, id := range ids {
				out[id] = auth.PIIReading{State: auth.PIIStale, Enabled: enabled, Age: age}
			}
			return out
		}
	}
	ct := "application/x-protobuf"
	t.Run("on within 10m", func(t *testing.T) {
		s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
		s.pii.settings = stale(10*time.Minute, true)
		piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, piiTraces("pii-on"))))
		piiAssertScrubbedRow(t, piiRows(s)[piiOnProject][0])
	})
	t.Run("off within 10m", func(t *testing.T) {
		s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
		s.pii.settings = stale(5*time.Minute, false)
		w := &piiCountingWalk{}
		s.pii.walk = w.walk
		piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, piiTraces("pii-on"))))
		piiAssertRawRow(t, piiRows(s)[piiOnProject][0])
		if len(w.walked()) != 0 {
			t.Fatalf("walked %v", w.walked())
		}
	})
	t.Run("past 10m", func(t *testing.T) {
		s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
		s.pii.settings = stale(10*time.Minute+time.Second, false)
		rec := piiPost(s, ct, piiBody(t, ct, piiTraces("pii-on")))
		if rec.Code != http.StatusServiceUnavailable {
			t.Fatalf("status = %d, want 503", rec.Code)
		}
		if rows := piiRows(s); len(rows) != 0 {
			t.Fatalf("refused request stored rows: %v", rows)
		}
		if got := s.PIIScrubStats().Projects[piiOnProject].Unresolved["stale"]; got != 1 {
			t.Fatalf("unresolved stale = %d", got)
		}
	})
}

// With the real settings reader: once reads of the primary fail, a setting
// read successfully less than 10 minutes ago still decides. The redacting
// project is scrubbed, the other is stored as sent, and nothing is refused.
func TestPIIScrubStaleGraceAfterFailedRead(t *testing.T) {
	r := &piiTestResolver{}
	cfg := auth.Config{CacheTTL: time.Minute, WarmTTL: time.Minute, PIIMaxAge: time.Second}
	a, err := auth.NewWithResolver(cfg, r, nil, slog.New(slog.NewTextHandler(io.Discard, nil)))
	if err != nil || a == nil {
		t.Fatalf("authenticator: %v", err)
	}
	t.Cleanup(a.Close)
	s := New(Config{}, nil, a, NoopUsageEmitter{}, NoopMetering{}, WithPIIScrub(piiEnforce))
	ct := "application/x-protobuf"
	body := piiBody(t, ct, piiTraces("pii-on", "pii-off"))
	piiDecodeResponse(t, ct, piiPost(s, ct, body))

	r.readErr.Store(true)
	before := r.reads.Load()
	// Past PIIMaxAge (1s, its floor), well inside the 10-minute grace.
	time.Sleep(1500 * time.Millisecond)
	resp := piiDecodeResponse(t, ct, piiPost(s, ct, body))
	if r.reads.Load() == before {
		t.Fatal("the aged-out settings were not read again")
	}
	if n := resp.PartialSuccess().RejectedSpans(); n != 0 {
		t.Fatalf("rejected spans = %d, want 0", n)
	}
	rows := piiRows(s)
	if len(rows[piiOnProject]) != 2 || len(rows[piiOffProject]) != 2 {
		t.Fatalf("rows by project = %d on, %d off; want 2 and 2", len(rows[piiOnProject]), len(rows[piiOffProject]))
	}
	for _, row := range rows[piiOnProject] {
		piiAssertScrubbedRow(t, row)
	}
	for _, row := range rows[piiOffProject] {
		piiAssertRawRow(t, row)
	}
	st := s.PIIScrubStats()
	for _, id := range []string{piiOnProject, piiOffProject} {
		if got := st.Projects[id]; got.Refusals != 0 || got.DroppedSpans != 0 || len(got.Unresolved) != 0 {
			t.Fatalf("%s stats = %+v, want no refusal, drop or unresolved reading", id, got)
		}
	}
}

// A panic or an error of the walk refuses the whole request as retryable,
// stores nothing, and never logs or answers with the content.
func TestPIIScrubWalkFailureIsRetryable(t *testing.T) {
	for _, tc := range []struct {
		name string
		walk func(ptrace.ResourceSpans, *piiscrub.Cache) (piiscrub.ResourceStats, error)
	}{
		{"panic", func(ptrace.ResourceSpans, *piiscrub.Cache) (piiscrub.ResourceStats, error) {
			panic("scrub failed on " + piiSecret)
		}},
		{"error", func(ptrace.ResourceSpans, *piiscrub.Cache) (piiscrub.ResourceStats, error) {
			return piiscrub.ResourceStats{}, errors.New("scrub failed on " + piiSecret)
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var logs bytes.Buffer
			s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce, WithLogger(slog.New(slog.NewTextHandler(&logs, nil))))
			s.pii.walk = tc.walk
			ct := "application/x-protobuf"
			rec := piiPost(s, ct, piiBody(t, ct, piiTraces("pii-on", "pii-off")))
			if rec.Code != http.StatusServiceUnavailable || rec.Header().Get("Retry-After") != "5" {
				t.Fatalf("status = %d Retry-After %q, want 503 and 5", rec.Code, rec.Header().Get("Retry-After"))
			}
			if strings.Contains(rec.Body.String(), piiSecret) || strings.Contains(logs.String(), piiSecret) {
				t.Fatalf("the content leaked: body %q logs %q", rec.Body.String(), logs.String())
			}
			if !strings.Contains(logs.String(), "pii_scrub_failed") {
				t.Fatalf("no failure log: %q", logs.String())
			}
			if rows := piiRows(s); len(rows) != 0 {
				t.Fatalf("refused request stored rows: %v", rows)
			}
			if got := s.PIIScrubStats().WalkFailures; got != 1 {
				t.Fatalf("walk failures = %d", got)
			}
		})
	}
}

// Without authentication nothing is scrubbed unless FI_PII_SCRUB_FORCE=all.
func TestPIIScrubUnauthenticated(t *testing.T) {
	post := func(t *testing.T, s *Server) {
		t.Helper()
		ct := "application/x-protobuf"
		req := httptest.NewRequest(http.MethodPost, "/v1/traces",
			bytes.NewReader(piiBody(t, ct, piiTracesWith("fi.project_id", piiOnProject))))
		req.Header.Set("Content-Type", ct)
		rec := httptest.NewRecorder()
		s.handleHTTPTraces(rec, req)
		piiDecodeResponse(t, ct, rec)
	}
	t.Run("off by default", func(t *testing.T) {
		s := New(Config{}, nil, nil, NoopUsageEmitter{}, NoopMetering{}, WithPIIScrub(piiEnforce))
		post(t, s)
		piiAssertRawRow(t, piiRows(s)[piiOnProject][0])
	})
	t.Run("force all", func(t *testing.T) {
		s := New(Config{}, nil, nil, NoopUsageEmitter{}, NoopMetering{}, WithPIIScrub(PIIScrubConfig{Mode: PIIScrubEnforce, ForceAll: true}))
		post(t, s)
		piiAssertScrubbedRow(t, piiRows(s)[piiOnProject][0])
	})
}

// Rows built after the scrub carry tokens wherever they go: the span
// dead-letter file and the curated (traces) dead-letter file.
func TestPIIScrubDeadLetterRowsCarryTokens(t *testing.T) {
	ch := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		http.Error(w, "refused", http.StatusBadRequest)
	}))
	defer ch.Close()
	dir := t.TempDir()
	dl := filepath.Join(dir, "dl.jsonl")
	writer := newSpanTestWriter(t, ch.URL, dl)
	defer writer.Close()
	s := New(Config{}, writer, piiTestAuth(t, &piiTestResolver{}), NoopUsageEmitter{}, NoopMetering{}, WithPIIScrub(piiEnforce))
	ct := "application/x-protobuf"
	piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, piiTraces("pii-on"))))
	s.drainNow(context.Background())

	for _, path := range []string{dl, filepath.Join(dir, "curated_dl.jsonl")} {
		b, err := os.ReadFile(path)
		if err != nil {
			t.Fatalf("dead-letter file %s: %v", filepath.Base(path), err)
		}
		if len(b) == 0 || strings.Contains(string(b), piiSecret) || !strings.Contains(string(b), "API_KEY") {
			t.Fatalf("dead-letter file %s = %q, want the token and not the secret", filepath.Base(path), b)
		}
	}
}

func TestAddPIIPartialSuccessKeepsProjectRejections(t *testing.T) {
	resp := ptraceotlp.NewExportResponse()
	setProjectPartialSuccess(resp, 2)
	addPIIPartialSuccess(resp, 3)
	partial := resp.PartialSuccess()
	if partial.RejectedSpans() != 5 || !strings.Contains(partial.ErrorMessage(), "permanent value constraint") ||
		!strings.Contains(partial.ErrorMessage(), "PII redaction setting") {
		t.Fatalf("partial success = %d %q", partial.RejectedSpans(), partial.ErrorMessage())
	}
	resp = ptraceotlp.NewExportResponse()
	addPIIPartialSuccess(resp, 0)
	if resp.PartialSuccess().RejectedSpans() != 0 || resp.PartialSuccess().ErrorMessage() != "" {
		t.Fatal("no PII rejection must leave the response empty")
	}
}

// piiGoldenCase is one string of the piiscrub golden corpus ("strings"
// layer) with the Python scrubber's strict output for it.
type piiGoldenCase struct {
	id, text, scrubbed string
}

// piiGoldenFinding is the part of an expected finding these tests read.
type piiGoldenFinding struct {
	EntityType string `json:"entity_type"`
}

// piiGoldenCases reads the strings layer of the piiscrub golden corpus. The
// strings whose expected findings include PHONE_NUMBER are left out, as in
// piiscrub's own golden test: phone detection is not implemented (see
// piiscrub/DIVERGENCES.md).
func piiGoldenCases(t *testing.T) []piiGoldenCase {
	t.Helper()
	var inputs struct {
		Strings []struct {
			ID   string `json:"id"`
			Text string `json:"text"`
		} `json:"strings"`
	}
	var expected struct {
		Strings map[string]struct {
			Scrubbed *string            `json:"scrubbed"`
			Findings []piiGoldenFinding `json:"findings"`
			Raises   string             `json:"raises"`
		} `json:"strings"`
	}
	dir := filepath.Join("..", "piiscrub", "testdata", "golden")
	for name, v := range map[string]any{"inputs.json": &inputs, "expected.json": &expected} {
		b, err := os.ReadFile(filepath.Join(dir, name))
		if err != nil {
			t.Fatalf("read %s: %v", name, err)
		}
		if err := json.Unmarshal(b, v); err != nil {
			t.Fatalf("parse %s: %v", name, err)
		}
	}
	var cases []piiGoldenCase
	phone := 0
	for _, in := range inputs.Strings {
		exp, ok := expected.Strings[in.ID]
		if !ok || exp.Raises != "" || exp.Scrubbed == nil {
			t.Fatalf("%s: expected.json has no scrubbed text for it", in.ID)
		}
		hasPhone := false
		for _, f := range exp.Findings {
			if f.EntityType == recognize.EntityPhone {
				hasPhone = true
				break
			}
		}
		if hasPhone {
			phone++
			continue
		}
		cases = append(cases, piiGoldenCase{id: in.ID, text: in.Text, scrubbed: *exp.Scrubbed})
	}
	if len(cases) == 0 {
		t.Fatal("the golden corpus has no strings to send")
	}
	t.Logf("%d golden strings sent; %d with PHONE_NUMBER findings left out", len(cases), phone)
	return cases
}

// piiGoldenTextPath reports whether ScrubValue scans text as plain text, so
// that the strings layer is also the expected value of a string attribute
// holding it: text with no bracket cannot be a JSON array or object, and
// text with no "data:" cannot be a data URI.
func piiGoldenTextPath(text string) bool {
	return !strings.ContainsAny(text, "{[") && !strings.Contains(text, "data:")
}

func piiGoldenSpanID(i int) pcommon.SpanID {
	return pcommon.SpanID([8]byte{0xcc, 0, 0, 0, 0, 0, byte(i >> 8), byte(i)})
}

func piiGoldenTraceID(i int) pcommon.TraceID {
	return pcommon.TraceID([16]byte{0xdd, 13: byte(i >> 8), 14: byte(i), 15: 1})
}

// piiGoldenTraces is one resource of project pii-on with one root span per
// case. Each span carries the case's text as its status message, as its
// input.value attribute, and as the exception.message attribute of an event.
func piiGoldenTraces(cases []piiGoldenCase) ptrace.Traces {
	td := ptrace.NewTraces()
	rs := td.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("project_name", "pii-on")
	rs.Resource().Attributes().PutStr("service.name", "pii-golden")
	spans := rs.ScopeSpans().AppendEmpty().Spans()
	now := time.Now()
	for i, c := range cases {
		sp := spans.AppendEmpty()
		sp.SetName("llm.call")
		sp.SetTraceID(piiGoldenTraceID(i))
		sp.SetSpanID(piiGoldenSpanID(i))
		sp.SetStartTimestamp(pcommon.NewTimestampFromTime(now))
		sp.SetEndTimestamp(pcommon.NewTimestampFromTime(now.Add(50 * time.Millisecond)))
		sp.Attributes().PutStr("input.value", c.text)
		sp.Status().SetCode(ptrace.StatusCodeError)
		sp.Status().SetMessage(c.text)
		ev := sp.Events().AppendEmpty()
		ev.SetName("exception")
		ev.SetTimestamp(pcommon.NewTimestampFromTime(now))
		ev.Attributes().PutStr("exception.message", c.text)
	}
	return td
}

// piiCapture wraps the real walk and keeps a copy of every span it walked,
// by span id, as the walk left it. A later walk of the same span (an
// authentication restart decodes the request again) replaces the copy.
type piiCapture struct {
	mu    sync.Mutex
	spans map[pcommon.SpanID]ptrace.Span
}

func (c *piiCapture) walk(rs ptrace.ResourceSpans, cache *piiscrub.Cache) (piiscrub.ResourceStats, error) {
	st, err := piiscrub.ScrubResourceSpansWithStats(rs, cache)
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.spans == nil {
		c.spans = make(map[pcommon.SpanID]ptrace.Span)
	}
	scopes := rs.ScopeSpans()
	for i := 0; i < scopes.Len(); i++ {
		spans := scopes.At(i).Spans()
		for j := 0; j < spans.Len(); j++ {
			cp := ptrace.NewSpan()
			spans.At(j).CopyTo(cp)
			c.spans[cp.SpanID()] = cp
		}
	}
	return st, err
}

// piiCheckStr checks that v is a Str holding want. An empty want also
// accepts an empty value, which a wire encoding may carry an empty string as.
func piiCheckStr(t *testing.T, id, what string, v pcommon.Value, ok bool, want string) {
	t.Helper()
	if !ok {
		t.Errorf("%s: %s is missing", id, what)
		return
	}
	if want == "" && v.Type() == pcommon.ValueTypeEmpty {
		return
	}
	if v.Type() != pcommon.ValueTypeStr || v.Str() != want {
		t.Errorf("%s: %s = %s %q, want Str %q", id, what, v.Type(), v.AsString(), want)
	}
}

// piiCheckGolden checks the scrubbed pdata the walk saw and the stored rows
// of the redacting project against the golden cases.
func piiCheckGolden(t *testing.T, cases []piiGoldenCase, capt *piiCapture, rows []map[string]any) {
	t.Helper()
	byID := make(map[string]map[string]any, len(rows))
	for _, row := range rows {
		id, _ := row["id"].(string)
		byID[id] = row
	}
	capt.mu.Lock()
	defer capt.mu.Unlock()
	textPath := 0
	for i, c := range cases {
		sid := piiGoldenSpanID(i)
		sp, ok := capt.spans[sid]
		if !ok {
			t.Errorf("%s: the span was not walked", c.id)
			continue
		}
		// The status message is scanned as text: the Python output, byte
		// for byte, in the scrubbed pdata and in the stored row.
		if got := sp.Status().Message(); got != c.scrubbed {
			t.Errorf("%s: status message = %q, want %q", c.id, got, c.scrubbed)
		}
		if row := byID[strings.ToLower(sid.String())]; row == nil {
			t.Errorf("%s: no stored row", c.id)
		} else if got, _ := row["status_message"].(string); got != c.scrubbed {
			t.Errorf("%s: stored status_message = %q, want %q", c.id, got, c.scrubbed)
		}

		// Attribute values go through ScrubValue. Where it scans plain text
		// the Python output is expected; otherwise ScrubValue of the same
		// string in process.
		want := c.scrubbed
		if piiGoldenTextPath(c.text) {
			textPath++
		} else {
			v := pcommon.NewValueStr(c.text)
			if err := piiscrub.ScrubValue(v, piiscrub.NewCache()); err != nil {
				t.Fatalf("%s: ScrubValue: %v", c.id, err)
			}
			want = v.Str()
		}
		in, ok := sp.Attributes().Get("input.value")
		piiCheckStr(t, c.id, "input.value", in, ok, want)
		if sp.Events().Len() != 1 {
			t.Errorf("%s: %d events, want 1", c.id, sp.Events().Len())
			continue
		}
		msg, ok := sp.Events().At(0).Attributes().Get("exception.message")
		piiCheckStr(t, c.id, "event exception.message", msg, ok, want)
	}
	if textPath == 0 {
		t.Fatal("no golden string takes ScrubValue's text path; the attribute checks prove nothing against the corpus")
	}
	if len(capt.spans) != len(cases) {
		t.Errorf("walked %d spans, want %d", len(capt.spans), len(cases))
	}
}

// Golden parity through both receivers, with events. Every string of the
// piiscrub golden corpus's strings layer, except the PHONE_NUMBER cases, is
// sent through OTLP/HTTP (protobuf and JSON) and gRPC as a span's status
// message, its input.value attribute and an event attribute.
func TestPIIScrubGoldenStringsThroughReceivers(t *testing.T) {
	cases := piiGoldenCases(t)
	td := piiGoldenTraces(cases)
	for _, ct := range []string{"application/x-protobuf", "application/json"} {
		t.Run(ct, func(t *testing.T) {
			s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
			capt := &piiCapture{}
			s.pii.walk = capt.walk
			resp := piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, td)))
			if n := resp.PartialSuccess().RejectedSpans(); n != 0 {
				t.Fatalf("rejected spans = %d, want 0", n)
			}
			piiCheckGolden(t, cases, capt, piiRows(s)[piiOnProject])
		})
	}
	t.Run("grpc", func(t *testing.T) {
		a := piiTestAuth(t, &piiTestResolver{})
		capt := &piiCapture{}
		s, conn, _ := startGRPCServer(t, Config{}, func(s *Server) {
			attachRealAuth(s, a)
			s.usage = NoopUsageEmitter{}
			s.pii.cfg = piiEnforce
			s.pii.walk = capt.walk
		})
		ctx, cancel := context.WithTimeout(withKeys(context.Background()), 10*time.Second)
		defer cancel()
		resp, err := ptraceotlp.NewGRPCClient(conn).Export(ctx, ptraceotlp.NewExportRequestFromTraces(td))
		if err != nil {
			t.Fatalf("Export: %v", err)
		}
		if n := resp.PartialSuccess().RejectedSpans(); n != 0 {
			t.Fatalf("rejected spans = %d, want 0", n)
		}
		piiCheckGolden(t, cases, capt, piiRows(s)[piiOnProject])
	})
}
