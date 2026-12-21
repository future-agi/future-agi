package auth

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log/slog"
	"os"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	chexp "github.com/future-agi/future-agi/fi-collector/exporter/clickhouse25exporter"
	"github.com/future-agi/future-agi/fi-collector/pkg/detid"
	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
)

// typedRecordingResolver knows some projects with their trace_type and
// auto-creates the rest, like PGResolver.
type typedRecordingResolver struct {
	known   map[string]ResolvedProject
	created []string
}

func (r *typedRecordingResolver) ResolveProjects(
	ctx context.Context, orgID, workspaceID string, names []string,
) (map[string]string, error) {
	typed, _ := r.ResolveProjectsWithTypes(ctx, orgID, workspaceID, names)
	out := make(map[string]string, len(typed))
	for n, p := range typed {
		out[n] = p.ID
	}
	return out, nil
}

func (r *typedRecordingResolver) ResolveProjectsWithTypes(
	_ context.Context, _, _ string, names []string,
) (map[string]ResolvedProject, error) {
	out := make(map[string]ResolvedProject)
	for _, n := range names {
		if p, ok := r.known[n]; ok {
			out[n] = p
		}
	}
	return out, nil
}

func (r *typedRecordingResolver) GetOrCreateProject(
	_ context.Context, _, _, name, traceType string,
) (string, error) {
	r.created = append(r.created, name+"/"+traceType)
	return "created-" + name, nil
}

var _ typedProjectResolver = (*typedRecordingResolver)(nil)
var _ typedProjectResolver = (*PGResolver)(nil)
var _ typeScopedProjectResolver = (*PGResolver)(nil)

// stampOne stamps one ResourceSpans named project with the given resource
// edit, returning its attributes after the stamp.
func stampOne(t *testing.T, a *Authenticator, ck string, result *ResolveResult, project string, edit func(pcommon.Map)) pcommon.Map {
	t.Helper()
	traces := ptrace.NewTraces()
	rs := traces.ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("project_name", project)
	if edit != nil {
		edit(rs.Resource().Attributes())
	}
	rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty().SetName("s")
	dropped, err := StampResourceAttrs(context.Background(), a, ck, traces, result)
	if err != nil || dropped != 0 {
		t.Fatalf("stamp %s: dropped=%d err=%v", project, dropped, err)
	}
	return traces.ResourceSpans().At(0).Resource().Attributes()
}

func projectTypeAttr(attrs pcommon.Map) (string, bool) {
	v, ok := attrs.Get(resourceProjectTypeKey)
	if !ok {
		return "", false
	}
	return v.AsString(), true
}

func newTypedAuth(resolver projectResolver) (*Authenticator, *ResolveResult, string) {
	a := &Authenticator{cache: newCache(5*time.Minute, time.Hour), projects: resolver, log: slog.Default()}
	result := &ResolveResult{OrgID: "org-t", WorkspaceID: "ws-t", Projects: map[string]string{}}
	ck := "typed-key"
	a.cache.putPositive(ck, result)
	return a, result, ck
}

// G4 (TH-8787): a resource that sends no project_type, stamped with an
// Observe project, gets project_type "observe" so the converter links
// user.id. Other types, unknown types and a sender's own project_type are
// left alone.
func TestStampAddsObserveProjectTypeOnlyForObserveProjects(t *testing.T) {
	resolver := &typedRecordingResolver{known: map[string]ResolvedProject{
		"obs":  {ID: "id-obs", TraceType: "observe"},
		"exp":  {ID: "id-exp", TraceType: "experiment"},
		"anon": {ID: "id-anon"}, // type unread
	}}
	a, result, ck := newTypedAuth(resolver)

	for _, tc := range []struct {
		name     string
		project  string
		edit     func(pcommon.Map)
		want     string
		wantSent bool
	}{
		{"observe project, no project_type", "obs", nil, "observe", true},
		{"observe project, empty project_type", "obs", func(m pcommon.Map) { m.PutStr("project_type", "") }, "observe", true},
		{"experiment project, sender says experiment", "exp", func(m pcommon.Map) { m.PutStr("project_type", "experiment") }, "experiment", true},
		{"observe project, non-string project_type kept", "obs", func(m pcommon.Map) { m.PutInt("project_type", 7) }, "7", true},
		{"experiment project", "exp", nil, "", false},
		{"unknown type", "anon", nil, "", false},
		{"auto-created project", "new-from-header", nil, "observe", true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			attrs := stampOne(t, a, ck, result, tc.project, tc.edit)
			got, ok := projectTypeAttr(attrs)
			if ok != tc.wantSent || got != tc.want {
				t.Errorf("project_type = %q (present %v), want %q (present %v)", got, ok, tc.want, tc.wantSent)
			}
		})
	}
	if len(resolver.created) != 1 || resolver.created[0] != "new-from-header/observe" {
		t.Errorf("auto-create calls = %v, want one observe project", resolver.created)
	}
}

// A resolver that cannot read trace_type leaves looked-up projects as
// before; a project it auto-creates is still an Observe one.
func TestStampWithUntypedResolver(t *testing.T) {
	resolver := &recordingProjectResolver{known: map[string]string{"known": "id-known"}}
	a, result, ck := newTypedAuth(resolver)

	if got, ok := projectTypeAttr(stampOne(t, a, ck, result, "known", nil)); ok {
		t.Errorf("looked-up project with unknown type got project_type %q, want none", got)
	}
	if got, _ := projectTypeAttr(stampOne(t, a, ck, result, "fresh", nil)); got != "observe" {
		t.Errorf("auto-created project_type = %q, want observe", got)
	}
}

// The types reach the cached entry too, so a later request that finds the
// name cached (and so does no lookup) still stamps project_type; deleting
// the project forgets its type.
func TestProjectTypesMirroredIntoCacheAndEvicted(t *testing.T) {
	resolver := &typedRecordingResolver{known: map[string]ResolvedProject{
		"obs": {ID: "id-obs", TraceType: "observe"},
	}}
	a := &Authenticator{cache: newCache(5*time.Minute, time.Hour), projects: resolver, log: slog.Default()}
	cached := &ResolveResult{OrgID: "org-t", WorkspaceID: "ws-t", Projects: map[string]string{}}
	ck := "mirror-key"
	a.cache.putPositive(ck, cached)
	// Authenticate returns this exact cache result, not a same-scope copy.
	stampOne(t, a, ck, cached, "obs", nil)
	if got := cached.ProjectTypeInWorkspace("ws-t", "id-obs"); got != "observe" {
		t.Fatalf("cached type = %q, want observe", got)
	}
	if got := cached.ProjectTypeInWorkspace("ws-other", "id-obs"); got != "" {
		t.Errorf("type read through another workspace = %q, want empty", got)
	}

	// The cached entry now answers without a lookup and still stamps.
	resolver.known = nil
	if got, _ := projectTypeAttr(stampOne(t, a, ck, cached, "obs", nil)); got != "observe" {
		t.Errorf("cached project_type = %q, want observe", got)
	}

	if n := a.cache.evictProjectID("id-obs"); n != 1 {
		t.Fatalf("evicted entries = %d, want 1", n)
	}
	if got := cached.ProjectTypeInWorkspace("ws-t", "id-obs"); got != "" {
		t.Errorf("type after eviction = %q, want empty", got)
	}
}

