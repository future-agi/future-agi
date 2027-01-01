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
	"slices"
	"sort"
	"strconv"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"github.com/future-agi/future-agi/fi-collector/pkg/curatedwriter"
	"github.com/future-agi/future-agi/fi-collector/pkg/detid"
	"github.com/future-agi/future-agi/fi-collector/pkg/piiscrub"
	"github.com/future-agi/future-agi/fi-collector/pkg/piiscrub/recognize"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
	"go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp"
	"google.golang.org/genproto/googleapis/rpc/errdetails"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
)

// piiSecret matches the in-repo API key recognizer, so the expected token
// does not depend on any Presidio built-in.
const piiSecret = "sk-live-abcdefghij0123456789XY"

const (
	piiOnProject      = "aaaaaaaa-0000-4000-8000-000000000001"
	piiOffProject     = "aaaaaaaa-0000-4000-8000-000000000002"
	piiSecondProject  = "aaaaaaaa-0000-4000-8000-000000000005"
	piiNoKeyProject   = "aaaaaaaa-0000-4000-8000-000000000006"
	piiUnknownProject = "aaaaaaaa-0000-4000-8000-000000000003"
	piiDeletedProject = "aaaaaaaa-0000-4000-8000-000000000004"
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
	case "pii-second":
		return piiSecondProject, nil
	case "pii-no-key":
		return piiNoKeyProject, nil
	case "pii-unknown":
		return piiUnknownProject, nil
	case "pii-deleted":
		return piiDeletedProject, nil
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
		case piiOnProject, piiSecondProject, piiNoKeyProject:
			out[id] = auth.PIIRead{Enabled: true, Known: true}
		case piiOffProject:
			out[id] = auth.PIIRead{Known: true}
		case piiDeletedProject:
			out[id] = auth.PIIRead{}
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
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	resp := ptraceotlp.NewExportResponse()
	var err error
	if ct == "application/json" {
		err = resp.UnmarshalJSON(rec.Body.Bytes())
	} else {
		err = resp.UnmarshalProto(rec.Body.Bytes())
	}
	if err != nil {
		t.Fatal("could not decode export response")
	}
	return resp
}

// piiAcceptedExport configures the authenticated receiver before serving and
// requires the request to succeed at the transport level.
func piiAcceptedExport(t *testing.T, transport string, td ptrace.Traces, configure func(*Server)) (*Server, ptraceotlp.ExportResponse) {
	t.Helper()
	if transport != "grpc" {
		s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
		configure(s)
		return s, piiDecodeResponse(t, transport, piiPost(s, transport, piiBody(t, transport, td)))
	}
	a := piiTestAuth(t, &piiTestResolver{})
	s, conn, _ := startGRPCServer(t, Config{}, func(s *Server) {
		attachRealAuth(s, a)
		s.usage = NoopUsageEmitter{}
		s.pii.cfg = piiEnforce
		configure(s)
	})
	// Use the receiver's request deadline for large fixtures under -race.
	ctx, cancel := ingestContext(withKeys(t.Context()))
	defer cancel()
	resp, err := ptraceotlp.NewGRPCClient(conn).Export(ctx, ptraceotlp.NewExportRequestFromTraces(td))
	if err != nil {
		t.Fatalf("export failed with code %s", status.Code(err))
	}
	return s, resp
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
		t.Fatal("redacting project's row contains the test value")
	}
	for _, col := range []string{"input", "status_message", "span_events"} {
		v, _ := row[col].(string)
		if !strings.Contains(v, "API_KEY") {
			t.Errorf("row %s is missing the API_KEY token", col)
		}
	}
	if msg, _ := row["status_message"].(string); !strings.Contains(msg, "<API_KEY>") {
		t.Error("status_message is missing <API_KEY>")
	}
}

// piiAssertRawRow checks a row stored as sent.
func piiAssertRawRow(t *testing.T, row map[string]any) {
	t.Helper()
	for _, col := range []string{"input", "status_message", "span_events"} {
		v, _ := row[col].(string)
		if !strings.Contains(v, piiSecret) {
			t.Errorf("row %s was not stored as sent", col)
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
				t.Fatalf("redacting project rows = %d, want one", len(rows[piiOnProject]))
			}
			piiAssertScrubbedRow(t, rows[piiOnProject][0])
			if got := s.PIIScrubProjectStats(piiOnProject); got.ScrubbedSpans != 1 {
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
		t.Fatalf("export failed with code %s", status.Code(err))
	}
	if resp.PartialSuccess().RejectedSpans() != 0 {
		t.Fatalf("rejected spans = %d", resp.PartialSuccess().RejectedSpans())
	}
	rows := piiRows(s)
	if len(rows[piiOnProject]) != 1 {
		t.Fatalf("redacting project rows = %d, want one", len(rows[piiOnProject]))
	}
	piiAssertScrubbedRow(t, rows[piiOnProject][0])
}

// Normalization copies langfuse.trace.tags to the tags column and decodes a
// JSON string in langfuse.observation.output into the output column. Both
// columns must hold tokens in the span and trace rows of a redacting project.
func TestPIIScrubLangfuseTagsAndOutputColumns(t *testing.T) {
	const email, card = "reader@example.org", "4111111111111111"
	rawTags, cleanTags := []string{"prod", "owner:" + email}, []string{"prod", "owner:<EMAIL_ADDRESS>"}
	for _, form := range []string{"native tags", "JSON tags"} {
		t.Run(form, func(t *testing.T) {
			td := piiTraces("pii-on", "pii-off", "pii-second", "pii-no-key")
			for i := 0; i < td.ResourceSpans().Len(); i++ {
				rs := td.ResourceSpans().At(i)
				rs.Resource().Attributes().PutStr("project_type", "observe")
				a := rs.ScopeSpans().At(0).Spans().At(0).Attributes()
				if form == "JSON tags" {
					a.PutStr("langfuse.trace.tags", `["prod", "owner:`+email+`"]`)
				} else {
					list := a.PutEmptySlice("langfuse.trace.tags")
					for _, tag := range rawTags {
						list.AppendEmpty().SetStr(tag)
					}
				}
				a.PutStr("langfuse.observation.output", `"Card:\n`+card+`\nKey:\t`+piiSecret+`"`)
			}
			ch, writer := newCHBodies(t)
			s, resp := piiAcceptedExport(t, "application/x-protobuf", td, func(s *Server) {
				s.writer, s.curated = writer, curatedwriter.New(writer)
			})
			if resp.PartialSuccess().RejectedSpans() != 0 {
				t.Fatal("export rejected spans")
			}
			s.drainNow(t.Context())
			for _, table := range []string{"spans", "traces"} {
				for project, row := range piiWrittenByProject(t, ch, table) {
					wantTags, wantOutput := cleanTags, "Card:\n<CREDIT_CARD>\nKey:\t<API_KEY>"
					if project == piiOffProject {
						wantTags, wantOutput = rawTags, "Card:\n"+card+"\nKey:\t"+piiSecret
					} else {
						all := piiRowJSON(t, row)
						for _, raw := range []string{email, card, piiSecret} {
							if strings.Contains(all, raw) {
								t.Fatalf("%s row of a redacting project contains a test value", table)
							}
						}
					}
					var tags []string
					text, _ := row["tags"].(string)
					if err := json.Unmarshal([]byte(text), &tags); err != nil || !slices.Equal(tags, wantTags) {
						t.Errorf("%s tags = %q, want %q", table, text, wantTags)
					}
					if row["output"] != wantOutput {
						t.Errorf("%s output = %q, want %q", table, row["output"], wantOutput)
					}
				}
			}
		})
	}
}

// FI_PII_PHONE_MATCHER reaches the walk through both receivers. "555-0100"
// separates the two matchers: the superset masks the seven-digit shape, and
// the parity matcher leaves it as the Python scrubber does (golden case
// phone-reject-02).
func TestPIIScrubPhoneMatcherThroughReceivers(t *testing.T) {
	const text = "call 555-0100 now"
	traces := func() ptrace.Traces {
		td := piiTraces("pii-on")
		td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutStr("input.value", text)
		return td
	}
	for _, tc := range []struct {
		phone piiscrub.PhoneMatcher
		want  string
	}{
		{piiscrub.PhoneSuperset, "call <PHONE_NUMBER> now"},
		{piiscrub.PhoneParity, text},
	} {
		cfg := PIIScrubConfig{Mode: PIIScrubEnforce, PhoneMatcher: tc.phone}
		check := func(t *testing.T, s *Server) {
			t.Helper()
			rows := piiRows(s)[piiOnProject]
			if len(rows) != 1 {
				t.Fatalf("redacting project rows = %d, want one", len(rows))
			}
			if got, _ := rows[0]["input"].(string); got != tc.want {
				t.Fatalf("input is not redacted as the %s matcher redacts it", tc.phone)
			}
			// The matcher changes only phone numbers: the rest of the span is
			// redacted as in every mode.
			if msg, _ := rows[0]["status_message"].(string); !strings.Contains(msg, "<API_KEY>") {
				t.Fatal("status_message is missing <API_KEY>")
			}
		}
		t.Run(tc.phone.String(), func(t *testing.T) {
			for _, ct := range []string{"application/x-protobuf", "application/json"} {
				t.Run(ct, func(t *testing.T) {
					s := piiHTTPServer(t, &piiTestResolver{}, cfg)
					resp := piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, traces())))
					if resp.PartialSuccess().RejectedSpans() != 0 {
						t.Fatalf("rejected spans = %d", resp.PartialSuccess().RejectedSpans())
					}
					check(t, s)
				})
			}
			t.Run("grpc", func(t *testing.T) {
				a := piiTestAuth(t, &piiTestResolver{})
				s, conn, _ := startGRPCServer(t, Config{}, func(s *Server) {
					attachRealAuth(s, a)
					s.usage = NoopUsageEmitter{}
					s.pii.cfg = cfg
				})
				ctx, cancel := context.WithTimeout(withKeys(context.Background()), 10*time.Second)
				defer cancel()
				resp, err := ptraceotlp.NewGRPCClient(conn).Export(ctx, ptraceotlp.NewExportRequestFromTraces(traces()))
				if err != nil {
					t.Fatalf("export failed with code %s", status.Code(err))
				}
				if resp.PartialSuccess().RejectedSpans() != 0 {
					t.Fatalf("rejected spans = %d", resp.PartialSuccess().RejectedSpans())
				}
				check(t, s)
			})
		})
	}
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
		t.Fatalf("non-redacting project rows = %d, want one", len(rows[piiOffProject]))
	}
	piiAssertRawRow(t, rows[piiOffProject][0])
	if r.reads.Load() == 0 {
		t.Fatal("the setting was never read")
	}
}

// piiModel is a model name holding the test secret, so the scrub masks it.
const piiModel = "ft:acme:" + piiSecret

// piiModelCost is what piiPricer charges for piiModel.
const piiModelCost = 0.5

// piiAddWholeValueKeys gives the first span of every resource whole-value
// attributes holding the test secret, and token counts for pricing.
func piiAddWholeValueKeys(td ptrace.Traces) {
	for i := 0; i < td.ResourceSpans().Len(); i++ {
		attrs := td.ResourceSpans().At(i).ScopeSpans().At(0).Spans().At(0).Attributes()
		attrs.PutStr("gen_ai.request.model", piiModel)
		attrs.PutStr("gen_ai.provider.name", "acme "+piiSecret)
		attrs.PutStr("metadata", `{"note": "`+piiText()+`"}`)
		attrs.PutEmptySlice("tag.tags").AppendEmpty().SetStr(piiText())
		attrs.PutStr("Langfuse.Observation.Model.Name", piiModel)
		attrs.PutInt("llm.token_count.prompt", 100)
		attrs.PutInt("llm.token_count.completion", 50)
	}
}

