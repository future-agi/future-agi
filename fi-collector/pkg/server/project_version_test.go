package server

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"reflect"
	"sync"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
	"go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp"
	"google.golang.org/grpc"
	"google.golang.org/grpc/codes"
)

// A request over the new project versions cap is refused as retryable, like
// one over the new projects cap.
func TestTooManyNewProjectVersionsIsRetryable(t *testing.T) {
	rej := projectPreparationRejection(auth.ErrTooManyNewProjectVersions)
	if rej != rejectNewProjectVersions {
		t.Fatalf("rejection = %+v, want rejectNewProjectVersions", rej)
	}
	if rej.httpStatus() != http.StatusServiceUnavailable || rej.grpcCode() != codes.Unavailable {
		t.Errorf("status %d / %v, want 503 / Unavailable", rej.httpStatus(), rej.grpcCode())
	}
}

type evalTagsVersionResolver struct {
	mu       sync.Mutex
	projects map[string]auth.ResolvedProject
	versions map[auth.ProjectVersionKey]string
	evalTags map[auth.ProjectVersionKey][]auth.EvalTagInput
	creates  []auth.ProjectVersionKey
}

func newEvalTagsVersionResolver() *evalTagsVersionResolver {
	return &evalTagsVersionResolver{
		projects: map[string]auth.ResolvedProject{
			"exp-proj": {ID: calProject, TraceType: auth.ProjectTypeExperiment},
			"obs-proj": {ID: "22222222-3333-4444-8555-666666666666", TraceType: auth.ProjectTypeObserve},
		},
		versions: map[auth.ProjectVersionKey]string{},
		evalTags: map[auth.ProjectVersionKey][]auth.EvalTagInput{},
	}
}

func (r *evalTagsVersionResolver) ValidateKey(_ context.Context, key, secret string) (*auth.ResolveResult, error) {
	if key != "k" || secret != "s" {
		return nil, nil
	}
	return &auth.ResolveResult{OrgID: calOrg, WorkspaceID: calWS, Projects: map[string]string{}}, nil
}

func (r *evalTagsVersionResolver) ResolveProjects(_ context.Context, _, _ string, names []string) (map[string]string, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	out := make(map[string]string, len(names))
	for _, n := range names {
		if p, ok := r.projects[n]; ok {
			out[n] = p.ID
		}
	}
	return out, nil
}

func (r *evalTagsVersionResolver) ResolveProjectsWithTypes(_ context.Context, _, _ string, names []string) (map[string]auth.ResolvedProject, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	out := make(map[string]auth.ResolvedProject, len(names))
	for _, n := range names {
		if p, ok := r.projects[n]; ok {
			out[n] = p
		}
	}
	return out, nil
}

func (r *evalTagsVersionResolver) ResolveProjectsByType(_ context.Context, _, _ string, names []string) (map[string]auth.ResolvedProject, map[string]map[string]auth.ResolvedProject, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	found := make(map[string]auth.ResolvedProject, len(names))
	byType := make(map[string]map[string]auth.ResolvedProject, len(names))
	for _, n := range names {
		if p, ok := r.projects[n]; ok {
			found[n] = p
			byType[n] = map[string]auth.ResolvedProject{p.TraceType: p}
		}
	}
	return found, byType, nil
}

func (r *evalTagsVersionResolver) GetOrCreateProject(_ context.Context, _, _, name, _ string) (string, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if p, ok := r.projects[name]; ok {
		return p.ID, nil
	}
	return calProject, nil
}

func (r *evalTagsVersionResolver) FindProjectVersions(_ context.Context, _, _, _ string, keys []auth.ProjectVersionKey) (map[auth.ProjectVersionKey]string, int, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	found := map[auth.ProjectVersionKey]string{}
	for _, k := range keys {
		if id, ok := r.versions[k]; ok {
			found[k] = id
		}
	}
	return found, 0, nil
}

func (r *evalTagsVersionResolver) GetOrCreateProjectVersion(_ context.Context, _, _, project, id, name string) (string, error) {
	v, _, err := r.GetOrCreateProjectVersionWithEvalTags(context.Background(), "", "", project, id, name, nil)
	return v, err
}

func (r *evalTagsVersionResolver) GetOrCreateProjectVersionWithEvalTags(_ context.Context, _, _, project, id, name string, evalTags []auth.EvalTagInput) (string, int, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	k := auth.ProjectVersionKey{Project: project, ID: id, Name: name}
	r.creates = append(r.creates, k)
	if len(evalTags) > 0 {
		copied := make([]auth.EvalTagInput, len(evalTags))
		copy(copied, evalTags)
		r.evalTags[k] = copied
	}
	if existing, ok := r.versions[k]; ok {
		return existing, 0, nil
	}
	created := id
	if created == "" {
		created = fmt.Sprintf("10000000-0000-4000-8000-%012d", len(r.versions)+1)
	}
	r.versions[k] = created
	return created, 0, nil
}