func TestProjectTypePublicationRejectsReplacedResult(t *testing.T) {
	a := &Authenticator{cache: newCache(5*time.Minute, time.Hour)}
	old := &ResolveResult{OrgID: "org-t", WorkspaceID: "ws-t"}
	current := &ResolveResult{OrgID: "org-t", WorkspaceID: "ws-t"}
	a.cache.putPositive("key", old)
	a.cache.putPositive("key", current)
	if a.cache.addProjectTypesScoped("key", old, map[string]string{"id-obs": "observe"}) {
		t.Fatal("stale result published project type")
	}
	if got := current.ProjectTypeInWorkspace("ws-t", "id-obs"); got != "" {
		t.Fatalf("replacement inherited stale project type %q", got)
	}
	if !a.cache.addProjectTypesScoped("key", current, map[string]string{"id-obs": "observe"}) {
		t.Fatal("current result could not publish project type")
	}
}

// End to end on R2's real OpenRouter body: the X-Project-Name header names an
// Observe project, the stamp adds project_type "observe", and the converter
// then links user.id on the spans that carry it.
func TestOpenRouterHeaderProjectLinksUser(t *testing.T) {
	body, err := os.ReadFile("../../exporter/clickhouse25exporter/testdata/openrouter/OR5-real-free.json")
	if err != nil {
		t.Fatal(err)
	}
	projectID, orgID := uuid.NewString(), uuid.NewString()

	for _, tc := range []struct {
		name      string
		traceType string
		wantUser  bool
	}{
		{"observe project", "observe", true},
		{"experiment project", "experiment", false},
	} {
		t.Run(tc.name, func(t *testing.T) {
			var u ptrace.JSONUnmarshaler
			traces, err := u.UnmarshalTraces(body)
			if err != nil {
				t.Fatal(err)
			}
			// OpenRouter can only name the project by header.
			traces.ResourceSpans().At(0).Resource().Attributes().Remove("project_name")
			if n, err := ApplyProjectNameHeader(traces, ProjectNameValues{Canonical: []string{"or-broadcast"}}); err != nil || n != 1 {
				t.Fatalf("header applied = %d, err = %v", n, err)
			}

			resolver := &typedRecordingResolver{known: map[string]ResolvedProject{
				"or-broadcast": {ID: projectID, TraceType: tc.traceType},
			}}
			a := &Authenticator{cache: newCache(5*time.Minute, time.Hour), projects: resolver, log: slog.Default()}
			result := &ResolveResult{OrgID: orgID, WorkspaceID: "ws-or", Projects: map[string]string{}}
			a.cache.putPositive("or-key", result)
			if _, err := StampResourceAttrs(context.Background(), a, "or-key", traces, result); err != nil {
				t.Fatal(err)
			}

			rows, ids, err := chexp.ConvertWithIdentities(context.Background(), traces, nil)
			if err != nil {
				t.Fatal(err)
			}
			wantUser := detid.EndUserID(projectID, orgID, "user_r2_alice", "").String()
			linked := 0
			for _, r := range rows {
				if r["end_user_id"] == nil {
					continue
				}
				linked++
				if r["end_user_id"] != wantUser {
					t.Errorf("span %s end_user_id = %v, want %s", r["id"], r["end_user_id"], wantUser)
				}
			}
			if tc.wantUser {
				if linked != 2 { // root + generation carry user.id; the attempt does not
					t.Errorf("spans linked to the user = %d, want 2", linked)
				}
				if eus := ids.EndUsers(); len(eus) != 1 || eus[0].UserID != "user_r2_alice" {
					t.Errorf("end users = %+v, want one user_r2_alice", eus)
				}
			} else if linked != 0 || len(ids.EndUsers()) != 0 {
				t.Errorf("experiment project linked %d spans / %d end users, want none", linked, len(ids.EndUsers()))
			}
		})
	}
}

// PGResolver reads each project's trace_type in the lookup statement.
func TestResolveProjectsWithTypesReadsTraceType(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	obsID, expID := uuid.NewString(), uuid.NewString()
	for _, p := range []struct{ id, name, traceType string }{
		{obsID, "obs", "observe"},
		{expID, "exp", "experiment"},
	} {
		f.exec(`INSERT INTO tracer_project (id, name, organization_id, workspace_id, model_type, trace_type, source, tags, created_at, updated_at, deleted)
			VALUES ($1, $2, $3, $4, 'GenerativeLLM', $5, 'prototype', '[]', now(), now(), false)`, p.id, p.name, org, ws, p.traceType)
	}
	r := routingResolver(pool, columnsPresent)
	got, err := r.ResolveProjectsWithTypes(context.Background(), org, ws, []string{"obs", "exp", "missing"})
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != 2 || got["obs"] != (ResolvedProject{ID: obsID, TraceType: "observe"}) || got["exp"] != (ResolvedProject{ID: expID, TraceType: "experiment"}) {
		t.Errorf("ResolveProjectsWithTypes = %+v", got)
	}
	ids, err := r.ResolveProjects(context.Background(), org, ws, []string{"obs", "exp"})
	if err != nil || len(ids) != 2 || ids["obs"] != obsID || ids["exp"] != expID {
		t.Errorf("ResolveProjects = %v, %v", ids, err)
	}
}

// With the same name on an Observe and an Experiment project, the lookup keeps
// the Observe project for the name, and each project for its own type. The
// Experiment project has the lower id and is inserted first, so neither the id
// order nor the insert order can keep the Observe one by chance.
func TestPostgresResolveProjectsPrefersObserveForDuplicateName(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	expID, obsID := "00000000-0000-4000-8000-000000000001", "ffffffff-ffff-4fff-bfff-ffffffffffff"
	for _, p := range []struct{ id, traceType string }{
		{expID, "experiment"},
		{obsID, "observe"},
	} {
		f.exec(`INSERT INTO tracer_project (id, name, organization_id, workspace_id, model_type, trace_type, source, tags, created_at, updated_at, deleted)
			VALUES ($1, 'dup', $2, $3, 'GenerativeLLM', $4, 'prototype', '[]', now(), now(), false)`, p.id, org, ws, p.traceType)
	}
	r := routingResolver(pool, columnsPresent)
	got, err := r.ResolveProjectsWithTypes(context.Background(), org, ws, []string{"dup"})
	if err != nil {
		t.Fatal(err)
	}
	if got["dup"].ID != obsID || got["dup"].TraceType != "observe" {
		t.Errorf("duplicate name resolved to %+v, want the observe project %s", got["dup"], obsID)
	}
	_, byType, err := r.ResolveProjectsByType(context.Background(), org, ws, []string{"dup"})
	if err != nil {
		t.Fatal(err)
	}
	if len(byType["dup"]) != 2 || byType["dup"][ProjectTypeObserve].ID != obsID || byType["dup"][ProjectTypeExperiment].ID != expID {
		t.Errorf("duplicate name by type = %+v, want observe %s and experiment %s", byType["dup"], obsID, expID)
	}
}