// piiPricer prices only piiModel and records every model it is asked about.
type piiPricer struct {
	mu     sync.Mutex
	models []string
}

func (p *piiPricer) price(model string) (float64, bool) {
	p.mu.Lock()
	p.models = append(p.models, model)
	p.mu.Unlock()
	if model == piiModel {
		return piiModelCost, true
	}
	return 0, false
}

func (p *piiPricer) TokenCost(_ context.Context, _, model string, _, _ int32, _ string) (float64, bool) {
	return p.price(model)
}

func (p *piiPricer) OpenRouterTokenCost(_ context.Context, _, model string, _, _ int32, _ string) (float64, bool) {
	return p.price(model)
}

// askedOnly reports whether every model the pricer was asked about is
// piiModel, and it was asked n times.
func (p *piiPricer) askedOnly(n int) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	if len(p.models) != n {
		return false
	}
	for _, model := range p.models {
		if model != piiModel {
			return false
		}
	}
	return true
}

// A project whose redaction is off keeps its whole-value attributes as sent,
// and its spans are priced from them.
func TestPIIScrubOffProjectKeepsWholeValueKeys(t *testing.T) {
	pr := &piiPricer{}
	s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce, WithPricer(pr))
	w := &piiCountingWalk{}
	s.pii.walk = w.walk
	td := piiTraces("pii-off")
	piiAddWholeValueKeys(td)
	ct := "application/x-protobuf"
	piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, td)))
	rows := piiRows(s)[piiOffProject]
	if len(rows) != 1 || len(w.walked()) != 0 {
		t.Fatalf("non-redacting project rows = %d, walks = %d; want one row and no walk", len(rows), len(w.walked()))
	}
	row := rows[0]
	piiAssertRawRow(t, row)
	attrs, _ := row["attrs_string"].(map[string]string)
	extra, _ := row["attributes_extra"].(map[string]any)
	tags, _ := extra["tag.tags"].([]any)
	if row["model"] != piiModel || row["provider"] != "acme "+piiSecret ||
		attrs["gen_ai.request.model"] != piiModel || attrs["Langfuse.Observation.Model.Name"] != piiModel ||
		attrs["gen_ai.provider.name"] != "acme "+piiSecret || attrs["metadata"] != `{"note": "`+piiText()+`"}` ||
		len(tags) != 1 || tags[0] != piiText() {
		t.Fatal("a project without redaction did not keep its whole-value attributes as sent")
	}
	if row["cost"] != piiModelCost || !pr.askedOnly(1) {
		t.Fatal("a project without redaction was not priced from its model attribute")
	}
}

// A redacting project's whole-value attributes hold tokens, and its masked
// model is priced from the name it was sent with. The pricer is never asked
// about a token.
func TestPIIScrubPricesFromSavedName(t *testing.T) {
	for _, ct := range []string{"application/x-protobuf", "application/json"} {
		t.Run(ct, func(t *testing.T) {
			pr := &piiPricer{}
			s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce, WithPricer(pr))
			td := piiTraces("pii-on", "pii-off")
			piiAddWholeValueKeys(td)
			piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, td)))
			rows := piiRows(s)
			if len(rows[piiOnProject]) != 1 || len(rows[piiOffProject]) != 1 {
				t.Fatal("want one row per project")
			}
			on := rows[piiOnProject][0]
			piiAssertScrubbedRow(t, on)
			model, _ := on["model"].(string)
			provider, _ := on["provider"].(string)
			if !strings.Contains(model, "<API_KEY>") || !strings.Contains(provider, "<API_KEY>") {
				t.Fatal("the model and provider columns do not hold the scrubbed values")
			}
			if on["cost"] != piiModelCost || rows[piiOffProject][0]["cost"] != piiModelCost || !pr.askedOnly(2) {
				t.Fatal("spans were not priced from the model name they were sent with")
			}
		})
	}
}

// Dead letters of a redacting project carry the tokens and the cost priced
// from the saved name, never the name itself.
func TestPIIScrubDeadLetterCarriesNoSavedName(t *testing.T) {
	ch := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		_, _ = io.Copy(io.Discard, r.Body)
		http.Error(w, "refused", http.StatusBadRequest)
	}))
	defer ch.Close()
	dir := t.TempDir()
	dl := filepath.Join(dir, "dl.jsonl")
	writer := newSpanTestWriter(t, ch.URL, dl)
	defer writer.Close()
	pr := &piiPricer{}
	s := New(Config{}, writer, piiTestAuth(t, &piiTestResolver{}), NoopUsageEmitter{}, NoopMetering{}, WithPIIScrub(piiEnforce), WithPricer(pr))
	td := piiTraces("pii-on")
	piiAddWholeValueKeys(td)
	ct := "application/x-protobuf"
	piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, td)))
	s.drainNow(context.Background())

	b, err := os.ReadFile(dl)
	if err != nil {
		t.Fatal("could not read the dead-letter file")
	}
	if bytes.Contains(b, []byte(piiSecret)) || !bytes.Contains(b, []byte("API_KEY")) {
		t.Fatal("dead letters contained the saved name or lost the redaction token")
	}
	lines := bytes.Split(bytes.TrimSpace(b), []byte{'\n'})
	var row struct {
		Model string
		Cost  float64
	}
	if len(lines) != 1 || json.Unmarshal(lines[0], &row) != nil {
		t.Fatal("want one valid dead-letter row")
	}
	if !strings.Contains(row.Model, "<API_KEY>") || row.Cost != piiModelCost || !pr.askedOnly(1) {
		t.Fatal("the dead-letter row does not hold the scrubbed model and the saved name's cost")
	}
	if curated, err := os.ReadFile(filepath.Join(dir, "curated_dl.jsonl")); err == nil && bytes.Contains(curated, []byte(piiSecret)) {
		t.Fatal("curated dead letters contained the saved name")
	}
}

// An authentication restart scrubs a fresh copy of the request; its spans
// are still priced from the names saved before the first scrub, never from
// a token.
func TestPIIRestartPricesFromSavedName(t *testing.T) {
	pr := &piiPricer{}
	s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce, WithPricer(pr))
	td := piiTraces("pii-on")
	piiAddWholeValueKeys(td)
	walks := 0
	s.pii.walk = func(rs ptrace.ResourceSpans, c *piiscrub.Cache) (piiscrub.ResourceStats, error) {
		walks++
		st, err := piiscrub.ScrubResourceSpansWithStats(rs, c)
		if walks == 1 {
			s.auth.InvalidateKey(auth.CacheKey("k", "s"))
		}
		return st, err
	}
	const ct = "application/x-protobuf"
	partial := piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, td))).PartialSuccess()
	if walks != 2 || partial.RejectedSpans() != 0 {
		t.Fatal("expected one restart and no rejected spans")
	}
	rows := piiRows(s)[piiOnProject]
	if len(rows) != 1 {
		t.Fatalf("redacting project rows = %d, want one", len(rows))
	}
	piiAssertScrubbedRow(t, rows[0])
	if rows[0]["cost"] != piiModelCost || !pr.askedOnly(1) {
		t.Fatal("the restarted request was not priced from the saved name")
	}
}

// FI_PII_SCRUB=off: no setting is read and nothing is scrubbed.
func TestPIIScrubKillSwitch(t *testing.T) {
	r := &piiTestResolver{}
	s := piiHTTPServer(t, r, PIIScrubConfig{Mode: PIIScrubOff})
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
	batch := func() ptrace.Traces {
		td := piiTraces("pii-on", "pii-off", "pii-unknown")
		td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutEmptyBytes("output.value").FromRaw([]byte{0xff})
		// Two spans in one unresolved resource: partial_success counts spans,
		// not project decisions or ResourceSpans.
		spans := td.ResourceSpans().At(2).ScopeSpans().At(0).Spans()
		extra := spans.AppendEmpty()
		spans.At(0).CopyTo(extra)
		extra.SetSpanID([8]byte{0xbb, 4})
		return td
	}
	checkRows := func(t *testing.T, s *Server) {
		t.Helper()
		rows := piiRows(s)
		if len(rows[piiOnProject]) != 1 || len(rows[piiOffProject]) != 1 || len(rows[piiUnknownProject]) != 0 {
			t.Fatalf("rows by project = %d on, %d off, %d unknown; want 1, 1, 0",
				len(rows[piiOnProject]), len(rows[piiOffProject]), len(rows[piiUnknownProject]))
		}
		piiAssertScrubbedRow(t, rows[piiOnProject][0])
		piiAssertRawRow(t, rows[piiOffProject][0])
		if got := rows[piiOnProject][0]["output"]; got != piiscrub.UnscannableValue {
			t.Error("stored output is missing the unscannable marker")
		}
		if got := s.PIIScrubProjectStats(piiUnknownProject); got.DroppedSpans != 2 || got.Refusals != 0 {
			t.Fatalf("unknown project stats = %+v", got)
		}
		if got := s.PIIScrubProjectStats(piiOnProject); got.ScrubbedSpans != 1 || got.UnscannableValues != 1 {
			t.Fatalf("on project stats = %+v", got)
		}
		if got := s.PIIScrubStats(); got.DroppedSpans != 2 || got.ScrubbedSpans != 1 || got.UnscannableValues != 1 || got.NeverReadRefusals != 0 {
			t.Fatalf("mixed request totals = %+v", got)
		}
	}
	checkPartial := func(t *testing.T, resp ptraceotlp.ExportResponse) {
		t.Helper()
		partial := resp.PartialSuccess()
		if partial.RejectedSpans() != 2 || !strings.Contains(partial.ErrorMessage(), "PII redaction setting") ||
			strings.Contains(partial.ErrorMessage(), piiSecret) {
			t.Fatalf("invalid partial success (rejected %d spans)", partial.RejectedSpans())
		}
	}
	for _, ct := range []string{"application/x-protobuf", "application/json"} {
		t.Run(ct, func(t *testing.T) {
			s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
			w := &piiCountingWalk{}
			s.pii.walk = w.walk
			resp := piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, batch())))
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
		resp, err := ptraceotlp.NewGRPCClient(conn).Export(ctx, ptraceotlp.NewExportRequestFromTraces(batch()))
		if err != nil {
			t.Fatalf("export failed with code %s", status.Code(err))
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
			t.Fatal("refused request stored rows")
		}
		st := s.PIIScrubProjectStats(piiOnProject)
		if st.Refusals != 1 || s.PIIScrubStats().NeverReadRefusals != 1 || s.PIIScrubStats().Refusals != 1 {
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
			t.Fatal("refused request stored rows")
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
			t.Fatalf("invalid export refusal (code %s)", status.Code(err))
		}
		if rows := piiRows(s); len(rows) != 0 {
			t.Fatal("refused request stored rows")
		}
	})
}

