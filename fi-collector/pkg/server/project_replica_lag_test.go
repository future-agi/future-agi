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
	"sync"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
	"go.opentelemetry.io/collector/pdata/ptrace"
	"go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp"
)

const lagExperimentID = "77777777-aaaa-4bbb-8ccc-dddddddddddd"

// replicaLagResolver persists keys and projects for the real Authenticator.
// Its read view lags its writer view: an Experiment project committed on the
// writer is not on the read view yet. It never creates a project.
type replicaLagResolver struct {
	mu           sync.Mutex
	read, writer map[string]map[string]auth.ResolvedProject
	writerCalls  int
	creates      int
}

func (r *replicaLagResolver) ValidateKey(_ context.Context, key, secret string) (*auth.ResolveResult, error) {
	if key != "k" || secret != "s" {
		return nil, nil
	}
	return &auth.ResolveResult{OrgID: routeOrg, WorkspaceID: routeWorkspace, KeyType: "system", Projects: map[string]string{}}, nil
}

// lagView is one view's projects of names: each name's default project (the
// Observe one when there is one) and every project of the name by trace_type.
func lagView(view map[string]map[string]auth.ResolvedProject, names []string) (map[string]auth.ResolvedProject, map[string]map[string]auth.ResolvedProject) {
	found := map[string]auth.ResolvedProject{}
	byType := map[string]map[string]auth.ResolvedProject{}
	for _, n := range names {
		projects := view[n]
		if len(projects) == 0 {
			continue
		}
		byType[n] = map[string]auth.ResolvedProject{}
		for traceType, p := range projects {
			byType[n][traceType] = p
		}
		if p, ok := projects[auth.ProjectTypeObserve]; ok {
			found[n] = p
		} else {
			found[n] = projects[auth.ProjectTypeExperiment]
		}
	}
	return found, byType
}

func (r *replicaLagResolver) ResolveProjectsByType(_ context.Context, _, _ string, names []string) (map[string]auth.ResolvedProject, map[string]map[string]auth.ResolvedProject, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	found, byType := lagView(r.read, names)
	return found, byType, nil
}

func (r *replicaLagResolver) ResolveProjectsByTypeOnPrimary(_ context.Context, _, _ string, names []string) (map[string]auth.ResolvedProject, map[string]map[string]auth.ResolvedProject, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.writerCalls++
	found, byType := lagView(r.writer, names)
	return found, byType, nil
}

func (r *replicaLagResolver) ResolveProjectsWithTypes(ctx context.Context, org, ws string, names []string) (map[string]auth.ResolvedProject, error) {
	found, _, err := r.ResolveProjectsByType(ctx, org, ws, names)
	return found, err
}

func (r *replicaLagResolver) ResolveProjects(ctx context.Context, org, ws string, names []string) (map[string]string, error) {
	found, _, err := r.ResolveProjectsByType(ctx, org, ws, names)
	ids := make(map[string]string, len(found))
	for n, p := range found {
		ids[n] = p.ID
	}
	return ids, err
}

func (r *replicaLagResolver) GetOrCreateProject(context.Context, string, string, string, string) (string, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.creates++
	return "", errors.New("unexpected project create")
}

// commitOnWriter adds a project to the writer view only.
func (r *replicaLagResolver) commitOnWriter(name string, p auth.ResolvedProject) {
	r.mu.Lock()
	defer r.mu.Unlock()
	if r.writer[name] == nil {
		r.writer[name] = map[string]auth.ResolvedProject{}
	}
	r.writer[name][p.TraceType] = p
}

func (r *replicaLagResolver) counts() (writerCalls, creates int) {
	r.mu.Lock()
	defer r.mu.Unlock()
	return r.writerCalls, r.creates
}

// startReplicaLagServer is a server on a stub ClickHouse whose keys, project
// resolution and stamping go through the real Authenticator on r.
func startReplicaLagServer(t *testing.T, r *replicaLagResolver) (*Server, *chBodies) {
	t.Helper()
	a, err := auth.NewWithResolver(auth.Config{CacheTTL: time.Hour, WarmTTL: time.Hour}, r, nil, slog.New(slog.NewTextHandler(io.Discard, nil)))
	if err != nil || a == nil {
		t.Fatalf("real authenticator: %v", err)
	}
	t.Cleanup(a.Close)
	s, _, ch := startGRPCServer(t, Config{}, func(s *Server) {
		attachRealAuth(s, a)
		s.router = restartRouter(func(context.Context, string, ptrace.Traces, *auth.ResolveResult) (auth.RouteOutcome, error) {
			return auth.RouteOutcome{}, nil
		})
		s.usage = &routeUsage{}
		s.propertyCatalog = nopCatalog{}
	})
	return s, ch
}

// postExperimentSpans sends one resource with two spans naming project "p"
// and project_type experiment, over OTLP/HTTP, with the key's credentials and
// no project header.
func postExperimentSpans(t *testing.T, ctx context.Context, s *Server) *httptest.ResponseRecorder {
	t.Helper()
	req := routeRequest("p")
	req.Traces().ResourceSpans().At(0).Resource().Attributes().PutStr("project_type", auth.ProjectTypeExperiment)
	body, err := req.MarshalProto()
	if err != nil {
		t.Fatal(err)
	}
	r := httptest.NewRequest(http.MethodPost, "/v1/traces", bytes.NewReader(body)).WithContext(ctx)
	r.Header.Set("Content-Type", "application/x-protobuf")
	r.Header.Set("X-Api-Key", "k")
	r.Header.Set("X-Secret-Key", "s")
	rec := httptest.NewRecorder()
	s.countAuthRefusals(s.auth.HTTPMiddleware(http.HandlerFunc(s.handleHTTPTraces))).ServeHTTP(rec, r)
	return rec
}