// An Experiment resource whose name has only an Observe project, on the read
// pool and the writer, is stamped with that Observe project and keeps its
// project_type. Once the Experiment project exists, the same name, already
// cached, is looked up again and the resource reaches it.
func TestPostgresStampFindsExperimentCreatedAfterObserveLookup(t *testing.T) {
	v := newVersionAuth(t)
	now := time.Now()
	v.a.clock = func() time.Time { return now }
	insertProject := func(projectType string) string {
		id := uuid.NewString()
		v.f.exec(`INSERT INTO tracer_project (id, name, organization_id, workspace_id, model_type, trace_type, source, tags, created_at, updated_at, deleted)
			VALUES ($1, 'p', $2, $3, 'GenerativeLLM', $4, 'prototype', '[]', now(), now(), false)`, id, v.result.OrgID, v.result.WorkspaceID, projectType)
		return id
	}
	obs := insertProject(ProjectTypeObserve)
	td := versionRequest("", "")
	rss := td.ResourceSpans()
	sent := []string{ProjectTypeObserve, ProjectTypeExperiment}
	for i, projectType := range sent {
		rss.At(i).Resource().Attributes().PutStr("project_type", projectType)
	}
	dropped, err := StampResourceAttrs(context.Background(), v.a, v.key, td, v.result)
	if err != nil || dropped != 0 || rss.Len() != 2 {
		t.Fatalf("before experiment creation: dropped=%d retained=%d err=%v; want both resources stamped", dropped, rss.Len(), err)
	}
	for i, projectType := range sent {
		attrs := rss.At(i).Resource().Attributes()
		if got := getStrAttr(attrs, "fi.project_id"); got != obs {
			t.Errorf("before experiment creation: %s resource stamped %q, want the observe project %q", projectType, got, obs)
		}
		if got := getStrAttr(attrs, "project_type"); got != projectType {
			t.Errorf("before experiment creation: project_type = %q, want %q as sent", got, projectType)
		}
	}

	exp, version := insertProject(ProjectTypeExperiment), uuid.NewString()
	now = now.Add(noExperimentProjectTTL + time.Second)
	attrs := stampOne(t, v.a, v.key, v.result, "p", func(m pcommon.Map) {
		m.PutStr("project_type", ProjectTypeExperiment)
		m.PutStr("project_version_id", version)
	})
	if got, ver := getStrAttr(attrs, "fi.project_id"), getStrAttr(attrs, "fi.project_version_id"); got != exp || ver != version {
		t.Errorf("after experiment creation: project/version = %q/%q, want %q/%q", got, ver, exp, version)
	}
}

// typeScopedVersionResolver is fakeVersionResolver that also returns the live
// projects of each name by trace_type, as PGResolver does.
type typeScopedVersionResolver struct {
	*fakeVersionResolver
	byType map[string]map[string]ResolvedProject
}

func (r *typeScopedVersionResolver) ResolveProjectsByType(
	ctx context.Context, orgID, workspaceID string, names []string,
) (map[string]ResolvedProject, map[string]map[string]ResolvedProject, error) {
	found, err := r.ResolveProjectsWithTypes(ctx, orgID, workspaceID, names)
	if err != nil {
		return nil, nil, err
	}
	byType := map[string]map[string]ResolvedProject{}
	for _, n := range names {
		if projects, ok := r.byType[n]; ok {
			byType[n] = projects
		}
	}
	return found, byType, nil
}

// One batch names one project with live Observe and Experiment projects: a
// resource naming no project_type, or "observe", is stamped with the Observe
// project and stays unversioned; one naming "experiment" is stamped with the
// Experiment project and its version.
func TestStampRoutesExplicitProjectTypeForDuplicateName(t *testing.T) {
	obs := ResolvedProject{ID: "id-dup-obs", TraceType: ProjectTypeObserve}
	exp := ResolvedProject{ID: "id-dup-exp", TraceType: ProjectTypeExperiment}
	resolver := &typeScopedVersionResolver{
		fakeVersionResolver: newFakeVersionResolver(),
		byType:              map[string]map[string]ResolvedProject{"dup": {ProjectTypeObserve: obs, ProjectTypeExperiment: exp}},
	}
	resolver.known = map[string]ResolvedProject{"dup": obs}
	a, result, key := newTypedAuth(resolver)

	types := []string{"", ProjectTypeObserve, ProjectTypeExperiment}
	td := ptrace.NewTraces()
	for _, projectType := range types {
		rs := td.ResourceSpans().AppendEmpty()
		attrs := rs.Resource().Attributes()
		attrs.PutStr("project_name", "dup")
		if projectType != "" {
			attrs.PutStr("project_type", projectType)
		}
		attrs.PutStr("project_version_name", "run-1")
		rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	}
	if dropped, err := StampResourceAttrs(context.Background(), a, key, td, result); err != nil || dropped != 0 {
		t.Fatalf("stamp: dropped %d, err %v", dropped, err)
	}
	version := resolver.versions[projectVersionKey{project: exp.ID, name: "run-1"}]
	if version == "" || len(resolver.creates) != 1 {
		t.Fatalf("version creates = %+v, want one, for the experiment project", resolver.creates)
	}
	for i, want := range []struct{ project, version string }{
		{obs.ID, ""}, {obs.ID, ""}, {exp.ID, version},
	} {
		attrs := td.ResourceSpans().At(i).Resource().Attributes()
		if got := getStrAttr(attrs, "fi.project_id"); got != want.project {
			t.Errorf("project_type %q: fi.project_id = %q, want %q", types[i], got, want.project)
		}
		if got := getStrAttr(attrs, "fi.project_version_id"); got != want.version {
			t.Errorf("project_type %q: fi.project_version_id = %q, want %q", types[i], got, want.version)
		}
	}
	ids, _ := result.ProjectIDsInWorkspace(result.WorkspaceID)
	if _, ok := ids[exp.ID]; !ok {
		t.Errorf("project ids resolved through the key = %v, want the experiment project too", ids)
	}
	if _, err := result.ProjectPIIRedactionInWorkspace(result.WorkspaceID, exp.ID); err != nil {
		t.Errorf("experiment project PII setting unknown: %v", err)
	}
}

// laggingResolver has a read view and a primary view of the live projects of
// each name by trace_type, as PGResolver's read and write pools can differ
// while a replica lags. Its auto-create returns the primary's Observe project
// of the name, or a new one.
type laggingResolver struct {
	mu            sync.Mutex
	read, primary map[string]map[string]ResolvedProject
	primaryErr    error
	readCalls     int
	primaryCalls  int
	created       []string
	// onRead runs after a read-view lookup has read its rows and before it
	// returns them.
	onRead func()
}