func TestPIIActionFor(t *testing.T) {
	const raceLimit, grace = 32 * time.Second, time.Minute
	for _, tc := range []struct {
		name    string
		reading auth.PIIReading
		off, on piiAction
	}{
		{"fresh", auth.PIIReading{State: auth.PIIFresh}, piiSkip, piiRedact},
		{"aged during call", auth.PIIReading{State: auth.PIIStale, Age: raceLimit - 1}, piiSkip, piiRedact},
		{"past race", auth.PIIReading{State: auth.PIIStale, Age: raceLimit}, piiStaleRedact, piiRedact},
		{"failed within grace", auth.PIIReading{State: auth.PIIRefreshFailed, Age: grace}, piiGracePass, piiRedact},
		{"failed beyond grace", auth.PIIReading{State: auth.PIIRefreshFailed, Age: grace + 1}, piiStaleRedact, piiRedact},
		{"never read", auth.PIIReading{State: auth.PIINeverRead}, piiUnresolved, piiRedact},
		{"deleted", auth.PIIReading{State: auth.PIINeverRead, Deleted: true}, piiDeleted, piiRedact},
		{"out of scope", auth.PIIReading{State: auth.PIIOutOfScope}, piiRestart, piiRestart},
		{"missing", auth.PIIReading{}, piiRedact, piiRedact},
	} {
		for enabled, want := range map[bool]piiAction{false: tc.off, true: tc.on} {
			r := tc.reading
			r.Enabled = enabled
			if got := piiActionFor(r, raceLimit, grace); got != want {
				t.Errorf("%s (enabled=%t): action = %d, want %d", tc.name, enabled, got, want)
			}
		}
	}
}

func TestPIIScrubStaleDuringCall(t *testing.T) {
	for _, transport := range []string{"application/x-protobuf", "application/json", "grpc"} {
		t.Run(transport, func(t *testing.T) {
			w := &piiCountingWalk{}
			s, resp := piiAcceptedExport(t, transport, piiTraces("pii-on", "pii-off"), func(s *Server) {
				raceLimit, _ := s.auth.PIIReadLimits()
				s.pii.settings = func(context.Context, string, *auth.ResolveResult, []string) map[string]auth.PIIReading {
					return map[string]auth.PIIReading{
						piiOnProject:  {State: auth.PIIStale, Age: raceLimit - time.Nanosecond, Enabled: true},
						piiOffProject: {State: auth.PIIStale, Age: raceLimit - time.Nanosecond},
					}
				}
				s.pii.walk = w.walk
			})
			rows := piiRows(s)
			if resp.PartialSuccess().RejectedSpans() != 0 || len(rows[piiOnProject]) != 1 || len(rows[piiOffProject]) != 1 {
				t.Fatal("expected one accepted span per project")
			}
			piiAssertScrubbedRow(t, rows[piiOnProject][0])
			piiAssertRawRow(t, rows[piiOffProject][0])
			if !slices.Equal(w.walked(), []string{piiOnProject}) {
				t.Fatal("only the opted-in project should be walked")
			}
			if st := s.PIIScrubStats(); st.ScrubbedSpans != 1 || st.StaleRedacts != 0 || st.GracePasses != 0 {
				t.Fatal("in-call aging was counted as a failed read or forced redaction")
			}
		})
	}
}

func TestPIIScrubFailedReadPastGrace(t *testing.T) {
	s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
	s.pii.settings = func(context.Context, string, *auth.ResolveResult, []string) map[string]auth.PIIReading {
		return map[string]auth.PIIReading{
			piiOffProject: {State: auth.PIIRefreshFailed, Age: time.Minute + 1},
			piiOnProject:  {State: auth.PIIRefreshFailed, Age: time.Minute + 1, Enabled: true},
		}
	}
	ct := "application/x-protobuf"
	piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, piiTraces("pii-on", "pii-off"))))
	rows := piiRows(s)
	piiAssertScrubbedRow(t, rows[piiOffProject][0])
	piiAssertScrubbedRow(t, rows[piiOnProject][0])
	totals, projects := s.PIIScrubMetrics()
	if totals.StaleRedacts != 1 || projects[piiOffProject].StaleRedacts != 1 || projects[piiOnProject].StaleRedacts != 0 {
		t.Fatal("metrics did not attribute the stale-redact decision to the project with the old off reading")
	}
	if len(projects) != 2 || totals.ScrubbedSpans != 2 || projects[piiOnProject].ScrubbedSpans != 1 || projects[piiOffProject].ScrubbedSpans != 1 {
		t.Fatal("metrics did not report both accepted projects' scrubbed spans")
	}
}

func TestPIIScrubProjectStatsCardinality(t *testing.T) {
	var s Server
	record := func(id string) {
		var out piiOutcome
		out.project(id).ScrubbedSpans++
		s.recordPIIOutcome(out)
		if n := len(s.pii.stats.projects); n > piiMaxProjectStats {
			t.Fatalf("project stats grew to %d buckets; limit is %d", n, piiMaxProjectStats)
		}
	}
	const named, overflow = piiMaxProjectStats - 1, 3
	for i := 0; i < named+overflow; i++ {
		record(strconv.Itoa(i))
	}
	record("0") // An existing project keeps its bucket after the map fills.

	totals, projects := s.PIIScrubMetrics()
	if len(projects) != piiMaxProjectStats || projects["other"].ScrubbedSpans != overflow {
		t.Fatal("excess projects were not counted in one reserved overflow bucket")
	}
	if projects["0"].ScrubbedSpans != 2 || totals.ScrubbedSpans != named+overflow+1 {
		t.Fatal("project or process count changed when the map filled")
	}
	for i := 1; i < named; i++ {
		if projects[strconv.Itoa(i)].ScrubbedSpans != 1 {
			t.Fatal("a tracked project lost its bucket")
		}
	}
}

// With the real settings reader, a known off can pass only within one cache
// TTL of the last success. A known on still redacts.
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
	// Past PIIMaxAge (1s, its floor), but inside this cache's TTL.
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
	if st := s.PIIScrubStats(); st.GracePasses != 1 || st.Refusals != 0 || st.DroppedSpans != 0 || st.StaleRedacts != 0 {
		t.Fatalf("stats = %+v, want one grace pass and no refusals, drops or stale redactions", st)
	}
	if s.PIIScrubProjectStats(piiOffProject).GracePasses != 1 {
		t.Fatal("grace pass was not attributed to the off project")
	}
}

func piiAssertGRPCRetry(t *testing.T, err error) {
	t.Helper()
	st := status.Convert(err)
	if st.Code() != codes.Unavailable {
		t.Fatalf("gRPC status = %s, want Unavailable", st.Code())
	}
	if strings.Contains(st.Message(), piiSecret) {
		t.Fatal("gRPC refusal contains request content")
	}
	if !slices.ContainsFunc(st.Details(), func(d any) bool {
		info, ok := d.(*errdetails.RetryInfo)
		return ok && info.GetRetryDelay().AsDuration() == 5*time.Second
	}) {
		t.Fatal("missing five-second gRPC retry interval")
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
		t.Run(tc.name+"/http", func(t *testing.T) {
			var logs bytes.Buffer
			s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce, WithLogger(slog.New(slog.NewTextHandler(&logs, nil))))
			s.pii.walk = tc.walk
			ct := "application/x-protobuf"
			rec := piiPost(s, ct, piiBody(t, ct, piiTraces("pii-on", "pii-off")))
			if rec.Code != http.StatusServiceUnavailable || rec.Header().Get("Retry-After") != "5" {
				t.Fatalf("status = %d Retry-After %q, want 503 and 5", rec.Code, rec.Header().Get("Retry-After"))
			}
			if strings.Contains(rec.Body.String(), piiSecret) || strings.Contains(logs.String(), piiSecret) {
				t.Fatal("response or log contains request content")
			}
			if !strings.Contains(logs.String(), "pii_scrub_failed") {
				t.Fatal("missing failure log")
			}
			if rows := piiRows(s); len(rows) != 0 {
				t.Fatal("refused request stored rows")
			}
			if got := s.PIIScrubStats().WalkFailures; got != 1 {
				t.Fatalf("walk failures = %d", got)
			}
		})
		t.Run(tc.name+"/grpc", func(t *testing.T) {
			a := piiTestAuth(t, &piiTestResolver{})
			s, conn, _ := startGRPCServer(t, Config{}, func(s *Server) {
				attachRealAuth(s, a)
				s.usage = NoopUsageEmitter{}
				s.pii.cfg = piiEnforce
				s.pii.walk = tc.walk
			})
			ctx, cancel := context.WithTimeout(withKeys(t.Context()), 10*time.Second)
			defer cancel()
			req := ptraceotlp.NewExportRequestFromTraces(piiTraces("pii-on", "pii-off"))
			_, err := ptraceotlp.NewGRPCClient(conn).Export(ctx, req)
			piiAssertGRPCRetry(t, err)
			if s.PIIScrubStats().WalkFailures != 1 || len(piiRows(s)) != 0 {
				t.Fatal("expected one walk failure and no stored rows")
			}
		})
	}
}

func TestPIIScrubUnauthenticated(t *testing.T) {
	s := New(Config{}, nil, nil, NoopUsageEmitter{}, NoopMetering{}, WithPIIScrub(piiEnforce))
	ct := "application/x-protobuf"
	req := httptest.NewRequest(http.MethodPost, "/v1/traces",
		bytes.NewReader(piiBody(t, ct, piiTracesWith("fi.project_id", piiOnProject))))
	req.Header.Set("Content-Type", ct)
	rec := httptest.NewRecorder()
	s.handleHTTPTraces(rec, req)
	piiDecodeResponse(t, ct, rec)
	piiAssertRawRow(t, piiRows(s)[piiOnProject][0])
}

func TestPIIScrubRequiresAuthenticatedRequest(t *testing.T) {
	for _, mode := range []PIIScrubMode{PIIScrubOff, PIIScrubEnforce} {
		r := &piiTestResolver{}
		s := piiHTTPServer(t, r, PIIScrubConfig{Mode: mode})
		ct := "application/x-protobuf"
		req := httptest.NewRequest(http.MethodPost, "/v1/traces", bytes.NewReader(piiBody(t, ct, piiTraces("pii-on"))))
		req.Header.Set("Content-Type", ct)
		rec := httptest.NewRecorder()
		s.auth.HTTPMiddleware(http.HandlerFunc(s.handleHTTPTraces)).ServeHTTP(rec, req)
		if rec.Code != http.StatusUnauthorized || r.reads.Load() != 0 || len(piiRows(s)) != 0 {
			t.Fatalf("mode %s: unauthenticated request reached ingest", mode)
		}
	}
}

func TestPIIIngestionHoldSkipsSettings(t *testing.T) {
	r := &piiTestResolver{}
	r.readErr.Store(true)
	s := piiHTTPServer(t, r, piiEnforce)
	td := piiTraces("pii-on", "pii-off")
	td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().PutStr("fi.usage.contribution", "explicit")
	ct := "application/x-protobuf"
	resp := piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, td)))
	if resp.PartialSuccess().RejectedSpans() != 2 || r.reads.Load() != 0 || len(piiRows(s)) != 0 {
		t.Fatal("held request did not take the hold path before the settings lookup")
	}
}