func authPostWith(s *Server, contentType, contentEncoding string, body []byte) *httptest.ResponseRecorder {
	req := httptest.NewRequest(http.MethodPost, "/v1/traces", bytes.NewReader(body))
	req.Header.Set("Content-Type", contentType)
	if contentEncoding != "" {
		req.Header.Set("Content-Encoding", contentEncoding)
	}
	req.Header.Set("X-Api-Key", "k")
	req.Header.Set("X-Secret-Key", "s")
	rec := httptest.NewRecorder()
	s.auth.HTTPMiddleware(http.HandlerFunc(s.handleHTTPTraces)).ServeHTTP(rec, req)
	return rec
}

func experimentEvalTagsTraces(projectName, projectType, versionName, versionID string, setEvalTags func(pcommon.Map)) ptrace.Traces {
	td := makeTraces("eval-tags-span", calProject)
	attrs := td.ResourceSpans().At(0).Resource().Attributes()
	attrs.Remove("fi.project_id")
	attrs.PutStr("project_name", projectName)
	attrs.PutStr("project_type", projectType)
	if versionName != "" {
		attrs.PutStr("project_version_name", versionName)
	}
	if versionID != "" {
		attrs.PutStr("project_version_id", versionID)
	}
	if setEvalTags != nil {
		setEvalTags(attrs)
	}
	return td
}

func sendEvalTagsRequest(t *testing.T, transport string, s *Server, conn *grpc.ClientConn, td ptrace.Traces) {
	t.Helper()
	switch transport {
	case "http/protobuf":
		rec := authPost(s, protoBody(t, td))
		if rec.Code != http.StatusOK {
			t.Fatalf("http/protobuf status = %d, body = %s", rec.Code, rec.Body.String())
		}
	case "http/json":
		js, err := ptraceotlp.NewExportRequestFromTraces(td).MarshalJSON()
		if err != nil {
			t.Fatalf("MarshalJSON: %v", err)
		}
		rec := authPostWith(s, "application/json", "", js)
		if rec.Code != http.StatusOK {
			t.Fatalf("http/json status = %d, body = %s", rec.Code, rec.Body.String())
		}
	case "http/protobuf-gzip":
		rec := authPostWith(s, "application/x-protobuf", "gzip", gzipBytes(t, protoBody(t, td)))
		if rec.Code != http.StatusOK {
			t.Fatalf("http/protobuf-gzip status = %d, body = %s", rec.Code, rec.Body.String())
		}
	case "grpc":
		ctx, cancel := context.WithTimeout(withKeys(context.Background()), 5*time.Second)
		defer cancel()
		if err := exportRaw(conn, ctx, protoBody(t, td)); err != nil {
			t.Fatalf("grpc Export: %v", err)
		}
	default:
		t.Fatalf("unknown transport %q", transport)
	}
}