func byTypeView(view map[string]map[string]ResolvedProject, names []string) (map[string]ResolvedProject, map[string]map[string]ResolvedProject) {
	found := map[string]ResolvedProject{}
	byType := map[string]map[string]ResolvedProject{}
	for _, n := range names {
		projects := view[n]
		if len(projects) == 0 {
			continue
		}
		byType[n] = map[string]ResolvedProject{}
		for traceType, p := range projects {
			byType[n][traceType] = p
		}
		if p, ok := projects[ProjectTypeObserve]; ok {
			found[n] = p
		} else {
			found[n] = projects[ProjectTypeExperiment]
		}
	}
	return found, byType
}

func (r *laggingResolver) ResolveProjects(ctx context.Context, org, ws string, names []string) (map[string]string, error) {
	found, _, err := r.ResolveProjectsByType(ctx, org, ws, names)
	out := map[string]string{}
	for n, p := range found {
		out[n] = p.ID
	}
	return out, err
}

func (r *laggingResolver) ResolveProjectsByType(_ context.Context, _, _ string, names []string) (map[string]ResolvedProject, map[string]map[string]ResolvedProject, error) {
	r.mu.Lock()
	r.readCalls++
	found, byType := byTypeView(r.read, names)
	hook := r.onRead
	r.mu.Unlock()
	if hook != nil {
		hook()
	}
	return found, byType, nil
}

func (r *laggingResolver) ResolveProjectsByTypeOnPrimary(_ context.Context, _, _ string, names []string) (map[string]ResolvedProject, map[string]map[string]ResolvedProject, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.primaryCalls++
	if r.primaryErr != nil {
		return nil, nil, r.primaryErr
	}
	found, byType := byTypeView(r.primary, names)
	return found, byType, nil
}

func (r *laggingResolver) GetOrCreateProject(_ context.Context, _, _, name, traceType string) (string, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.created = append(r.created, name+"/"+traceType)
	if p, ok := r.primary[name][traceType]; ok {
		return p.ID, nil
	}
	return "created-" + name, nil
}

var _ primaryProjectResolver = (*laggingResolver)(nil)
var _ primaryProjectResolver = (*PGResolver)(nil)

// typedTraces is one ResourceSpans per entry of types, each naming project
// with that project_type ("" names none).
func typedTraces(project string, types ...string) ptrace.Traces {
	td := ptrace.NewTraces()
	for _, projectType := range types {
		rs := td.ResourceSpans().AppendEmpty()
		rs.Resource().Attributes().PutStr("project_name", project)
		if projectType != "" {
			rs.Resource().Attributes().PutStr("project_type", projectType)
		}
		rs.ScopeSpans().AppendEmpty().Spans().AppendEmpty()
	}
	return td
}

func withType(projectType string) func(pcommon.Map) {
	return func(m pcommon.Map) { m.PutStr("project_type", projectType) }
}

// An Experiment committed on the writer under a cached Observe name is
// stamped while the read pool still shows only the Observe project: the
// writer is read once. When the writer cannot answer, the request is retried
// rather than dropped. When the writer shows no Experiment either, the
// Experiment resource takes the name's own Observe project.
func TestStampConfirmsExperimentOnPrimaryWhenReadPoolLags(t *testing.T) {
	obs := ResolvedProject{ID: "id-lag-obs", TraceType: ProjectTypeObserve}
	exp := ResolvedProject{ID: "id-lag-exp", TraceType: ProjectTypeExperiment}
	newResolver := func() *laggingResolver {
		return &laggingResolver{
			read:    map[string]map[string]ResolvedProject{"p": {ProjectTypeObserve: obs}},
			primary: map[string]map[string]ResolvedProject{"p": {ProjectTypeObserve: obs, ProjectTypeExperiment: exp}},
		}
	}

	t.Run("primary has the experiment", func(t *testing.T) {
		resolver := newResolver()
		a, result, key := newTypedAuth(resolver)
		if got := getStrAttr(stampOne(t, a, key, result, "p", nil), "fi.project_id"); got != obs.ID {
			t.Fatalf("untyped resource stamped %q, want %q", got, obs.ID)
		}
		attrs := stampOne(t, a, key, result, "p", withType(ProjectTypeExperiment))
		if got := getStrAttr(attrs, "fi.project_id"); got != exp.ID {
			t.Errorf("experiment resource stamped %q, want %q", got, exp.ID)
		}
		if resolver.primaryCalls != 1 || len(resolver.created) != 0 {
			t.Errorf("primary calls %d, creates %v; want 1 and none", resolver.primaryCalls, resolver.created)
		}
	})

	t.Run("primary unavailable", func(t *testing.T) {
		resolver := newResolver()
		resolver.primaryErr = errors.New("primary unavailable")
		a, result, key := newTypedAuth(resolver)
		td := typedTraces("p", ProjectTypeExperiment, "")
		dropped, err := StampResourceAttrs(context.Background(), a, key, td, result)
		if !errors.Is(err, ErrProjectResolutionUnavailable) || dropped != 0 || td.ResourceSpans().Len() != 2 {
			t.Fatalf("dropped=%d retained=%d err=%v; want a retryable error and nothing dropped", dropped, td.ResourceSpans().Len(), err)
		}
	})

	t.Run("writer has no experiment either: the name's own project", func(t *testing.T) {
		resolver := newResolver()
		delete(resolver.primary["p"], ProjectTypeExperiment)
		a, result, key := newTypedAuth(resolver)
		td := typedTraces("p", ProjectTypeExperiment, "")
		dropped, err := StampResourceAttrs(context.Background(), a, key, td, result)
		if err != nil || dropped != 0 || td.ResourceSpans().Len() != 2 {
			t.Fatalf("dropped=%d retained=%d err=%v; want both resources stamped", dropped, td.ResourceSpans().Len(), err)
		}
		for i := 0; i < td.ResourceSpans().Len(); i++ {
			if got := getStrAttr(td.ResourceSpans().At(i).Resource().Attributes(), "fi.project_id"); got != obs.ID {
				t.Errorf("resource %d stamped %q, want %q", i, got, obs.ID)
			}
		}
		if got, _ := projectTypeAttr(td.ResourceSpans().At(0).Resource().Attributes()); got != ProjectTypeExperiment {
			t.Errorf("experiment resource project_type = %q, want %q as sent", got, ProjectTypeExperiment)
		}
		if resolver.primaryCalls != 1 || len(resolver.created) != 0 {
			t.Errorf("primary calls %d, creates %v; want 1 and none", resolver.primaryCalls, resolver.created)
		}
	})
}