func rejectedTotal(s *Server) int64 {
	var n int64
	for _, v := range s.IngestStats().Rejected {
		n += v
	}
	return n
}

// checkStoredUnderExperiment requires an accepted answer with no rejected
// span, and both spans parked and then stored under the Experiment project.
func checkStoredUnderExperiment(t *testing.T, ctx context.Context, s *Server, ch *chBodies, rec *httptest.ResponseRecorder) {
	t.Helper()
	if rec.Code != http.StatusOK {
		t.Fatalf("HTTP %d: %s", rec.Code, rec.Body.String())
	}
	resp := ptraceotlp.NewExportResponse()
	if err := resp.UnmarshalProto(rec.Body.Bytes()); err != nil {
		t.Fatal(err)
	}
	if n := resp.PartialSuccess().RejectedSpans(); n != 0 {
		t.Fatalf("rejected spans = %d, want 0", n)
	}
	s.pendMu.Lock()
	pending := append([]map[string]any(nil), s.pend...)
	s.pendMu.Unlock()
	if len(pending) != 2 {
		t.Fatalf("pending rows = %d, want 2", len(pending))
	}
	for _, row := range pending {
		if row["project_id"] != lagExperimentID {
			t.Fatalf("span parked under project %v, want the experiment project", row["project_id"])
		}
	}
	s.drainNow(ctx)
	ch.mu.Lock()
	bodies := append([][]byte(nil), ch.tables["spans"]...)
	ch.mu.Unlock()
	stored := map[string]bool{}
	for _, body := range bodies {
		dec := json.NewDecoder(bytes.NewReader(body))
		for dec.More() {
			var row struct {
				ID        string `json:"id"`
				ProjectID string `json:"project_id"`
			}
			if err := dec.Decode(&row); err != nil {
				t.Fatal(err)
			}
			if row.ProjectID != lagExperimentID {
				t.Fatalf("span stored under project %q, want the experiment project", row.ProjectID)
			}
			stored[row.ID] = true
		}
	}
	for _, row := range pending {
		if !stored[row["id"].(string)] {
			t.Fatal("accepted span missing from storage")
		}
	}
}

// The read pool does not show the Experiment project a span names yet. When
// the writer has it, the span is stored under it with no rejected span. When
// the writer lacks it too, the request is refused as retryable and nothing is
// kept; once the project is committed, the retry is stored under it. No
// Observe project is ever created for the name.
func TestReplicaLagExperimentSpanStoredUnderExperimentProject(t *testing.T) {
	experiment := auth.ResolvedProject{ID: lagExperimentID, TraceType: auth.ProjectTypeExperiment}

	t.Run("writer has the project", func(t *testing.T) {
		r := &replicaLagResolver{
			read:   map[string]map[string]auth.ResolvedProject{},
			writer: map[string]map[string]auth.ResolvedProject{"p": {auth.ProjectTypeExperiment: experiment}},
		}
		s, ch := startReplicaLagServer(t, r)
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		checkStoredUnderExperiment(t, ctx, s, ch, postExperimentSpans(t, ctx, s))
		if n := rejectedTotal(s); n != 0 {
			t.Fatalf("refusals = %d, want 0", n)
		}
		if calls, creates := r.counts(); calls != 1 || creates != 0 {
			t.Fatalf("writer reads = %d, creates = %d; want 1 and 0", calls, creates)
		}
	})

	t.Run("writer lags too: retried, then stored", func(t *testing.T) {
		r := &replicaLagResolver{
			read:   map[string]map[string]auth.ResolvedProject{},
			writer: map[string]map[string]auth.ResolvedProject{},
		}
		s, ch := startReplicaLagServer(t, r)
		ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
		defer cancel()
		rec := postExperimentSpans(t, ctx, s)
		if rec.Code != http.StatusServiceUnavailable || rec.Header().Get("Retry-After") != "1" {
			t.Fatalf("HTTP %d, Retry-After %q; want 503 and 1", rec.Code, rec.Header().Get("Retry-After"))
		}
		s.pendMu.Lock()
		parked := len(s.pend)
		s.pendMu.Unlock()
		if parked != 0 {
			t.Fatalf("refused request parked %d rows", parked)
		}
		if calls, creates := r.counts(); calls != 1 || creates != 0 {
			t.Fatalf("writer reads = %d, creates = %d; want 1 and 0", calls, creates)
		}

		r.commitOnWriter("p", experiment)
		checkStoredUnderExperiment(t, ctx, s, ch, postExperimentSpans(t, ctx, s))
		if n := rejectedTotal(s); n != 1 {
			t.Fatalf("refusals = %d, want only the first request's", n)
		}
		if calls, creates := r.counts(); calls != 2 || creates != 0 {
			t.Fatalf("writer reads = %d, creates = %d; want 2 and 0", calls, creates)
		}
	})
}