func TestEvalTagsForwardedOverHTTPAndGRPC(t *testing.T) {
	sdkEvalTags := `[
		{
			"eval_name": "factual_accuracy",
			"custom_eval_name": "sdk-fact-check",
			"type": "OBSERVATION_SPAN_TYPE",
			"value": "LLM",
			"mapping": {"input": "input.value", "output": "output.value"},
			"model": "turing_flash"
		}
	]`
	wantModel := "turing_flash"
	wantTag := auth.EvalTagInput{
		EvalName:       "factual_accuracy",
		CustomEvalName: "sdk-fact-check",
		Mapping:        map[string]any{"input": "input.value", "output": "output.value"},
		Model:          &wantModel,
		Type:           "OBSERVATION_SPAN_TYPE",
		Value:          "LLM",
	}

	for _, transport := range []string{"http/protobuf", "http/json", "http/protobuf-gzip", "grpc"} {
		t.Run(transport, func(t *testing.T) {
			r := newEvalTagsVersionResolver()
			a, err := auth.NewWithResolver(auth.Config{CacheTTL: time.Minute, WarmTTL: time.Hour}, r, nil, slog.New(slog.NewTextHandler(io.Discard, nil)))
			if err != nil {
				t.Fatalf("NewWithResolver: %v", err)
			}
			t.Cleanup(a.Close)

			var s *Server
			var conn *grpc.ClientConn
			if transport == "grpc" {
				s, conn, _ = startGRPCServer(t, Config{}, func(s *Server) { attachRealAuth(s, a); s.usage = NoopUsageEmitter{} })
			} else {
				s = New(Config{BatchMaxRows: 1 << 30, BatchMaxAge: time.Hour}, nil, a, NoopUsageEmitter{}, NoopMetering{})
				t.Cleanup(s.endDrains)
			}

			versionID := "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
			td := experimentEvalTagsTraces("exp-proj", auth.ProjectTypeExperiment, "sdk-v1", versionID, func(m pcommon.Map) {
				m.PutStr("eval_tags", sdkEvalTags)
			})
			sendEvalTagsRequest(t, transport, s, conn, td)

			k := auth.ProjectVersionKey{Project: calProject, ID: versionID, Name: "sdk-v1"}
			r.mu.Lock()
			gotCreates := len(r.creates)
			gotTags := r.evalTags[k]
			r.mu.Unlock()

			if gotCreates != 1 {
				t.Fatalf("creates = %d, want 1", gotCreates)
			}
			if !reflect.DeepEqual(gotTags, []auth.EvalTagInput{wantTag}) {
				t.Fatalf("evalTags = %#v, want %#v", gotTags, []auth.EvalTagInput{wantTag})
			}

			s.pendMu.Lock()
			pendingLen := len(s.pend)
			var rowProject, rowVersion any
			if pendingLen > 0 {
				rowProject, rowVersion = s.pend[0]["project_id"], s.pend[0]["project_version_id"]
			}
			s.pendMu.Unlock()
			if pendingLen != 1 || rowProject != calProject || rowVersion != versionID {
				t.Fatalf("pending rows len=%d project=%v version=%v, want 1 row stamped with project %s and version %s", pendingLen, rowProject, rowVersion, calProject, versionID)
			}

			// A repeat export for the same existing version must not re-create or overwrite eval_tags.
			tdRepeat := experimentEvalTagsTraces("exp-proj", auth.ProjectTypeExperiment, "sdk-v1", versionID, func(m pcommon.Map) {
				m.PutStr("eval_tags", `[{"eval_name":"other","custom_eval_name":"other-eval"}]`)
			})
			sendEvalTagsRequest(t, transport, s, conn, tdRepeat)

			r.mu.Lock()
			afterRepeatCreates := len(r.creates)
			afterRepeatTags := r.evalTags[k]
			r.mu.Unlock()
			if afterRepeatCreates != 1 {
				t.Fatalf("repeat request triggered version creation: creates = %d", afterRepeatCreates)
			}
			if !reflect.DeepEqual(afterRepeatTags, []auth.EvalTagInput{wantTag}) {
				t.Fatalf("repeat request altered evalTags: %#v", afterRepeatTags)
			}

			// Structured OTLP ArrayValue eval_tags also survive protobuf, JSON, gzip, and gRPC wire decoding.
			tdSlice := experimentEvalTagsTraces("exp-proj", auth.ProjectTypeExperiment, "sdk-v2-slice", "", func(m pcommon.Map) {
				sl := m.PutEmptySlice("eval_tags")
				entry := sl.AppendEmpty().SetEmptyMap()
				entry.PutStr("eval_name", "factual_accuracy")
				entry.PutStr("custom_eval_name", "sdk-fact-check")
				entry.PutStr("type", "OBSERVATION_SPAN_TYPE")
				entry.PutStr("value", "LLM")
				entry.PutStr("model", "turing_flash")
				mp := entry.PutEmptyMap("mapping")
				mp.PutStr("input", "input.value")
				mp.PutStr("output", "output.value")
			})
			sendEvalTagsRequest(t, transport, s, conn, tdSlice)

			kSlice := auth.ProjectVersionKey{Project: calProject, Name: "sdk-v2-slice"}
			r.mu.Lock()
			sliceTags := r.evalTags[kSlice]
			sliceVerID := r.versions[kSlice]
			r.mu.Unlock()
			if !reflect.DeepEqual(sliceTags, []auth.EvalTagInput{wantTag}) {
				t.Fatalf("structured slice evalTags = %#v, want %#v", sliceTags, []auth.EvalTagInput{wantTag})
			}
			s.pendMu.Lock()
			slicePendingLen := len(s.pend)
			var sliceRowVersion any
			if slicePendingLen >= 3 {
				sliceRowVersion = s.pend[2]["project_version_id"]
			}
			s.pendMu.Unlock()
			if slicePendingLen != 3 || sliceRowVersion != sliceVerID {
				t.Fatalf("structured slice pending len=%d project_version_id=%v, want len=3 version=%s", slicePendingLen, sliceRowVersion, sliceVerID)
			}
		})
	}
}