// The same with PostgreSQL: the read pool is a database that has only the
// Observe project, the primary one that has both. The writer read keeps the
// replica lookup's organization and workspace predicates: a same-name
// Experiment project in another workspace of the organization, or in another
// organization, is never reached. Until the one in the key's own scope exists,
// the Experiment resource takes the name's own Observe project, and a name
// whose only projects are in other scopes is retried.
func TestPostgresStampConfirmsExperimentOnPrimaryWhenReadPoolLags(t *testing.T) {
	read, primary := routingDatabase(t), routingDatabase(t)
	org, otherOrg := uuid.NewString(), uuid.NewString()
	ws, otherWS := uuid.NewString(), uuid.NewString()
	obs, exp := uuid.NewString(), uuid.NewString()
	inOtherWS, inOtherOrg := uuid.NewString(), uuid.NewString()
	onlyInOtherWS, onlyInOtherOrg := uuid.NewString(), uuid.NewString()
	insert := func(pool *pgxpool.Pool, id, name, orgID, wsID, traceType string) {
		f := routingFixture{t: t, pool: pool}
		f.exec(`INSERT INTO tracer_project (id, name, organization_id, workspace_id, model_type, trace_type, source, tags, created_at, updated_at, deleted)
			VALUES ($1, $2, $3, $4, 'GenerativeLLM', $5, 'prototype', '[]', now(), now(), false)`, id, name, orgID, wsID, traceType)
	}
	insert(read, obs, "p", org, ws, ProjectTypeObserve)
	insert(primary, obs, "p", org, ws, ProjectTypeObserve)
	insert(primary, inOtherWS, "p", org, otherWS, ProjectTypeExperiment)
	insert(primary, inOtherOrg, "p", otherOrg, ws, ProjectTypeExperiment)
	insert(primary, onlyInOtherWS, "q", org, otherWS, ProjectTypeExperiment)
	insert(primary, onlyInOtherOrg, "q", otherOrg, ws, ProjectTypeExperiment)

	columns := newRoutingColumns(slog.Default())
	columns.set(columnsPresent)
	a, result, key := newTypedAuth(&PGResolver{read: read, write: primary, columns: columns})
	now := time.Now()
	a.clock = func() time.Time { return now }
	result.OrgID, result.WorkspaceID = org, ws
	if got := getStrAttr(stampOne(t, a, key, result, "p", nil), "fi.project_id"); got != obs {
		t.Fatalf("untyped resource stamped %q, want %q", got, obs)
	}

	// "p" has Experiment projects in other scopes only: the resource takes
	// the name's own Observe project and keeps its project_type.
	attrs := stampOne(t, a, key, result, "p", withType(ProjectTypeExperiment))
	if got := getStrAttr(attrs, "fi.project_id"); got != obs {
		t.Fatalf("out-of-scope experiments only: stamped %q, want the observe project %q", got, obs)
	}
	if got, _ := projectTypeAttr(attrs); got != ProjectTypeExperiment {
		t.Errorf("experiment resource project_type = %q, want %q as sent", got, ProjectTypeExperiment)
	}
	if id, ok := result.GetProjectOfTypeInWorkspace(result.WorkspaceID, "p", ProjectTypeExperiment); ok {
		t.Fatalf("experiment resolved to %q outside the key's scope", id)
	}

	// "q" has projects in other scopes only: it is retried.
	td := typedTraces("q", ProjectTypeExperiment)
	dropped, err := StampResourceAttrs(context.Background(), a, key, td, result)
	if !errors.Is(err, ErrProjectResolutionUnavailable) || dropped != 0 || td.ResourceSpans().Len() != 1 {
		t.Fatalf("out-of-scope projects only: dropped=%d retained=%d err=%v; want a retryable error", dropped, td.ResourceSpans().Len(), err)
	}
	// The refusal is the one a name with no project anywhere gets: a project
	// of another scope leaves no trace in the answer.
	absent := typedTraces("absent", ProjectTypeExperiment)
	if _, absentErr := StampResourceAttrs(context.Background(), a, key, absent, result); absentErr == nil || absentErr.Error() != err.Error() {
		t.Errorf("out-of-scope refusal %v, want the one for a name with no project: %v", err, absentErr)
	}
	ids, _ := result.ProjectIDsInWorkspace(result.WorkspaceID)
	for _, foreign := range []string{inOtherWS, inOtherOrg, onlyInOtherWS, onlyInOtherOrg} {
		if _, ok := ids[foreign]; ok {
			t.Errorf("project %s of another scope is resolved through the key", foreign)
		}
	}

	insert(primary, exp, "p", org, ws, ProjectTypeExperiment)
	now = now.Add(noExperimentProjectTTL + time.Second)
	if got := getStrAttr(stampOne(t, a, key, result, "p", withType(ProjectTypeExperiment)), "fi.project_id"); got != exp {
		t.Errorf("experiment resource stamped %q, want %q", got, exp)
	}
}

// The writer is read at most once per lookup: every requested Experiment
// project the read pool lacks is read in one batch, and the writer is not read
// when the read pool already shows the Experiment project.
func TestWriterReadAtMostOncePerLookup(t *testing.T) {
	obsA := ResolvedProject{ID: "id-once-a-obs", TraceType: ProjectTypeObserve}
	expA := ResolvedProject{ID: "id-once-a-exp", TraceType: ProjectTypeExperiment}
	expB := ResolvedProject{ID: "id-once-b-exp", TraceType: ProjectTypeExperiment}

	t.Run("two names missing on the read pool", func(t *testing.T) {
		resolver := &laggingResolver{
			read: map[string]map[string]ResolvedProject{"a": {ProjectTypeObserve: obsA}},
			primary: map[string]map[string]ResolvedProject{
				"a": {ProjectTypeObserve: obsA, ProjectTypeExperiment: expA},
				"b": {ProjectTypeExperiment: expB},
			},
		}
		a, result, key := newTypedAuth(resolver)
		td := typedTraces("a", ProjectTypeExperiment)
		typedTraces("b", ProjectTypeExperiment).ResourceSpans().MoveAndAppendTo(td.ResourceSpans())
		if dropped, err := StampResourceAttrs(context.Background(), a, key, td, result); err != nil || dropped != 0 {
			t.Fatalf("stamp: dropped=%d err=%v", dropped, err)
		}
		for i, want := range []string{expA.ID, expB.ID} {
			if got := getStrAttr(td.ResourceSpans().At(i).Resource().Attributes(), "fi.project_id"); got != want {
				t.Errorf("resource %d stamped %q, want %q", i, got, want)
			}
		}
		if resolver.primaryCalls != 1 || len(resolver.created) != 0 {
			t.Errorf("primary calls %d, creates %v; want 1 and none", resolver.primaryCalls, resolver.created)
		}
	})

	t.Run("read pool already shows the experiment", func(t *testing.T) {
		both := map[string]map[string]ResolvedProject{"a": {ProjectTypeObserve: obsA, ProjectTypeExperiment: expA}}
		resolver := &laggingResolver{read: both, primary: both}
		a, result, key := newTypedAuth(resolver)
		if got := getStrAttr(stampOne(t, a, key, result, "a", withType(ProjectTypeExperiment)), "fi.project_id"); got != expA.ID {
			t.Errorf("experiment resource stamped %q, want %q", got, expA.ID)
		}
		if resolver.primaryCalls != 0 {
			t.Errorf("primary calls %d, want 0", resolver.primaryCalls)
		}
	})
}