func TestPIINeverReadWithDeletedIsRetryable(t *testing.T) {
	batch := func() ptrace.Traces { return piiTraces("pii-unknown", "pii-deleted") }
	check := func(t *testing.T, s *Server) {
		t.Helper()
		if len(piiRows(s)) != 0 || s.PIIScrubStats().DroppedSpans != 0 || s.PIIScrubStats().NeverReadRefusals != 1 {
			t.Fatal("retryable batch stored rows, counted drops or missed the refusal")
		}
		if s.PIIScrubProjectStats(piiUnknownProject).Refusals != 1 || s.PIIScrubProjectStats(piiDeletedProject).Refusals != 0 {
			t.Fatal("only the project without a reading should account for the refusal")
		}
	}
	t.Run("http", func(t *testing.T) {
		s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
		const ct = "application/x-protobuf"
		rec := piiPost(s, ct, piiBody(t, ct, batch()))
		if rec.Code != http.StatusServiceUnavailable || rec.Header().Get("Retry-After") != "5" {
			t.Fatal("expected HTTP 503 with a five-second retry interval")
		}
		check(t, s)
	})
	t.Run("grpc", func(t *testing.T) {
		a := piiTestAuth(t, &piiTestResolver{})
		s, conn, _ := startGRPCServer(t, Config{}, func(s *Server) {
			attachRealAuth(s, a)
			s.usage = NoopUsageEmitter{}
			s.pii.cfg = piiEnforce
		})
		ctx, cancel := context.WithTimeout(withKeys(context.Background()), 10*time.Second)
		defer cancel()
		_, err := ptraceotlp.NewGRPCClient(conn).Export(ctx, ptraceotlp.NewExportRequestFromTraces(batch()))
		piiAssertGRPCRetry(t, err)
		check(t, s)
	})
}

func TestPIIDeletedProjectIsPermanentPartialSuccess(t *testing.T) {
	s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
	ct := "application/x-protobuf"
	resp := piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, piiTraces("pii-deleted"))))
	if resp.PartialSuccess().RejectedSpans() != 1 || len(piiRows(s)) != 0 || s.PIIScrubProjectStats(piiDeletedProject).DroppedSpans != 1 {
		t.Fatal("confirmed absent project was not reported as a permanent drop")
	}
}

func TestPIIRoutingAndDeletedProjectPartialSuccess(t *testing.T) {
	for _, transport := range []string{"application/x-protobuf", "application/json", "grpc"} {
		t.Run(transport, func(t *testing.T) {
			td := piiTraces("pii-off", "pii-deleted", "pii-deleted")
			s, resp := piiAcceptedExport(t, transport, td, func(s *Server) {
				s.router = restartRouter(func(_ context.Context, _ string, td ptrace.Traces, _ *auth.ResolveResult) (auth.RouteOutcome, error) {
					before := td.SpanCount()
					td.ResourceSpans().RemoveIf(func(rs ptrace.ResourceSpans) bool {
						name, ok := rs.Resource().Attributes().Get("project_name")
						return ok && name.Str() == "pii-off"
					})
					return auth.RouteOutcome{Dropped: map[string]int{"no_agent": before - td.SpanCount()}}, nil
				})
			})
			partial := resp.PartialSuccess()
			if partial.RejectedSpans() != 3 || !strings.Contains(partial.ErrorMessage(), "no_agent=1") ||
				!strings.Contains(partial.ErrorMessage(), piiPartialMessage) || strings.Contains(partial.ErrorMessage(), piiSecret) {
				t.Fatalf("expected both rejection reasons for three spans, got %d rejections", partial.RejectedSpans())
			}
			totals, projects := s.PIIScrubMetrics()
			if totals.DroppedSpans != 2 || totals.Refusals != 0 || projects[piiDeletedProject].DroppedSpans != 2 || len(piiRows(s)) != 0 {
				t.Fatal("expected two PII drops for the deleted project, no refusal and no stored rows")
			}
		})
	}
}

func TestPIIOutOfScopeRestartsAuthentication(t *testing.T) {
	for _, transport := range []string{"application/x-protobuf", "application/json", "grpc"} {
		for _, project := range []string{piiOnProject, piiOffProject} {
			t.Run(transport+"/"+project, func(t *testing.T) {
				var reads atomic.Int64
				meter := &restartMeter{}
				s, resp := piiAcceptedExport(t, transport, piiTraces("pii-on", "pii-off"), func(s *Server) {
					s.metering = meter
					s.pii.settings = func(ctx context.Context, ck string, result *auth.ResolveResult, ids []string) map[string]auth.PIIReading {
						if reads.Add(1) == 1 {
							readings := map[string]auth.PIIReading{
								piiOnProject:  {State: auth.PIIFresh, Enabled: true},
								piiOffProject: {State: auth.PIIFresh},
							}
							readings[project] = auth.PIIReading{State: auth.PIIOutOfScope, Enabled: project == piiOnProject}
							return readings
						}
						return s.auth.ProjectPIIRedactions(ctx, ck, result, ids)
					}
				})
				// A settings-only retry wouldn't recheck the authenticated quota.
				if reads.Load() != 2 || !slices.Equal(meter.scopes(), []string{calOrg, calOrg}) {
					t.Fatal("scope change did not restart authentication exactly once")
				}
				rows := piiRows(s)
				if resp.PartialSuccess().RejectedSpans() != 0 || len(rows[piiOnProject]) != 1 || len(rows[piiOffProject]) != 1 {
					t.Fatal("restart did not store exactly one row per project")
				}
				piiAssertScrubbedRow(t, rows[piiOnProject][0])
				piiAssertRawRow(t, rows[piiOffProject][0])
				if st := s.PIIScrubStats(); st.ScrubbedSpans != 1 || st.Refusals != 0 || st.DroppedSpans != 0 {
					t.Fatal("only the accepted attempt should contribute to the PII totals")
				}
			})
		}
	}
}

func TestPIIUnknownActionRedacts(t *testing.T) {
	s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
	td := piiTracesWith(piiProjectIDAttr, piiOffProject)
	var out piiOutcome
	if err := s.applyPII(td, nil, &out); err != nil {
		t.Fatal("walk failed")
	}
	if out.project(piiOffProject).ScrubbedSpans != 1 || strings.Contains(td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Status().Message(), piiSecret) {
		t.Fatal("missing action did not redact")
	}
}

// The near-limit batch must be redacted in full with either phone matcher.
// Each matcher runs on the log fields it was written for: any eight-digit
// counter is a superset phone shape, while the parity matcher needs numbers
// that are valid in a default region.
func TestPIIFullSizeBenignBatch(t *testing.T) {
	t.Parallel()
	t.Run("superset", func(t *testing.T) {
		t.Parallel()
		checkPIIFullSizeBenignBatch(t, piiscrub.PhoneSuperset)
	})
	t.Run("parity", func(t *testing.T) {
		t.Parallel()
		checkPIIFullSizeBenignBatch(t, piiscrub.PhoneParity)
	})
}

func checkPIIFullSizeBenignBatch(t *testing.T, phone piiscrub.PhoneMatcher) {
	parity := phone == piiscrub.PhoneParity
	const spanCount, turns = 8192, 5
	td := ptrace.NewTraces()
	rs := td.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr(piiProjectIDAttr, piiOnProject)
	spans := rs.ScopeSpans().AppendEmpty().Spans()
	spans.EnsureCapacity(spanCount)
	// Each distinct review includes six namespace separators and two numeric
	// log fields: 65,536 candidates even before ordinary contact details. The
	// reference redacts these shapes; none should cause a whole-leaf refusal.
	// For the parity matcher the log fields hold North American numbers with
	// their country code, and partition ids follow a letter, which that
	// matcher rejects before parsing, so they cost nothing.
	const rust = `use std::collections::HashMap;
use std::sync::Mutex;

pub struct Index {
    partitions: Mutex<HashMap<String, String>>,
}

impl Index {
    pub fn lookup(&self, key: &str) -> Option<String> {
        let partitions = self.partitions.lock().expect("index lock poisoned");
        partitions.get(key).cloned()
    }

    pub fn replace_if_present(&self, key: &str, value: String) -> bool {
        let mut partitions = self.partitions.lock().expect("index lock poisoned");
        match partitions.get_mut(key) {
            Some(slot) => {
                *slot = value;
                true
            }
            None => false,
        }
    }
}
`
	const cpp = `std::optional<std::string> lookup(const Index& index, const Key& key) {
    auto it = index.find(key);
    if (it == index.end()) return {};
    return it->second;
}

bool replace_if_present(Index& index, const Key& key, const Value& replacement) {
    // Do not insert a default entry on a miss. Readers distinguish a missing
    // key from one that was explicitly assigned an empty value.
    auto it = index.find(key);
    if (it == index.end()) return false;
    it->second = replacement;
    return true;
}
`
	turn := func(i, j int, redacted bool) string {
		id := strconv.Itoa(i)
		if parity {
			id = "p" + id
		}
		switch j {
		case 0:
			return "Review the indexing change for partition " + id + ". Check the missing-key case and summarize the test coverage."
		case 1, 2:
			source := rust
			if j == 2 {
				source = cpp
			}
			if redacted {
				source = strings.ReplaceAll(source, "::", "<IP_ADDRESS>")
			}
			return "// partition " + id + "\n" + source
		case 3:
			if !parity {
				read, elapsed := strconv.Itoa(16_000_000+i), strconv.Itoa(32_000_000+i)
				if redacted {
					read, elapsed = "<PHONE_NUMBER>", "<PHONE_NUMBER>"
				}
				return "partition=" + id + " operation=index bytes_read=" + read + " elapsed_ns=" + elapsed + " status=ok"
			}
			// 1-212-555-xxxx and 1-415-555-xxxx for every i below 10,000. The
			// labels are 11 bytes shorter than the superset's, which offsets
			// the longer numbers and ids: every span, and so the body size, is
			// the same in both fixtures.
			from, to := strconv.Itoa(12_125_550_000+i), strconv.Itoa(14_155_550_000+i)
			if redacted {
				from, to = "<PHONE_NUMBER>", "<PHONE_NUMBER>"
			}
			return "partition=" + id + " operation=transfer from=" + from + " to=" + to + " status=ok"
		default:
			return "The lookup returns an empty result for a missing key. Add a regression test before shipping partition " + id + "."
		}
	}
	// Include a shared system prompt as well as the uncached review turns.
	const instruction = "Check the implementation against the caller's contract and explain any changes needed. "
	promptBytes := 1830
	for j := range turns {
		promptBytes -= len(turn(0, j, false))
	}
	prompt := strings.Repeat(instruction, promptBytes/len(instruction))
	for i := range spanCount {
		sp := spans.AppendEmpty()
		sp.SetName("llm.call")
		sp.SetSpanID(piiGoldenSpanID(i))
		sp.SetTraceID(piiGoldenTraceID(i))
		sp.Attributes().PutStr("prompt", prompt)
		messages := sp.Attributes().PutEmptySlice("input.value")
		for j := range turns {
			text := turn(i, j, false)
			if i%20 == 0 && j == 0 {
				text += " contact qa@example.org or call 2025550142"
			}
			messages.AppendEmpty().SetStr(text)
		}
	}
	body := piiBody(t, "application/x-protobuf", td)
	if size := len(body); size < defaultMaxBodyBytes*9/10 || size > defaultMaxBodyBytes {
		t.Fatalf("expected a near-limit protobuf request, got %d bytes", size)
	}
	// The same batch followed by three small redacting projects. Each would
	// otherwise hold back a reserve that the batch needs.
	withSmall := ptrace.NewTraces()
	td.CopyTo(withSmall)
	smallProjects := []string{piiOffProject, piiUnknownProject, piiDeletedProject}
	var smallLists []pcommon.Slice
	for _, id := range smallProjects {
		rs := withSmall.ResourceSpans().AppendEmpty()
		rs.Resource().Attributes().PutStr(piiProjectIDAttr, id)
		sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
		smallLists = append(smallLists, piiContactList(sp.Attributes(), 1))
	}
	// Exercise the receiver's real wire-shape and work admission checks, but
	// keep the scrubbed pdata here to compare every leaf, not just counters.
	s := New(Config{IngestBudgetMiB: 512}, nil, nil, NoopUsageEmitter{}, NoopMetering{})
	s.pii.cfg.PhoneMatcher = phone
	held, rej := s.leaseWork(t.Context(), body, false)
	if rej != nil {
		t.Fatalf("fixture was not admitted: %s", rej.reason)
	}
	defer held.work.release()
	defer held.rows.release()
	var out piiOutcome
	if err := s.applyPII(td, map[string]piiAction{piiOnProject: piiRedact}, &out); err != nil {
		t.Fatal("walk failed")
	}
	if partial := s.acceptedExportResponse(&preparedExport{pii: out}).PartialSuccess(); partial.RejectedSpans() != 0 || partial.ErrorMessage() != "" {
		t.Fatal("benign batch produced an export warning or rejection")
	}
	if st := out.project(piiOnProject); st.ScrubbedSpans != spanCount || st.UnscannableValues != 0 || st.BudgetMasks != 0 || st.ValueCapMasks != 0 {
		t.Fatalf("unexpected full-batch counts: %+v", st)
	}
	checkLeaves := func(spans ptrace.SpanSlice) {
		t.Helper()
		for i := range spanCount {
			attrs := spans.At(i).Attributes()
			if p, ok := attrs.Get("prompt"); !ok || p.Str() != prompt {
				t.Fatalf("span %d: clean prompt changed", i)
			}
			v, ok := attrs.Get("input.value")
			if !ok || v.Type() != pcommon.ValueTypeSlice || v.Slice().Len() != turns {
				t.Fatalf("span %d: message list changed shape", i)
			}
			for j := range turns {
				want := turn(i, j, true)
				if i%20 == 0 && j == 0 {
					want += " contact <EMAIL_ADDRESS> or call <PHONE_NUMBER>"
				}
				if v.Slice().At(j).Str() != want {
					t.Fatalf("span %d turn %d: expected text or contact token not retained", i, j)
				}
			}
		}
	}
	checkLeaves(spans)

	// With four redacting projects each reserve is 5,000 units. The small
	// projects scan first and return what they did not use, so the batch can
	// still draw on everything they left.
	actions := map[string]piiAction{piiOnProject: piiRedact}
	for _, id := range smallProjects {
		actions[id] = piiRedact
	}
	var shared piiOutcome
	if err := s.applyPII(withSmall, actions, &shared); err != nil {
		t.Fatal("walk failed")
	}
	for id := range actions {
		if st := shared.project(id); st.UnscannableValues != 0 || st.BudgetMasks != 0 || st.ValueCapMasks != 0 {
			t.Fatalf("project %s: values masked although total demand is within the request limit", id)
		}
	}
	if shared.project(piiOnProject).ScrubbedSpans != spanCount {
		t.Fatal("the batch was not fully walked")
	}
	for _, list := range smallLists {
		if list.Len() != 1 || list.At(0).Str() != "a;<EMAIL_ADDRESS>;" {
			t.Fatal("a small project's contact was not redacted")
		}
	}
	checkLeaves(withSmall.ResourceSpans().At(0).ScopeSpans().At(0).Spans())
}