func TestEvalTagsEmptyMalformedAndObserveOverHTTPAndGRPC(t *testing.T) {
	for _, transport := range []string{"http/protobuf", "http/json", "grpc"} {
		t.Run(transport, func(t *testing.T) {
			r := newEvalTagsVersionResolver()
			a, err := auth.NewWithResolver(auth.Config{CacheTTL: time.Minute, WarmTTL: time.Hour}, r, nil, slog.New(slog.NewTextHandler(io.Discard, nil)))
			if err != nil {
				t.Fatalf("NewWithResolver: %v", err)
			}
			t.Cleanup(a.Close)

			var s *Server
			var conn *grpc.ClientConn
			if transport == "grpc" {
				s, conn, _ = startGRPCServer(t, Config{}, func(s *Server) { attachRealAuth(s, a); s.usage = NoopUsageEmitter{} })
			} else {
				s = New(Config{BatchMaxRows: 1 << 30, BatchMaxAge: time.Hour}, nil, a, NoopUsageEmitter{}, NoopMetering{})
				t.Cleanup(s.endDrains)
			}

			// Empty eval_tags creates the version cleanly with no eval tags.
			tdEmpty := experimentEvalTagsTraces("exp-proj", auth.ProjectTypeExperiment, "v-empty", "", func(m pcommon.Map) {
				m.PutStr("eval_tags", "[]")
			})
			sendEvalTagsRequest(t, transport, s, conn, tdEmpty)

			// Malformed eval_tags keeps spans and versions the resource without crashing or dropping.
			tdMalformed := experimentEvalTagsTraces("exp-proj", auth.ProjectTypeExperiment, "v-malformed", "", func(m pcommon.Map) {
				m.PutStr("eval_tags", "{broken-json")
			})
			sendEvalTagsRequest(t, transport, s, conn, tdMalformed)

			// Mixed valid + malformed mapping keeps only the valid tag.
			tdMixed := experimentEvalTagsTraces("exp-proj", auth.ProjectTypeExperiment, "v-mixed", "", func(m pcommon.Map) {
				m.PutStr("eval_tags", `[
					{"eval_name":"factual_accuracy","custom_eval_name":"kept-eval","type":"OBSERVATION_SPAN_TYPE","value":"LLM","mapping":{"input":"input.value"}},
					{"eval_name":"factual_accuracy","custom_eval_name":"dropped-eval","mapping":{"input":{"path":"bad"}}}
				]`)
			})
			sendEvalTagsRequest(t, transport, s, conn, tdMixed)

			// Observe project ignores eval_tags and remains unversioned.
			tdObserve := experimentEvalTagsTraces("obs-proj", auth.ProjectTypeObserve, "obs-v1", "", func(m pcommon.Map) {
				m.PutStr("eval_tags", `[{"eval_name":"factual_accuracy","custom_eval_name":"obs-eval","type":"OBSERVATION_SPAN_TYPE","value":"LLM"}]`)
			})
			sendEvalTagsRequest(t, transport, s, conn, tdObserve)

			r.mu.Lock()
			creates := len(r.creates)
			emptyTags := r.evalTags[auth.ProjectVersionKey{Project: calProject, Name: "v-empty"}]
			malformedTags := r.evalTags[auth.ProjectVersionKey{Project: calProject, Name: "v-malformed"}]
			mixedTags := r.evalTags[auth.ProjectVersionKey{Project: calProject, Name: "v-mixed"}]
			r.mu.Unlock()

			if creates != 3 {
				t.Fatalf("creates = %d, want 3 (observe must not create a version)", creates)
			}
			if len(emptyTags) != 0 || len(malformedTags) != 0 {
				t.Fatalf("empty=%+v malformed=%+v, want both empty", emptyTags, malformedTags)
			}
			if len(mixedTags) != 1 || mixedTags[0].CustomEvalName != "kept-eval" {
				t.Fatalf("mixedTags = %+v, want only kept-eval", mixedTags)
			}

			s.pendMu.Lock()
			rowVersions := make([]any, len(s.pend))
			for i := range s.pend {
				rowVersions[i] = s.pend[i]["project_version_id"]
			}
			s.pendMu.Unlock()
			if len(rowVersions) != 4 {
				t.Fatalf("enqueued %d rows, want all 4 spans accepted", len(rowVersions))
			}
			for i := 0; i < 3; i++ {
				if rowVersions[i] == nil {
					t.Fatalf("experiment span %d got nil project_version_id", i)
				}
			}
			if rowVersions[3] != nil {
				t.Fatalf("observe span got project_version_id = %v, want nil", rowVersions[3])
			}
		})
	}
}