// The writer read and the retry decision log counts only, and the retry the
// resource kind: no project name, organization or workspace reaches the log.
// Every attempt that is refused as retryable logs its retry. The name has no
// project on the read pool or the writer, so every attempt reads the writer
// and is retried.
func TestWriterReadLogsCountsOnly(t *testing.T) {
	const name = "lagging-name-not-logged"
	resolver := &laggingResolver{
		read:    map[string]map[string]ResolvedProject{},
		primary: map[string]map[string]ResolvedProject{},
	}
	a, result, key := newTypedAuth(resolver)
	var buf bytes.Buffer
	a.log = slog.New(slog.NewJSONHandler(&buf, nil))
	td := typedTraces(name, ProjectTypeExperiment)
	for attempt := 1; attempt <= 2; attempt++ {
		if _, err := StampResourceAttrs(context.Background(), a, key, td, result); !errors.Is(err, ErrProjectResolutionUnavailable) {
			t.Fatalf("attempt %d: err = %v, want a retryable error", attempt, err)
		}
	}

	var msgs []string
	retries := 0
	dec := json.NewDecoder(bytes.NewReader(buf.Bytes()))
	for dec.More() {
		var record map[string]any
		if err := dec.Decode(&record); err != nil {
			t.Fatal(err)
		}
		msg := fmt.Sprint(record[slog.MessageKey])
		msgs = append(msgs, msg)
		for k, v := range record {
			switch k {
			case slog.TimeKey, slog.LevelKey, slog.MessageKey:
				continue
			case "kind":
				// The resource kind is the only string attribute allowed.
				if v != ProjectTypeExperiment {
					t.Errorf("log attribute %q = %v, want %q", k, v, ProjectTypeExperiment)
				}
				continue
			}
			if _, ok := v.(float64); !ok {
				t.Errorf("log attribute %q = %v, want a count", k, v)
			}
		}
		if strings.Contains(msg, "retrying") {
			retries++
			if record["kind"] != ProjectTypeExperiment || record["names"] != float64(1) {
				t.Errorf("retry record = %v, want kind %q and a count of 1", record, ProjectTypeExperiment)
			}
		}
	}
	if len(msgs) != 4 || retries != 2 {
		t.Errorf("log records = %q, want the writer read and the retry on each of 2 attempts", msgs)
	}
	for _, private := range []string{name, result.OrgID, result.WorkspaceID} {
		if strings.Contains(buf.String(), private) {
			t.Errorf("log contains %q: %s", private, buf.String())
		}
	}
}

// Observe is auto-created only for a name an untyped or "observe" resource
// needs: an Experiment-only request for an unseen name creates nothing and is
// retried. A mixed request creates the Observe project its untyped resource
// takes; its Experiment resource, whose name has no Experiment project on the
// read pool or the writer, takes that Observe project too.
func TestStampCreatesObserveOnlyWhenAResourceNeedsIt(t *testing.T) {
	resolver := &laggingResolver{read: map[string]map[string]ResolvedProject{}, primary: map[string]map[string]ResolvedProject{}}
	a, result, key := newTypedAuth(resolver)

	td := typedTraces("experiment-only", ProjectTypeExperiment)
	dropped, err := StampResourceAttrs(context.Background(), a, key, td, result)
	if !errors.Is(err, ErrProjectResolutionUnavailable) || dropped != 0 || td.ResourceSpans().Len() != 1 {
		t.Fatalf("experiment-only: dropped=%d retained=%d err=%v; want a retryable error", dropped, td.ResourceSpans().Len(), err)
	}
	if len(resolver.created) != 0 {
		t.Fatalf("experiment-only request created %v", resolver.created)
	}

	td = typedTraces("mixed", ProjectTypeExperiment, "")
	dropped, err = StampResourceAttrs(context.Background(), a, key, td, result)
	if err != nil || dropped != 0 || td.ResourceSpans().Len() != 2 {
		t.Fatalf("mixed: dropped=%d retained=%d err=%v; want both resources stamped", dropped, td.ResourceSpans().Len(), err)
	}
	for i, want := range []string{ProjectTypeExperiment, ProjectTypeObserve} {
		attrs := td.ResourceSpans().At(i).Resource().Attributes()
		if got := getStrAttr(attrs, "fi.project_id"); got != "created-mixed" {
			t.Errorf("resource %d stamped %q, want the created Observe project", i, got)
		}
		if got, _ := projectTypeAttr(attrs); got != want {
			t.Errorf("resource %d project_type = %q, want %q", i, got, want)
		}
	}
	if len(resolver.created) != 1 || resolver.created[0] != "mixed/observe" {
		t.Errorf("creates = %v, want one Observe project for mixed", resolver.created)
	}
}

// An "experiment" resource whose name has no Experiment project on the read
// pool or the writer, but has its own Observe project, is stamped with that
// Observe project, keeps the project_type it was sent with and stays
// unversioned. Nothing is created and the writer is read once, whether an
// earlier untyped request cached the name or an untyped resource of the name
// comes in the same request. Once an Experiment project of the name exists,
// the next request reaches it.
func TestStampExperimentResourceTakesNamesOwnProjectWithoutExperiment(t *testing.T) {
	obs := ResolvedProject{ID: "id-own-obs", TraceType: ProjectTypeObserve}
	exp := ResolvedProject{ID: "id-own-exp", TraceType: ProjectTypeExperiment}
	for _, tc := range []struct {
		name   string
		cached bool
		types  []string
	}{
		{"experiment resource, name cached by an untyped request", true, []string{ProjectTypeExperiment}},
		{"experiment resource, name not cached", false, []string{ProjectTypeExperiment}},
		{"untyped and experiment resources", false, []string{"", ProjectTypeExperiment}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			resolver := &laggingResolver{
				read:    map[string]map[string]ResolvedProject{"p": {ProjectTypeObserve: obs}},
				primary: map[string]map[string]ResolvedProject{"p": {ProjectTypeObserve: obs}},
			}
			a, result, key := newTypedAuth(resolver)
			now := time.Now()
			a.clock = func() time.Time { return now }
			if tc.cached {
				if got := getStrAttr(stampOne(t, a, key, result, "p", nil), "fi.project_id"); got != obs.ID {
					t.Fatalf("untyped resource stamped %q, want %q", got, obs.ID)
				}
			}
			td := typedTraces("p", tc.types...)
			for i, projectType := range tc.types {
				if projectType == ProjectTypeExperiment {
					td.ResourceSpans().At(i).Resource().Attributes().PutStr("project_version_name", "run-1")
				}
			}
			dropped, err := StampResourceAttrs(context.Background(), a, key, td, result)
			if err != nil || dropped != 0 || td.ResourceSpans().Len() != len(tc.types) {
				t.Fatalf("dropped=%d retained=%d err=%v; want every resource stamped", dropped, td.ResourceSpans().Len(), err)
			}
			for i, projectType := range tc.types {
				attrs := td.ResourceSpans().At(i).Resource().Attributes()
				if got := getStrAttr(attrs, "fi.project_id"); got != obs.ID {
					t.Errorf("resource %d stamped %q, want the observe project %q", i, got, obs.ID)
				}
				want := projectType
				if want == "" {
					want = ProjectTypeObserve
				}
				if got, _ := projectTypeAttr(attrs); got != want {
					t.Errorf("resource %d project_type = %q, want %q", i, got, want)
				}
				if got := getStrAttr(attrs, "fi.project_version_id"); got != "" {
					t.Errorf("resource %d versioned %q under an observe project", i, got)
				}
			}
			if resolver.primaryCalls != 1 || len(resolver.created) != 0 {
				t.Errorf("primary calls %d, creates %v; want 1 and none", resolver.primaryCalls, resolver.created)
			}
			if id, ok := result.GetProjectOfTypeInWorkspace(result.WorkspaceID, "p", ProjectTypeExperiment); ok {
				t.Errorf("name resolved to experiment project %q, want none", id)
			}

			resolver.mu.Lock()
			resolver.read["p"][ProjectTypeExperiment] = exp
			resolver.primary["p"][ProjectTypeExperiment] = exp
			resolver.mu.Unlock()
			now = now.Add(noExperimentProjectTTL + time.Second)
			if got := getStrAttr(stampOne(t, a, key, result, "p", withType(ProjectTypeExperiment)), "fi.project_id"); got != exp.ID {
				t.Errorf("after the experiment project exists: stamped %q, want %q", got, exp.ID)
			}
		})
	}
}