const piiTestContact = "qa@example.org"

// Append uncached texts with a known number of email candidates, each below
// the per-value cap. Letter prefixes distinguish blocks without adding PII.
func piiContactList(attrs pcommon.Map, count int) pcommon.Slice {
	list := attrs.PutEmptySlice("message.turns")
	for i := 0; count > 0; i++ {
		n := min(count, 5000)
		list.AppendEmpty().SetStr(string(rune('a'+i)) + ";" + strings.Repeat(piiTestContact+";", n))
		count -= n
	}
	return list
}

// piiFiller is candidate-free text: no digits, no "@", ":", ".", "-" or "_".
const piiFiller = "plain notes "

func TestPIIFindingBudgetAcrossProjects(t *testing.T) {
	t.Run("uneven demand", func(t *testing.T) { checkPIIProjectBudget(t, 70_000, 5_000, 0, 0) })
	t.Run("small first", func(t *testing.T) { checkPIIProjectBudget(t, 80_000, 10_000, 0, 2) })
	// 1,200,000 bytes of filler give the project with 10,000 candidates more
	// text to scan (1,350,004 bytes) than the one with 80,000 (1,200,032), so
	// it is scanned last. Its reserve must still cover all of its candidates.
	t.Run("later reserve", func(t *testing.T) { checkPIIProjectBudget(t, 80_000, 10_000, 2, 2) })
}

// checkPIIProjectBudget scans two redacting projects: each reserves 10,000
// units and 60,000 are shared. The later project in the request also has
// fillerValues candidate-free values of 600,000 bytes. Callers pass 0, or 2
// so that it has more text to scan than the first project and is walked
// second; one value would not be enough for the 80,000-candidate case.
func checkPIIProjectBudget(t *testing.T, firstCandidates, laterCandidates, fillerValues, firstMaskedBlocks int) {
	t.Helper()
	s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
	w := &piiCountingWalk{}
	s.pii.walk = w.walk
	td := ptrace.NewTraces()
	// Neither an empty project nor an empty group of a participating project
	// should be walked; only distinct projects with spans need a share.
	for _, id := range []string{piiUnknownProject, piiOnProject} {
		rs := td.ResourceSpans().AppendEmpty()
		rs.Resource().Attributes().PutStr(piiProjectIDAttr, id)
		rs.ScopeSpans().AppendEmpty()
	}
	span := func(project string) pcommon.Map {
		rs := td.ResourceSpans().AppendEmpty()
		rs.Resource().Attributes().PutStr(piiProjectIDAttr, project)
		return rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty().Attributes()
	}
	first := piiContactList(span(piiOnProject), firstCandidates)
	laterAttrs := span(piiOffProject)
	second := piiContactList(laterAttrs, laterCandidates)
	// 600,000 bytes each, within the scan length limit. A distinct final
	// letter keeps the scan order estimate from counting a repeat only once.
	base := strings.Repeat(piiFiller, 50_000)
	fillers := make([]string, fillerValues)
	for i := range fillers {
		fillers[i] = base[:len(base)-1] + string(rune('a'+i))
	}
	fill := laterAttrs.PutEmptySlice("output.value")
	for _, filler := range fillers {
		fill.AppendEmpty().SetStr(filler)
	}
	piiContactList(span(piiDeletedProject), 1)
	s.pii.settings = func(_ context.Context, _ string, _ *auth.ResolveResult, ids []string) map[string]auth.PIIReading {
		if !slices.Equal(ids, []string{piiOnProject, piiOffProject, piiDeletedProject}) {
			t.Fatal("expected settings lookup only for projects with spans")
		}
		return map[string]auth.PIIReading{
			piiOnProject:      {State: auth.PIIFresh, Enabled: true},
			piiOffProject:     {State: auth.PIIStale, Age: time.Hour},
			piiDeletedProject: {State: auth.PIINeverRead, Deleted: true},
		}
	}
	out, err := s.scrubPII(t.Context(), "", &auth.ResolveResult{}, td)
	// The project with less text to scan is walked first.
	order := []string{piiOffProject, piiOnProject}
	if fillerValues > 0 {
		order = []string{piiOnProject, piiOffProject}
	}
	if err != nil || !slices.Equal(w.walked(), order) {
		t.Fatal("expected only the two nonempty redacting groups to be walked, less text to scan first")
	}
	checkBlocks := func(list pcommon.Slice, masked int) {
		t.Helper()
		for i := range list.Len() {
			want := piiscrub.UnscannableValue
			if i < list.Len()-masked {
				want = string(rune('a'+i)) + ";" + strings.Repeat("<EMAIL_ADDRESS>;", 5000)
			}
			if list.At(i).Str() != want {
				t.Fatalf("unexpected redaction for block %d of %d", i+1, list.Len())
			}
		}
	}
	checkBlocks(first, firstMaskedBlocks)
	checkBlocks(second, 0)
	for i := range fill.Len() {
		if fill.At(i).Str() != fillers[i] {
			t.Fatalf("candidate-free filler value %d changed", i+1)
		}
	}
	refused := int64(firstMaskedBlocks)
	if a, b := out.project(piiOnProject), out.project(piiOffProject); a.BudgetMasks != refused || a.UnscannableValues != refused || b.BudgetMasks != 0 || b.UnscannableValues != 0 {
		t.Fatal("work-limit masks were not attributed to the first project")
	}
}

// piiProjectFixture fills one redacting project's resource group and span
// attributes, and returns a check of its scrubbed values.
type piiProjectFixture func(rs ptrace.ResourceSpans, attrs pcommon.Map) func(*testing.T)

// piiCheckSmallProjectFirst scans a large project needing more than 70,000
// candidates and a small one needing at most its 10,000 reserve, together at
// most 80,000, in both request orders. The two fit the request allowance only
// if the small project is scanned first and returns its unspent reserve:
// scanned first, or after a small project that kept its reserve, the large
// one would stop at 70,000.
func piiCheckSmallProjectFirst(t *testing.T, large, small piiProjectFixture) {
	t.Helper()
	piiCheckSmallProjectFirstWith(t, piiEnforce, large, small)
}

// piiCheckSmallProjectFirstWith is piiCheckSmallProjectFirst with the given
// scrub configuration.
func piiCheckSmallProjectFirstWith(t *testing.T, cfg PIIScrubConfig, large, small piiProjectFixture) {
	t.Helper()
	for _, largeFirst := range []bool{true, false} {
		name := "small first"
		if largeFirst {
			name = "large first"
		}
		t.Run(name, func(t *testing.T) {
			t.Parallel()
			s := piiHTTPServer(t, &piiTestResolver{}, cfg)
			w := &piiCountingWalk{}
			s.pii.walk = w.walk
			td := ptrace.NewTraces()
			var checks []func(*testing.T)
			add := func(id string, fixture piiProjectFixture) {
				rs := td.ResourceSpans().AppendEmpty()
				rs.Resource().Attributes().PutStr(piiProjectIDAttr, id)
				sp := rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
				checks = append(checks, fixture(rs, sp.Attributes()))
			}
			if largeFirst {
				add(piiOnProject, large)
				add(piiOffProject, small)
			} else {
				add(piiOffProject, small)
				add(piiOnProject, large)
			}
			var out piiOutcome
			actions := map[string]piiAction{piiOnProject: piiRedact, piiOffProject: piiStaleRedact}
			if err := s.applyPII(td, actions, &out); err != nil {
				t.Fatal("walk failed")
			}
			if !slices.Equal(w.walked(), []string{piiOffProject, piiOnProject}) {
				t.Fatal("the project with less text to scan was not scanned first")
			}
			for _, id := range []string{piiOnProject, piiOffProject} {
				if st := out.project(id); st.ScrubbedSpans != 1 || st.BudgetMasks != 0 || st.ValueCapMasks != 0 || st.UnscannableValues != 0 {
					t.Fatalf("project %s: values masked although total demand is within the request limit", id)
				}
			}
			for _, check := range checks {
				check(t)
			}
		})
	}
}