// A resolver that cannot read projects by type cannot show that a typed
// resource has no project: an "experiment" resource is retried, not dropped.
func TestStampWithNameOnlyResolverNeverDropsTypedResources(t *testing.T) {
	resolver := &recordingProjectResolver{known: map[string]string{"known": "id-known"}}
	a, result, ck := newTypedAuth(resolver)
	td := typedTraces("known", ProjectTypeExperiment)
	dropped, err := StampResourceAttrs(context.Background(), a, ck, td, result)
	if !errors.Is(err, ErrProjectResolutionUnavailable) || dropped != 0 || td.ResourceSpans().Len() != 1 {
		t.Fatalf("experiment resource: dropped=%d retained=%d err=%v; want a retryable error", dropped, td.ResourceSpans().Len(), err)
	}
}

// A resolver that reads projects by type but cannot read the writer cannot
// show that the writer has no Experiment project: an "experiment" resource of
// a name with only an Observe project is retried, not given that project.
func TestStampWithoutWriterReadRetriesExperimentResource(t *testing.T) {
	obs := ResolvedProject{ID: "id-no-writer-obs", TraceType: ProjectTypeObserve}
	resolver := &typeScopedVersionResolver{
		fakeVersionResolver: newFakeVersionResolver(),
		byType:              map[string]map[string]ResolvedProject{"p": {ProjectTypeObserve: obs}},
	}
	resolver.known = map[string]ResolvedProject{"p": obs}
	a, result, key := newTypedAuth(resolver)
	td := typedTraces("p", ProjectTypeExperiment, "")
	dropped, err := StampResourceAttrs(context.Background(), a, key, td, result)
	if !errors.Is(err, ErrProjectResolutionUnavailable) || dropped != 0 || td.ResourceSpans().Len() != 2 {
		t.Fatalf("dropped=%d retained=%d err=%v; want a retryable error and nothing dropped", dropped, td.ResourceSpans().Len(), err)
	}
}

// A project id is never reachable before its type: a reader that finds the
// newly resolved Observe project already sees "observe", so pricing never
// snapshots an empty type for it. The interleaving is timing-dependent, so
// the check repeats.
func TestNewlyVisibleProjectAlreadyHasItsType(t *testing.T) {
	for i := 0; i < 300; i++ {
		obs := ResolvedProject{ID: fmt.Sprintf("id-vis-obs-%d", i), TraceType: ProjectTypeObserve}
		exp := ResolvedProject{ID: fmt.Sprintf("id-vis-exp-%d", i), TraceType: ProjectTypeExperiment}
		resolver := &laggingResolver{
			read:    map[string]map[string]ResolvedProject{"p": {ProjectTypeObserve: obs, ProjectTypeExperiment: exp}},
			primary: map[string]map[string]ResolvedProject{"p": {ProjectTypeObserve: obs, ProjectTypeExperiment: exp}},
		}
		a, result, key := newTypedAuth(resolver)
		var wg sync.WaitGroup
		stop := make(chan struct{})
		var bad atomic.Value
		wg.Add(1)
		go func() {
			defer wg.Done()
			for {
				if id, ok := result.GetProjectOfTypeInWorkspace(result.WorkspaceID, "p", ProjectTypeObserve); ok {
					if got := result.ProjectTypeInWorkspace(result.WorkspaceID, id); got != ProjectTypeObserve {
						bad.Store(fmt.Sprintf("project %s visible with type %q", id, got))
					}
					return
				}
				select {
				case <-stop:
					return
				default:
				}
			}
		}()
		stampOne(t, a, key, result, "p", withType(ProjectTypeObserve))
		close(stop)
		wg.Wait()
		if msg, _ := bad.Load().(string); msg != "" {
			t.Fatal(msg)
		}
	}
}

// workspaceLaggingResolver keys its read and primary project views by workspace
// so tests can prove per-workspace isolation of the negative cache.
type workspaceLaggingResolver struct {
	mu           sync.Mutex
	read         map[string]map[string]map[string]ResolvedProject
	primary      map[string]map[string]map[string]ResolvedProject
	readCalls    int
	primaryCalls int
}

func (r *workspaceLaggingResolver) ResolveProjects(ctx context.Context, org, ws string, names []string) (map[string]string, error) {
	found, _, err := r.ResolveProjectsByType(ctx, org, ws, names)
	out := make(map[string]string, len(found))
	for n, p := range found {
		out[n] = p.ID
	}
	return out, err
}

func (r *workspaceLaggingResolver) ResolveProjectsByType(_ context.Context, _, ws string, names []string) (map[string]ResolvedProject, map[string]map[string]ResolvedProject, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.readCalls++
	found, byType := byTypeView(r.read[ws], names)
	return found, byType, nil
}

func (r *workspaceLaggingResolver) ResolveProjectsByTypeOnPrimary(_ context.Context, _, ws string, names []string) (map[string]ResolvedProject, map[string]map[string]ResolvedProject, error) {
	r.mu.Lock()
	defer r.mu.Unlock()
	r.primaryCalls++
	found, byType := byTypeView(r.primary[ws], names)
	return found, byType, nil
}

func (r *workspaceLaggingResolver) GetOrCreateProject(_ context.Context, _, _, name, _ string) (string, error) {
	return "created-" + name, nil
}