// piiContacts is a project whose message turns hold n email candidates.
func piiContacts(n int) piiProjectFixture {
	return func(_ ptrace.ResourceSpans, attrs pcommon.Map) func(*testing.T) {
		list := piiContactList(attrs, n)
		return func(t *testing.T) {
			t.Helper()
			for i := range list.Len() {
				if v := list.At(i).Str(); v == piiscrub.UnscannableValue || strings.Contains(v, piiTestContact) {
					t.Fatalf("contact block %d was not fully redacted", i+1)
				}
			}
		}
	}
}

func TestPIIReleasedReserveAcrossProjects(t *testing.T) {
	piiCheckSmallProjectFirst(t, piiContacts(75_000), piiContacts(1))
}

func TestPIIScanOrderCountsScannedNumbers(t *testing.T) {
	t.Parallel()
	// Each integer is a distinct 11-digit leaf that the walk scans as text.
	// It costs one phone candidate and no other, so the large project needs
	// 75,000 candidates in 825,000 scanned bytes, against 17 for the contact.
	t.Run("superset", func(t *testing.T) {
		t.Parallel()
		checkPIIScanOrderCountsScannedNumbers(t, piiEnforce, 20_000_000_000)
	})
	// For the parity matcher each leaf is 1 and a North American number
	// (212-555-0100 to 212-562-5099), which the reference redacts.
	t.Run("parity", func(t *testing.T) {
		t.Parallel()
		cfg := PIIScrubConfig{Mode: PIIScrubEnforce, PhoneMatcher: piiscrub.PhoneParity}
		checkPIIScanOrderCountsScannedNumbers(t, cfg, 12_125_550_100)
	})
}

func checkPIIScanOrderCountsScannedNumbers(t *testing.T, cfg PIIScrubConfig, firstNumber int64) {
	const numbers = 75_000
	large := func(_ ptrace.ResourceSpans, attrs pcommon.Map) func(*testing.T) {
		list := attrs.PutEmptySlice("input.value")
		list.EnsureCapacity(numbers)
		for i := range numbers {
			list.AppendEmpty().SetInt(firstNumber + int64(i))
		}
		return func(t *testing.T) {
			t.Helper()
			for i := range list.Len() {
				if v := list.At(i); v.Type() != pcommon.ValueTypeStr || v.Str() != "<PHONE_NUMBER>" {
					t.Fatalf("number %d was not redacted", i+1)
				}
			}
		}
	}
	piiCheckSmallProjectFirstWith(t, cfg, large, piiContacts(1))
}

func TestPIIScanOrderIgnoresUnscannedAttributes(t *testing.T) {
	// The walk does not scan attributes outside the content rule, so 2 MiB
	// of them must not place the small project after the large one, whose
	// 75,000 candidates are in 1,125,030 scanned bytes.
	small := func(rs ptrace.ResourceSpans, attrs pcommon.Map) func(*testing.T) {
		notes := strings.Repeat("x", 1<<20)
		rs.Resource().Attributes().PutStr("deployment.notes", notes)
		attrs.PutStr("deployment.notes", notes)
		check := piiContacts(1)(rs, attrs)
		return func(t *testing.T) {
			t.Helper()
			check(t)
			for _, m := range []pcommon.Map{rs.Resource().Attributes(), attrs} {
				if v, ok := m.Get("deployment.notes"); !ok || v.Str() != notes {
					t.Fatal("an attribute outside the content rule was changed")
				}
			}
		}
	}
	piiCheckSmallProjectFirst(t, piiContacts(75_000), small)
}

func TestPIIScanOrderCountsRepeatedTextOnce(t *testing.T) {
	// The small project repeats one 5,000-contact block (75,002 bytes) 20
	// times. Its cache scans and charges the block once, so it needs 5,000
	// candidates and must go before 72,000 distinct contacts in 1,080,030
	// bytes, although its values hold 1,500,040 bytes.
	const repeats = 20
	block := "a;" + strings.Repeat(piiTestContact+";", 5000)
	want := "a;" + strings.Repeat("<EMAIL_ADDRESS>;", 5000)
	small := func(_ ptrace.ResourceSpans, attrs pcommon.Map) func(*testing.T) {
		list := attrs.PutEmptySlice("message.turns")
		for range repeats {
			list.AppendEmpty().SetStr(block)
		}
		return func(t *testing.T) {
			t.Helper()
			for i := range list.Len() {
				if list.At(i).Str() != want {
					t.Fatalf("repeated block %d was not redacted", i+1)
				}
			}
		}
	}
	piiCheckSmallProjectFirst(t, piiContacts(72_000), small)
}

func TestPIICanceledWaitIsNotASettingsRefusal(t *testing.T) {
	s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
	ctx, cancel := context.WithCancel(t.Context())
	defer cancel()
	s.pii.settings = func(context.Context, string, *auth.ResolveResult, []string) map[string]auth.PIIReading {
		cancel()
		return map[string]auth.PIIReading{piiOnProject: {State: auth.PIINeverRead}}
	}
	_, err := s.scrubPII(ctx, "", &auth.ResolveResult{}, piiTracesWith(piiProjectIDAttr, piiOnProject))
	if !errors.Is(err, context.Canceled) || s.PIIScrubStats().Refusals != 0 {
		t.Fatal("cancellation was classified as a project settings refusal")
	}
}

func TestPIIOutcomeNotCountedWhenEnqueueRefuses(t *testing.T) {
	s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
	s.closeAdmission()
	ct := "application/x-protobuf"
	rec := piiPost(s, ct, piiBody(t, ct, piiTraces("pii-on", "pii-unknown")))
	if rec.Code != http.StatusServiceUnavailable {
		t.Fatalf("refused enqueue status = %d", rec.Code)
	}
	if got := s.PIIScrubStats(); got.ScrubbedSpans != 0 || got.DroppedSpans != 0 {
		t.Fatal("a refused enqueue published an outcome")
	}
}

func TestMalformedExportDoesNotReportValues(t *testing.T) {
	var logs bytes.Buffer
	s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce, WithLogger(slog.New(slog.NewTextHandler(&logs, nil))))
	body := []byte(`{"resourceSpans":[{"resource":{"attributes":[{"key":"input.value","value":{"bytesValue":"!` + piiSecret + `"}}]}}]}`)
	rec := piiPost(s, "application/json", body)
	if rec.Code != http.StatusBadRequest || !strings.Contains(rec.Body.String(), "could not decode OTLP request") {
		t.Fatalf("malformed response did not contain the generic diagnostic (status %d)", rec.Code)
	}
	if !strings.Contains(logs.String(), "byte_offset=") || !strings.Contains(logs.String(), "error_class=json_decode") {
		t.Fatal("missing decoder diagnostic")
	}
	if strings.Contains(logs.String(), piiSecret) || strings.Contains(rec.Body.String(), piiSecret) {
		t.Fatal("decoder diagnostic included request content")
	}
}

// One candidate in the input and the remaining allowance in message turns.
// The next resource of the same project sees the exhausted budget and cache.
func piiBudgetTraces() ptrace.Traces {
	td := piiTraces("pii-on", "pii-on")
	first := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0)
	cached := "pk-test-" + strings.Repeat("a", 20)
	first.Attributes().PutStr("input.value", cached)
	first.Attributes().PutStr("output.value", "completed")
	piiContactList(first.Attributes(), recognize.MaxRequestFindings-1)
	first.Status().SetMessage(cached)
	first.Events().At(0).Attributes().PutStr("error.type", "completed")
	last := td.ResourceSpans().At(1).ScopeSpans().At(0).Spans().At(0)
	last.Attributes().PutStr("output.value", "completed")
	last.Status().SetMessage(cached)
	last.Events().At(0).Attributes().PutStr("error.type", "new clean text")
	return td
}

func piiCheckBudgetExport(t *testing.T, s *Server, resp ptraceotlp.ExportResponse) {
	t.Helper()
	partial := resp.PartialSuccess()
	if partial.RejectedSpans() != 0 || partial.ErrorMessage() != piiWorkLimitNotice {
		t.Fatal("expected a fixed work-limit warning with no rejected spans")
	}
	totals, projects := s.PIIScrubMetrics()
	if totals.BudgetMasks != 1 || totals.ValueCapMasks != 0 || totals.UnscannableValues != 1 || projects[piiOnProject].BudgetMasks != 1 {
		t.Fatal("expected one budget mask in the accepted export metrics")
	}
	rows := piiRows(s)[piiOnProject]
	if len(rows) != 2 {
		t.Fatal("work-limit warning did not accept both rows")
	}
	if rows[0]["input"] != "<API_KEY>" || rows[1]["input"] != piiscrub.UnscannableValue || rows[1]["output"] != "completed" || rows[1]["status_message"] != "<API_KEY>" {
		t.Fatal("budget mask or cached results did not reach the expected columns")
	}
	if event, _ := rows[1]["span_events"].(string); !strings.Contains(event, "new clean text") {
		t.Fatal("uncached clean event value was not retained after exhaustion")
	}
}

func TestPIILargeAttributeMapDropsOnlyChangedMetadataNames(t *testing.T) {
	var logs bytes.Buffer
	s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce, WithLogger(slog.New(slog.NewTextHandler(&logs, nil))))
	td := piiTraces("pii-on", "pii-second")
	attrs := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes()
	attrs.PutStr("user.metadata.first@example.org", "first-omitted-value")
	attrs.PutStr("user.metadata.note", "reader@example.org")
	for i := 0; attrs.Len() < 4096; i++ {
		attrs.PutStr("label."+strconv.Itoa(i), "kept")
	}
	attrs.PutStr("user.metadata.last@example.org", "last-omitted-value")
	const ct = "application/x-protobuf"
	resp := piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, td)))
	rows := piiRows(s)
	if resp.PartialSuccess().RejectedSpans() != 0 || len(rows[piiOnProject]) != 1 || len(rows[piiSecondProject]) != 1 {
		t.Fatal("a metadata rename must not reject either project's span")
	}
	stored, _ := rows[piiOnProject][0]["attrs_string"].(map[string]string)
	if stored["label.0"] != "kept" || stored["user.metadata.note"] != "<EMAIL_ADDRESS>" {
		t.Error("unchanged names must retain their scrubbed values")
	}
	for key, value := range stored {
		if (strings.HasPrefix(key, "user.metadata.") && key != "user.metadata.note") || strings.Contains(value, "omitted-value") {
			t.Fatal("stored an entry that needed a rename")
		}
	}
	log := logs.String()
	if !strings.Contains(log, "event=pii_metadata_name_limit dropped_entries=2") || strings.Contains(log, "@example.org") || strings.Contains(log, "omitted-value") {
		t.Error("expected a counted metadata drop log without attribute names or values")
	}
	// The count is also kept in the scrub stats, not only in a sampled log.
	if got := s.PIIScrubProjectStats(piiOnProject).DroppedMetadata; got != 2 || s.PIIScrubStats().DroppedMetadata != 2 {
		t.Errorf("dropped metadata stats = %d, want 2", got)
	}
}

func TestPIIValueCapWarningAndSampledLog(t *testing.T) {
	var logs bytes.Buffer
	s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce, WithLogger(slog.New(slog.NewTextHandler(&logs, nil))))
	td := piiTraces("pii-on", "pii-deleted")
	sp := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0)
	overCap := strings.Repeat(piiTestContact+";", 10_001)
	sp.Attributes().PutStr("output.value", overCap)
	sp.Status().SetMessage(overCap) // the cached marker is another value_cap mask
	const ct = "application/json"
	body := piiBody(t, ct, td)
	for range 2 {
		partial := piiDecodeResponse(t, ct, piiPost(s, ct, body)).PartialSuccess()
		if partial.RejectedSpans() != 1 || partial.ErrorMessage() != piiPartialMessage+"; "+piiWorkLimitNotice {
			t.Fatal("expected both the settings rejection and the work-limit warning")
		}
	}
	if st := s.PIIScrubStats(); st.ValueCapMasks != 4 || st.BudgetMasks != 0 || st.UnscannableValues != 4 {
		t.Fatalf("unexpected value-cap counts: %+v", st)
	}
	rows := piiRows(s)[piiOnProject]
	if len(rows) != 2 {
		t.Fatal("value-cap warning did not accept both redacted rows")
	}
	for _, row := range rows {
		if row["output"] != piiscrub.UnscannableValue || row["status_message"] != piiscrub.UnscannableValue {
			t.Fatal("value above candidate cap was not masked on every occurrence")
		}
	}
	if strings.Count(logs.String(), "event=pii_redaction_work_limit") != 1 || strings.Contains(logs.String(), piiTestContact) || strings.Contains(logs.String(), piiSecret) {
		t.Fatal("expected one sampled work-limit log without request values")
	}
}

func TestPIIAuthRestartRedactsBatchWithinLimit(t *testing.T) {
	s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
	td := piiTraces("pii-on")
	sp := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0)
	sp.Attributes().PutStr("input.value", piiTestContact)
	sp.Status().SetMessage(piiTestContact)
	sp.Events().At(0).Attributes().PutStr("error.type", piiTestContact)
	piiContactList(sp.Attributes(), recognize.MaxRequestFindings/2)

	// Each walk needs 40,000 candidates for message turns plus the contact
	// in input.value. Both attempts should fully redact every turn.
	walks := 0
	s.pii.walk = func(rs ptrace.ResourceSpans, c *piiscrub.Cache) (piiscrub.ResourceStats, error) {
		walks++
		st, err := piiscrub.ScrubResourceSpansWithStats(rs, c)
		turns, _ := rs.ScopeSpans().At(0).Spans().At(0).Attributes().Get("message.turns")
		for i := range turns.Slice().Len() {
			want := string(rune('a'+i)) + ";" + strings.Repeat("<EMAIL_ADDRESS>;", 5000)
			if turns.Slice().At(i).Str() != want {
				t.Fatalf("attempt %d: incomplete redaction in block %d", walks, i)
			}
		}
		if walks == 1 {
			s.auth.InvalidateKey(auth.CacheKey("k", "s"))
		}
		return st, err
	}
	const ct = "application/x-protobuf"
	partial := piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, td))).PartialSuccess()
	if walks != 2 || partial.ErrorMessage() != "" || partial.RejectedSpans() != 0 {
		t.Fatal("expected one restart and no partial success warning")
	}
	if st := s.PIIScrubStats(); st.ScrubbedSpans != 1 || st.UnscannableValues != 0 || st.BudgetMasks != 0 {
		t.Fatal("only the accepted attempt should publish counts")
	}
}

func TestPIICandidateWorkBoundAcrossAuthRestarts(t *testing.T) {
	s := piiHTTPServer(t, &piiTestResolver{}, piiEnforce)
	td := piiTraces("pii-on")
	sp := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0)
	sp.Status().SetMessage("completed")
	sp.Events().At(0).Attributes().PutStr("error.type", "completed")
	blocks := sp.Attributes().PutEmptySlice("input.value")
	const perBlock = 10_000
	const fullBlocks = recognize.MaxRequestFindings / perBlock
	input, tokenized := strings.Repeat("::,", perBlock), strings.Repeat("<IP_ADDRESS>,", perBlock)
	for i := range fullBlocks {
		blocks.AppendEmpty().SetStr(input + strings.Repeat(" ", i)) // distinct cache keys
	}
	blocks.AppendEmpty().SetStr(piiTestContact) // candidate 80,001

	walks := 0
	s.pii.walk = func(rs ptrace.ResourceSpans, c *piiscrub.Cache) (piiscrub.ResourceStats, error) {
		walks++
		if walks > 2 {
			t.Fatal("a second authentication restart started another scan")
		}
		st, err := piiscrub.ScrubResourceSpansWithStats(rs, c)
		v, _ := rs.ScopeSpans().At(0).Spans().At(0).Attributes().Get("input.value")
		for i := range fullBlocks {
			if v.Slice().At(i).Str() != tokenized+strings.Repeat(" ", i) {
				t.Fatalf("attempt %d did not admit the full block %d", walks, i)
			}
		}
		if v.Slice().At(fullBlocks).Str() != piiscrub.UnscannableValue || c.MaskedByBudget() != 1 {
			t.Fatalf("attempt %d did not mask the first candidate beyond its limit", walks)
		}
		s.auth.InvalidateKey(auth.CacheKey("k", "s"))
		return st, err
	}
	const ct = "application/x-protobuf"
	rec := piiPost(s, ct, piiBody(t, ct, td))
	if walks != 2 || rec.Code != http.StatusServiceUnavailable || len(piiRows(s)) != 0 || s.PIIScrubStats().BudgetMasks != 0 {
		t.Fatal("losing both authentication generations must refuse the export after two bounded scans")
	}
}

func TestPIIBudgetWarningGRPC(t *testing.T) {
	s, resp := piiAcceptedExport(t, "grpc", piiBudgetTraces(), func(*Server) {})
	piiCheckBudgetExport(t, s, resp)
}

// The HTTP budget warning also exercises the storage failure path: both
// canonical and curated dead letters must get the marker rather than input.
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
	resp := piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, piiBudgetTraces())))
	piiCheckBudgetExport(t, s, resp)
	masked := piiRows(s)[piiOnProject][1]
	spanID, _ := masked["id"].(string)
	traceID, _ := masked["trace_id"].(string)
	s.drainNow(context.Background())

	for _, tc := range []struct{ path, id string }{{dl, spanID}, {filepath.Join(dir, "curated_dl.jsonl"), traceID}} {
		b, err := os.ReadFile(tc.path)
		if err != nil {
			t.Fatalf("could not read dead-letter file %s", filepath.Base(tc.path))
		}
		if bytes.Contains(b, []byte(piiSecret)) || bytes.Contains(b, []byte("pk-test-")) || bytes.Contains(b, []byte(piiTestContact)) || !bytes.Contains(b, []byte("API_KEY")) {
			t.Fatal("dead letters contained original content or lost the redaction token")
		}
		matches := 0
		for _, line := range bytes.Split(bytes.TrimSpace(b), []byte{'\n'}) {
			var row struct{ ID, Input string }
			if err := json.Unmarshal(line, &row); err != nil {
				t.Fatal("invalid dead-letter row")
			}
			if row.ID == tc.id && row.Input == piiscrub.UnscannableValue {
				matches++
			}
		}
		if tc.id == "" || matches != 1 {
			t.Fatalf("expected the budget marker in the affected row's input in %s", filepath.Base(tc.path))
		}
	}
}

func TestAddPIIPartialSuccessKeepsProjectRejections(t *testing.T) {
	var s Server
	resp := s.acceptedExportResponse(&preparedExport{rejectedSpans: 2, pii: piiOutcome{rejectedSpans: 3}})
	partial := resp.PartialSuccess()
	if partial.RejectedSpans() != 5 || !strings.Contains(partial.ErrorMessage(), "permanent value constraint") ||
		!strings.Contains(partial.ErrorMessage(), "PII redaction setting") {
		t.Fatalf("invalid partial success (rejected %d spans)", partial.RejectedSpans())
	}
	resp = s.acceptedExportResponse(&preparedExport{})
	if resp.PartialSuccess().RejectedSpans() != 0 || resp.PartialSuccess().ErrorMessage() != "" {
		t.Fatal("no PII rejection must leave the response empty")
	}
}

// piiGoldenCase is one string of the piiscrub golden corpus ("strings"
// layer) with the Python scrubber's strict output for it.
type piiGoldenCase struct {
	id, text, scrubbed string
}

// piiGoldenExtraPhone is one additional phone replacement, pinned to its
// original byte range.
type piiGoldenExtraPhone struct {
	from, to int
	reason   string
}

// Additional replacements are pinned to original byte ranges. No exception
// permits changing a token produced by the reference scrubber. These are the
// superset matcher's, the same as piiscrub's goldenExtraPhones.
var piiReceiverExtraPhones = map[string]piiGoldenExtraPhone{
	"cc-lookahead-01": {0, 13, "The excluded card prefix is still a 13-digit phone shape."},
	"cc-sep-01":       {0, 20, "Space-separated groups contain overlapping phone shapes."},
	"cc-trailing-01":  {19, 23, "The phone window extends past the card into the trailing digit group."},
	"crypto-eth-01":   {24, 32, "An eight-digit run inside the alphanumeric identifier matches a phone shape."},
	"iban-absorb-01":  {2, 5, "The phone window starts before the card and masks the leading digit group."},
	"iban-sep-01":     {3, 28, "Space-separated groups contain overlapping phone shapes."},
	"phone-adj-02":    {1, 11, "A preceding letter does not exclude a phone shape."},
	"phone-adj-03":    {2, 12, "A preceding letter does not exclude a phone shape."},
	"phone-reject-02": {0, 8, "Seven digits suffice without a regional validity check."},
	"ssn-boundary-01": {1, 12, "A preceding letter does not exclude a phone shape."},
	"ssn-invalid-01":  {0, 11, "Nine digits still form a phone shape after SSN validation declines them."},
	"ssn-invalid-02":  {0, 11, "Nine digits still form a phone shape after SSN validation declines them."},
	"ssn-invalid-03":  {0, 11, "Nine digits still form a phone shape after SSN validation declines them."},
	"ssn-invalid-04":  {0, 11, "Nine digits still form a phone shape after SSN validation declines them."},
	"ssn-invalid-05":  {0, 11, "Nine digits still form a phone shape after SSN validation declines them."},
	"ssn-invalid-06":  {0, 11, "Nine digits still form a phone shape after SSN validation declines them."},
	"ssn-invalid-07":  {0, 11, "Nine digits still form a phone shape after SSN validation declines them."},
	"ssn-invalid-08":  {0, 11, "Nine digits still form a phone shape after SSN validation declines them."},
	"ssn-unicode-01":  {2, 13, "A preceding letter does not exclude a phone shape."},

	"ipv4-extra-octet-01":       {9, 11, "The dotted phone shape extends past the address into the last digit group."},
	"ipv4-leading-zero-01":      {5, 16, "The dotted groups form a phone shape, not a valid IPv4 address."},
	"ipv4-nomatch-03":           {5, 16, "The dotted groups form a phone shape, not a valid IPv4 address."},
	"phone-negative-dotted-01":  {17, 20, "The dotted phone shape extends past the address into the last digit group."},
	"phone-negative-version-01": {19, 30, "A version label does not exclude a dotted phone shape."},
}

// piiReceiverParityExtraPhones are the parity matcher's: phone-metadata
// divergences documented in piiscrub's DIVERGENCES.md, the same ids as
// piiscrub's goldenParityExtraPhones. There are none today.
var piiReceiverParityExtraPhones = map[string]piiGoldenExtraPhone{}

// piiReceiverExtraPhonesFor returns the exceptions of one phone matcher.
func piiReceiverExtraPhonesFor(phone piiscrub.PhoneMatcher) map[string]piiGoldenExtraPhone {
	if phone == piiscrub.PhoneParity {
		return piiReceiverParityExtraPhones
	}
	return piiReceiverExtraPhones
}