// A workspace remembers for noExperimentProjectTTL that a name with its own
// project has no Experiment project: repeated experiment-typed requests on the
// same key or another key in the same workspace do not keep hitting the writer,
// while another workspace is unaffected. Expiry or project invalidation lets a
// newly created Experiment project be discovered immediately.
func TestNoExperimentProjectNegativeCachePerWorkspace(t *testing.T) {
	obsWS1 := ResolvedProject{ID: "id-nc-ws1-obs", TraceType: ProjectTypeObserve}
	expWS1 := ResolvedProject{ID: "id-nc-ws1-exp", TraceType: ProjectTypeExperiment}
	obsWS2 := ResolvedProject{ID: "id-nc-ws2-obs", TraceType: ProjectTypeObserve}
	expWS2 := ResolvedProject{ID: "id-nc-ws2-exp", TraceType: ProjectTypeExperiment}

	resolver := &workspaceLaggingResolver{
		read: map[string]map[string]map[string]ResolvedProject{
			"ws-1": {"p": {ProjectTypeObserve: obsWS1}},
			"ws-2": {"p": {ProjectTypeObserve: obsWS2}},
		},
		primary: map[string]map[string]map[string]ResolvedProject{
			"ws-1": {"p": {ProjectTypeObserve: obsWS1}},
			"ws-2": {"p": {ProjectTypeObserve: obsWS2, ProjectTypeExperiment: expWS2}},
		},
	}
	a, result1, key1 := newTypedAuth(resolver)
	result1.OrgID = "org-1"
	result1.WorkspaceID = "ws-1"
	now := time.Now()
	a.clock = func() time.Time { return now }

	// First experiment request in ws-1 reads replica and primary, learns there
	// is no Experiment project, and stamps the Observe project.
	attrs := stampOne(t, a, key1, result1, "p", withType(ProjectTypeExperiment))
	if got := getStrAttr(attrs, "fi.project_id"); got != obsWS1.ID {
		t.Fatalf("first ws-1 request stamped %q, want %q", got, obsWS1.ID)
	}
	if got, _ := projectTypeAttr(attrs); got != ProjectTypeExperiment {
		t.Errorf("first ws-1 request project_type = %q, want %q", got, ProjectTypeExperiment)
	}
	if resolver.readCalls != 1 || resolver.primaryCalls != 1 {
		t.Fatalf("after first ws-1 request: readCalls=%d primaryCalls=%d, want 1 and 1", resolver.readCalls, resolver.primaryCalls)
	}

	// Second experiment request on the same key hits the negative cache with
	// zero DB reads.
	attrs = stampOne(t, a, key1, result1, "p", withType(ProjectTypeExperiment))
	if got := getStrAttr(attrs, "fi.project_id"); got != obsWS1.ID {
		t.Fatalf("cached ws-1 request stamped %q, want %q", got, obsWS1.ID)
	}
	if resolver.readCalls != 1 || resolver.primaryCalls != 1 {
		t.Fatalf("after cached ws-1 request: readCalls=%d primaryCalls=%d, want 1 and 1", resolver.readCalls, resolver.primaryCalls)
	}

	// A second API key in the same workspace shares the per-workspace negative
	// cache: it resolves the Observe project once on the read pool and never
	// queries the writer.
	key1b := CacheKey("k-typed-1b", "s-typed-1b")
	result1b := &ResolveResult{OrgID: "org-1", WorkspaceID: "ws-1", Projects: map[string]string{}}
	a.cache.putPositive(key1b, result1b)
	attrs = stampOne(t, a, key1b, result1b, "p", withType(ProjectTypeExperiment))
	if got := getStrAttr(attrs, "fi.project_id"); got != obsWS1.ID {
		t.Fatalf("second key in ws-1 stamped %q, want %q", got, obsWS1.ID)
	}
	if resolver.readCalls != 2 || resolver.primaryCalls != 1 {
		t.Fatalf("after second key in ws-1: readCalls=%d primaryCalls=%d, want 2 and 1", resolver.readCalls, resolver.primaryCalls)
	}
	attrs = stampOne(t, a, key1b, result1b, "p", withType(ProjectTypeExperiment))
	if got := getStrAttr(attrs, "fi.project_id"); got != obsWS1.ID {
		t.Fatalf("repeat on second key in ws-1 stamped %q, want %q", got, obsWS1.ID)
	}
	if resolver.readCalls != 2 || resolver.primaryCalls != 1 {
		t.Fatalf("after repeat on second key in ws-1: readCalls=%d primaryCalls=%d, want 2 and 1", resolver.readCalls, resolver.primaryCalls)
	}

	// A key in another workspace of the same org is isolated from ws-1's
	// negative cache and discovers ws-2's Experiment project on the primary.
	key2 := CacheKey("k-typed-2", "s-typed-2")
	result2 := &ResolveResult{OrgID: "org-1", WorkspaceID: "ws-2", Projects: map[string]string{}}
	a.cache.putPositive(key2, result2)
	attrs = stampOne(t, a, key2, result2, "p", withType(ProjectTypeExperiment))
	if got := getStrAttr(attrs, "fi.project_id"); got != expWS2.ID {
		t.Fatalf("ws-2 request stamped %q, want %q", got, expWS2.ID)
	}
	if resolver.primaryCalls != 2 {
		t.Fatalf("after ws-2 request: primaryCalls=%d, want 2", resolver.primaryCalls)
	}

	// Project invalidation with the new Experiment project's ID leaves "p" ->
	// obsWS1.ID in result1's positive cache, so only the epoch fence clears
	// ws-1's negative cache before TTL expiry.
	resolver.mu.Lock()
	resolver.read["ws-1"]["p"][ProjectTypeExperiment] = expWS1
	resolver.primary["ws-1"]["p"][ProjectTypeExperiment] = expWS1
	resolver.mu.Unlock()
	a.cache.invalidateProjectIDs("org-1", []string{expWS1.ID})
	if got, ok := result1.GetProjectInWorkspace("ws-1", "p"); !ok || got != obsWS1.ID {
		t.Fatalf("positive cache after new-experiment invalidation = (%q, %v), want (%q, true)", got, ok, obsWS1.ID)
	}
	attrs = stampOne(t, a, key1, result1, "p", withType(ProjectTypeExperiment))
	if got := getStrAttr(attrs, "fi.project_id"); got != expWS1.ID {
		t.Fatalf("after invalidation ws-1 stamped %q, want %q", got, expWS1.ID)
	}

	// A name with no project at all in ws-1 is never negatively cached and
	// keeps retrying against the primary.
	missingTD := typedTraces("nonexistent", ProjectTypeExperiment)
	prevPrimary := resolver.primaryCalls
	for attempt := 1; attempt <= 2; attempt++ {
		if _, err := StampResourceAttrs(context.Background(), a, key1, missingTD, result1); !errors.Is(err, ErrProjectResolutionUnavailable) {
			t.Fatalf("nonexistent attempt %d: err=%v, want ErrProjectResolutionUnavailable", attempt, err)
		}
	}
	if resolver.primaryCalls != prevPrimary+2 {
		t.Fatalf("nonexistent primaryCalls=%d, want %d (must not be negatively cached)", resolver.primaryCalls, prevPrimary+2)
	}
}