type piiGoldenFinding struct {
	EntityType string `json:"entity_type"`
	ByteStart  int    `json:"byte_start"`
	ByteEnd    int    `json:"byte_end"`
}

// piiGoldenCases builds the exact expected receiver output for every id with
// the given phone matcher.
func piiGoldenCases(t *testing.T, phone piiscrub.PhoneMatcher) []piiGoldenCase {
	t.Helper()
	extras := piiReceiverExtraPhonesFor(phone)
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
	if len(inputs.Strings) == 0 || len(inputs.Strings) != len(expected.Strings) {
		t.Fatal("inconsistent strings corpus size")
	}
	doc, err := os.ReadFile(filepath.Join("..", "piiscrub", "DIVERGENCES.md"))
	if err != nil {
		t.Fatal("cannot read documented differences")
	}
	var cases []piiGoldenCase
	seen := make(map[string]bool)
	for _, in := range inputs.Strings {
		exp, ok := expected.Strings[in.ID]
		if !ok || exp.Raises != "" || exp.Scrubbed == nil || seen[in.ID] {
			t.Fatalf("%s: duplicate id or missing reference output", in.ID)
		}
		seen[in.ID] = true
		want := *exp.Scrubbed
		extra, listed := extras[in.ID]
		found := recognize.AnalyzeWith(in.Text, phone)
		sort.Slice(found, func(i, j int) bool { return found[i].Start < found[j].Start })
		if listed {
			if extra.from < 0 || extra.to <= extra.from || extra.to > len(in.Text) || extra.reason == "" || !bytes.Contains(doc, []byte(extra.reason)) {
				t.Fatalf("%s: invalid or undocumented exception", in.ID)
			}
			raw := in.Text[extra.from:extra.to]
			// The same literal may occur inside a reference finding. Pin the
			// additional finding in the input and change only the surviving literal.
			if !slices.ContainsFunc(found, func(f recognize.Finding) bool {
				return f.Entity == recognize.EntityPhone && f.Start == extra.from && f.End == extra.to
			}) || !strings.ContainsAny(raw, "0123456789") || strings.ContainsAny(raw, "<>") || strings.Count(want, raw) != 1 {
				t.Fatalf("%s: additional phone finding does not identify the documented literal", in.ID)
			}
			want = strings.Replace(want, raw, "<PHONE_NUMBER>", 1)
		}
		for _, f := range exp.Findings {
			if listed && f.ByteStart < extra.to && extra.from < f.ByteEnd {
				t.Fatalf("%s: exception overlaps a reference finding", in.ID)
			}
			if f.EntityType != recognize.EntityPhone {
				if listed && !slices.ContainsFunc(found, func(g recognize.Finding) bool {
					return g.Entity == f.EntityType && g.Start == f.ByteStart && g.End == f.ByteEnd
				}) {
					t.Fatalf("%s: missing reference entity at its original byte range", in.ID)
				}
				continue
			}
			end := f.ByteStart
			for _, g := range found {
				if g.Start > end {
					break
				}
				end = max(end, g.End)
			}
			if end < f.ByteEnd {
				t.Fatalf("%s: reference phone range not covered", in.ID)
			}
		}
		cases = append(cases, piiGoldenCase{id: in.ID, text: in.Text, scrubbed: want})
	}
	for id := range extras {
		if !seen[id] {
			t.Fatalf("%s: exception no longer in corpus", id)
		}
	}
	return cases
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
		t.Errorf("%s: %s differs from the expected string", id, what)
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
	for i, c := range cases {
		sid := piiGoldenSpanID(i)
		sp, ok := capt.spans[sid]
		if !ok {
			t.Errorf("%s: the span was not walked", c.id)
			continue
		}
		if got := sp.Status().Message(); got != c.scrubbed {
			t.Errorf("%s: status message differs from the expected string", c.id)
		}
		if row := byID[strings.ToLower(sid.String())]; row == nil {
			t.Errorf("%s: no stored row", c.id)
		} else {
			for _, column := range []string{"status_message", "input"} {
				if got, ok := row[column].(string); !ok || got != c.scrubbed {
					t.Errorf("%s: stored %s differs from the expected string", c.id, column)
				}
			}
		}

		// These fixtures are plain text, including when carried as values.
		// Never generate the expected value using the code under test.
		want := c.scrubbed
		in, ok := sp.Attributes().Get("input.value")
		piiCheckStr(t, c.id, "input.value", in, ok, want)
		if sp.Events().Len() != 1 {
			t.Errorf("%s: %d events, want 1", c.id, sp.Events().Len())
			continue
		}
		msg, ok := sp.Events().At(0).Attributes().Get("exception.message")
		piiCheckStr(t, c.id, "event exception.message", msg, ok, want)
	}
	if len(capt.spans) != len(cases) {
		t.Errorf("walked %d spans, want %d", len(capt.spans), len(cases))
	}
}

// Golden parity through both receivers, with events, for each phone matcher.
// Every string of the piiscrub golden corpus's strings layer, including
// phone-number cases, is sent through OTLP/HTTP (protobuf and JSON) and gRPC
// as a span's status message, its input.value attribute and an event
// attribute.
func TestPIIScrubGoldenStringsThroughReceivers(t *testing.T) {
	for _, phone := range []piiscrub.PhoneMatcher{piiscrub.PhoneSuperset, piiscrub.PhoneParity} {
		t.Run(phone.String(), func(t *testing.T) { checkPIIGoldenThroughReceivers(t, phone) })
	}
}

func checkPIIGoldenThroughReceivers(t *testing.T, phone piiscrub.PhoneMatcher) {
	cfg := PIIScrubConfig{Mode: PIIScrubEnforce, PhoneMatcher: phone}
	cases := piiGoldenCases(t, phone)
	td := piiGoldenTraces(cases)
	for _, ct := range []string{"application/x-protobuf", "application/json"} {
		t.Run(ct, func(t *testing.T) {
			s := piiHTTPServer(t, &piiTestResolver{}, cfg)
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
			s.pii.cfg = cfg
			s.pii.walk = capt.walk
		})
		ctx, cancel := context.WithTimeout(withKeys(context.Background()), 10*time.Second)
		defer cancel()
		resp, err := ptraceotlp.NewGRPCClient(conn).Export(ctx, ptraceotlp.NewExportRequestFromTraces(td))
		if err != nil {
			t.Fatalf("export failed with code %s", status.Code(err))
		}
		if n := resp.PartialSuccess().RejectedSpans(); n != 0 {
			t.Fatalf("rejected spans = %d, want 0", n)
		}
		piiCheckGolden(t, cases, capt, piiRows(s)[piiOnProject])
	})
}

func TestEndUserIDUsesScrubSnapshot(t *testing.T) {
	r := &piiTestResolver{}
	s := piiHTTPServer(t, r, piiEnforce)
	raceLimit, grace := s.auth.PIIReadLimits()
	var calls int
	s.pii.settings = func(context.Context, string, *auth.ResolveResult, []string) map[string]auth.PIIReading {
		calls++
		return map[string]auth.PIIReading{
			piiOnProject:      {State: auth.PIIFresh},
			piiOffProject:     {State: auth.PIIFresh, Enabled: true},
			piiUnknownProject: {State: auth.PIIStale, Age: raceLimit + time.Nanosecond},
			piiDeletedProject: {State: auth.PIIRefreshFailed, Age: grace + time.Nanosecond},
			piiSecondProject:  {State: auth.PIIRefreshFailed, Age: grace - time.Nanosecond},
		}
	}
	td := piiTraces("pii-on", "pii-off", "pii-unknown", "pii-deleted", "pii-second")
	users := []string{"fresh-off", "fresh-on", "stale@example.com", "failed@example.com", "grace@example.com"}
	for i, user := range users {
		rs := td.ResourceSpans().At(i)
		rs.Resource().Attributes().PutStr("project_type", "observe")
		attrs := rs.ScopeSpans().At(0).Spans().At(0).Attributes()
		attrs.PutStr("user.id", user)
		attrs.PutStr("session.id", "sess-pii")
	}
	const ct = "application/x-protobuf"
	resp := piiDecodeResponse(t, ct, piiPost(s, ct, piiBody(t, ct, td)))
	if calls != 1 || r.reads.Load() != 0 {
		t.Errorf("settings hook calls = %d, resolver reads = %d; want 1 and 0", calls, r.reads.Load())
	}
	if n := resp.PartialSuccess().RejectedSpans(); n != 0 {
		t.Fatalf("rejected spans = %d, want 0", n)
	}
	rows := piiRows(s)
	wantOff := detid.EndUserID(piiOnProject, calOrg, "fresh-off", "").String()
	wantOn := detid.EndUserID(piiOffProject, calOrg, "fresh-on", "").String()
	wantStale := detid.EndUserID(piiUnknownProject, calOrg, "<EMAIL_ADDRESS>", "").String()
	wantFailed := detid.EndUserID(piiDeletedProject, calOrg, "<EMAIL_ADDRESS>", "").String()
	wantGrace := detid.EndUserID(piiSecondProject, calOrg, "grace@example.com", "").String()
	wants := map[string]string{
		piiOnProject:      wantOff,
		piiOffProject:     wantOn,
		piiUnknownProject: wantStale,
		piiDeletedProject: wantFailed,
		piiSecondProject:  wantGrace,
	}
	for _, id := range []string{piiOnProject, piiOffProject, piiUnknownProject, piiDeletedProject, piiSecondProject} {
		if len(rows[id]) != 1 {
			t.Fatalf("project %s: got %d rows, want one", id, len(rows[id]))
		}
		row := rows[id][0]
		if id == piiOnProject || id == piiSecondProject {
			piiAssertRawRow(t, row)
		} else {
			piiAssertScrubbedRow(t, row)
		}
		if row["end_user_id"] != wants[id] {
			t.Errorf("project %s: end_user_id = %v, want %s", id, row["end_user_id"], wants[id])
		}
		if row["trace_session_id"] != detid.TraceSessionID(id, "sess-pii").String() {
			t.Errorf("project %s: wrong session identity", id)
		}
	}
	totals, projects := s.PIIScrubMetrics()
	if totals.StaleRedacts != 2 || projects[piiUnknownProject].StaleRedacts != 1 || projects[piiDeletedProject].StaleRedacts != 1 {
		t.Fatalf("stale redacts = %d, projects = %+v; want one for each past threshold", totals.StaleRedacts, projects)
	}
	s.pendMu.Lock()
	defer s.pendMu.Unlock()
	if s.pendCurated == nil {
		t.Fatal("missing curated identities")
	}
	endUsers := s.pendCurated.EndUsers()
	if len(endUsers) != 5 {
		t.Fatalf("end_users rows = %d, want five identities", len(endUsers))
	}
	seen := map[string]string{}
	for _, user := range endUsers {
		seen[user.ProjectID] = user.EndUserID + "|" + user.UserID
	}
	if seen[piiOnProject] != wantOff+"|fresh-off" || seen[piiOffProject] != wantOn+"|fresh-on" ||
		seen[piiUnknownProject] != wantStale+"|<EMAIL_ADDRESS>" ||
		seen[piiDeletedProject] != wantFailed+"|<EMAIL_ADDRESS>" || seen[piiSecondProject] != wantGrace+"|grace@example.com" {
		t.Fatalf("end_users rows = %v, want fresh, redacted, and within-grace identities", seen)
	}
}
