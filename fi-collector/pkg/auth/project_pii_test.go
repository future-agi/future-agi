package auth

import (
	"context"
	"errors"
	"testing"
	"time"

	"github.com/google/uuid"
)

// piiCreatingResolver auto-creates like typedRecordingResolver and reports the
// PII redaction setting of the project it returns, as PGResolver does.
type piiCreatingResolver struct {
	typedRecordingResolver
	createdPIIRedaction bool
}

func (r *piiCreatingResolver) GetOrCreateProjectWithPIIRedaction(
	ctx context.Context, orgID, workspaceID, name, traceType string,
) (string, bool, error) {
	id, err := r.GetOrCreateProject(ctx, orgID, workspaceID, name, traceType)
	return id, r.createdPIIRedaction, err
}

var _ piiProjectCreator = (*piiCreatingResolver)(nil)
var _ piiProjectCreator = (*PGResolver)(nil)

// erroringTypedResolver fails every lookup, as an unreachable PostgreSQL does.
type erroringTypedResolver struct{ typedRecordingResolver }

func (*erroringTypedResolver) ResolveProjectsWithTypes(context.Context, string, string, []string) (map[string]ResolvedProject, error) {
	return nil, errors.New("connection refused")
}

// A lookup records each project's PII redaction setting, false as well as
// true, on the result and its cache entry, and an auto-created project is
// recorded as off. A setting that was never read fails closed.
func TestProjectPIIRedactionRecordedOnResolution(t *testing.T) {
	resolver := &typedRecordingResolver{known: map[string]ResolvedProject{
		"on":  {ID: "id-on", TraceType: "observe", PIIRedaction: true},
		"off": {ID: "id-off", TraceType: "observe"},
	}}
	a, result, ck := newTypedAuth(resolver)
	if err := a.ResolveProjectsForKey(context.Background(), ck, result, []string{"on", "off", "fresh"}); err != nil {
		t.Fatal(err)
	}
	if len(resolver.created) != 1 || resolver.created[0] != "fresh/observe" {
		t.Fatalf("auto-create calls = %v, want one observe project", resolver.created)
	}
	for _, tc := range []struct {
		id   string
		want bool
	}{
		{"id-on", true},
		{"id-off", false},
		{"created-fresh", false},
	} {
		got, err := result.ProjectPIIRedactionInWorkspace("ws-t", tc.id)
		if err != nil || got != tc.want {
			t.Errorf("%s: setting = %v, %v; want %v", tc.id, got, err, tc.want)
		}
	}

	if _, err := result.ProjectPIIRedactionInWorkspace("ws-t", "id-unknown"); !errors.Is(err, ErrProjectResolutionUnavailable) {
		t.Errorf("unknown project: err = %v, want unavailable", err)
	}
	if _, err := result.ProjectPIIRedactionInWorkspace("ws-other", "id-on"); !errors.Is(err, ErrProjectResolutionUnavailable) {
		t.Errorf("another workspace: err = %v, want unavailable", err)
	}

	// Deleting the project forgets its setting with its name.
	if n := a.cache.evictProjectID("id-on"); n != 1 {
		t.Fatalf("evicted entries = %d, want 1", n)
	}
	if _, err := result.ProjectPIIRedactionInWorkspace("ws-t", "id-on"); !errors.Is(err, ErrProjectResolutionUnavailable) {
		t.Errorf("evicted project: err = %v, want unavailable", err)
	}
}

// A resolver that cannot read the setting leaves a looked-up project's
// setting unknown, which fails closed; a project it auto-creates is off.
func TestProjectPIIRedactionWithUntypedResolver(t *testing.T) {
	resolver := &recordingProjectResolver{known: map[string]string{"known": "id-known"}}
	a, result, ck := newTypedAuth(resolver)
	if err := a.ResolveProjectsForKey(context.Background(), ck, result, []string{"known", "fresh"}); err != nil {
		t.Fatal(err)
	}
	if _, err := result.ProjectPIIRedactionInWorkspace("ws-t", "id-known"); !errors.Is(err, ErrProjectResolutionUnavailable) {
		t.Errorf("looked-up project without a setting: err = %v, want unavailable", err)
	}
	if got, err := result.ProjectPIIRedactionInWorkspace("ws-t", "created-fresh"); err != nil || got {
		t.Errorf("auto-created project: setting = %v, %v; want false", got, err)
	}
}

// When the auto-create returns a project whose setting it read (an existing
// row the lookup missed), that setting is recorded, not false.
func TestProjectPIIRedactionAutoCreateRecordsReturnedSetting(t *testing.T) {
	resolver := &piiCreatingResolver{createdPIIRedaction: true}
	a, result, ck := newTypedAuth(resolver)
	if err := a.ResolveProjectsForKey(context.Background(), ck, result, []string{"lagging"}); err != nil {
		t.Fatal(err)
	}
	if len(resolver.created) != 1 || resolver.created[0] != "lagging/observe" {
		t.Fatalf("auto-create calls = %v, want one observe project", resolver.created)
	}
	if got, err := result.ProjectPIIRedactionInWorkspace("ws-t", "created-lagging"); err != nil || !got {
		t.Errorf("auto-created project: setting = %v, %v; want true", got, err)
	}
}

// A failed lookup is retryable (answered 503), stamps nothing and leaves no
// setting behind, so the project's setting still fails closed.
func TestProjectPIIRedactionUnavailableOnLookupError(t *testing.T) {
	resolver := &erroringTypedResolver{}
	a, result, ck := newTypedAuth(resolver)
	td := namedTraces("on")
	dropped, err := StampResourceAttrs(context.Background(), a, ck, td, result)
	if !errors.Is(err, ErrProjectResolutionUnavailable) || dropped != 0 {
		t.Fatalf("stamp: dropped=%d err=%v, want unavailable", dropped, err)
	}
	if len(resolver.created) != 0 {
		t.Errorf("a failed lookup auto-created %v", resolver.created)
	}
	if td.SpanCount() != 1 || getStrAttr(td.ResourceSpans().At(0).Resource().Attributes(), "fi.project_id") != "" {
		t.Error("a failed lookup stamped or dropped spans")
	}
	if _, ok := result.GetProjectInWorkspace("ws-t", "on"); ok {
		t.Error("a failed lookup mapped the name")
	}
	if _, err := result.ProjectPIIRedactionInWorkspace("ws-t", "id-on"); !errors.Is(err, ErrProjectResolutionUnavailable) {
		t.Errorf("setting after a failed lookup: err = %v, want unavailable", err)
	}
}

func TestProjectPIIRedactionPublicationRejectsReplacedResult(t *testing.T) {
	a := &Authenticator{cache: newCache(5*time.Minute, time.Hour)}
	old := &ResolveResult{OrgID: "org-t", WorkspaceID: "ws-t"}
	current := &ResolveResult{OrgID: "org-t", WorkspaceID: "ws-t"}
	a.cache.putPositive("key", old)
	a.cache.putPositive("key", current)
	if a.cache.addProjectPIIRedactionScoped("key", old, map[string]bool{"id-on": true}) {
		t.Fatal("stale result published a PII redaction setting")
	}
	if _, err := current.ProjectPIIRedactionInWorkspace("ws-t", "id-on"); !errors.Is(err, ErrProjectResolutionUnavailable) {
		t.Fatalf("replacement inherited a stale setting: err = %v", err)
	}
	if !a.cache.addProjectPIIRedactionScoped("key", current, map[string]bool{"id-on": true}) {
		t.Fatal("current result could not publish its setting")
	}
	if got, err := current.ProjectPIIRedactionInWorkspace("ws-t", "id-on"); err != nil || !got {
		t.Fatalf("published setting = %v, %v; want true", got, err)
	}
}

// PGResolver reads each project's PII redaction setting in the lookup
// statement with Python's truthiness, and NULL metadata does not fail it.
func TestPostgresResolveProjectsReadsPIIRedaction(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	cases := []struct {
		name     string
		metadata any
		want     bool
	}{
		{"null metadata", nil, false},
		{"json null metadata", `null`, false},
		{"empty metadata", `{}`, false},
		{"other keys only", `{"other": true}`, false},
		{"null value", `{"pii_redaction_enabled": null}`, false},
		{"true", `{"pii_redaction_enabled": true}`, true},
		{"false", `{"pii_redaction_enabled": false}`, false},
		{"string false", `{"pii_redaction_enabled": "false"}`, true},
		{"empty string", `{"pii_redaction_enabled": ""}`, false},
		{"zero", `{"pii_redaction_enabled": 0}`, false},
		{"zero fraction", `{"pii_redaction_enabled": 0.0}`, false},
		{"one", `{"pii_redaction_enabled": 1}`, true},
		{"fraction", `{"pii_redaction_enabled": 0.5}`, true},
		{"empty array", `{"pii_redaction_enabled": []}`, false},
		{"array", `{"pii_redaction_enabled": [false]}`, true},
		{"empty object", `{"pii_redaction_enabled": {}}`, false},
		{"object", `{"pii_redaction_enabled": {"a": 0}}`, true},
		// Python's lookup raises on metadata that is truthy but not an object,
		// and then redacts the project.
		{"array metadata", `[{"pii_redaction_enabled": true}]`, true},
		{"string metadata", `"pii_redaction_enabled"`, true},
		{"true metadata", `true`, true},
		{"number metadata", `1`, true},
		{"empty array metadata", `[]`, false},
		{"false metadata", `false`, false},
		{"zero metadata", `0`, false},
		{"empty string metadata", `""`, false},
	}
	names := make([]string, 0, len(cases))
	ids := make(map[string]string, len(cases))
	for _, c := range cases {
		id := uuid.NewString()
		f.exec(`INSERT INTO tracer_project (id, name, organization_id, workspace_id, model_type, trace_type, source, tags, metadata, created_at, updated_at, deleted)
			VALUES ($1, $2, $3, $4, 'GenerativeLLM', 'observe', 'prototype', '[]', $5::jsonb, now(), now(), false)`, id, c.name, org, ws, c.metadata)
		names = append(names, c.name)
		ids[c.name] = id
	}

	r := routingResolver(pool, columnsPresent)
	got, err := r.ResolveProjectsWithTypes(context.Background(), org, ws, names)
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != len(cases) {
		t.Fatalf("resolved %d projects, want %d", len(got), len(cases))
	}
	for _, c := range cases {
		want := ResolvedProject{ID: ids[c.name], TraceType: "observe", PIIRedaction: c.want}
		if got[c.name] != want {
			t.Errorf("%s: resolved = %+v, want %+v", c.name, got[c.name], want)
		}
	}
}

// PGResolver's auto-create reads the PII redaction setting of the row it
// returns: false for a new project, and an existing row's own setting when
// the insert meets it.
func TestPostgresGetOrCreateProjectReadsPIIRedaction(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	existingID := uuid.NewString()
	f.exec(`INSERT INTO tracer_project (id, name, organization_id, workspace_id, model_type, trace_type, source, tags, metadata, created_at, updated_at, deleted)
		VALUES ($1, 'existing', $2, $3, 'GenerativeLLM', 'observe', 'prototype', '[]', '{"pii_redaction_enabled": true}', now(), now(), false)`, existingID, org, ws)

	r := routingResolver(pool, columnsPresent)
	ctx := context.Background()
	id, enabled, err := r.GetOrCreateProjectWithPIIRedaction(ctx, org, ws, "existing", ProjectTypeObserve)
	if err != nil || id != existingID || !enabled {
		t.Errorf("existing project = %q, %v, %v; want %q, true", id, enabled, err, existingID)
	}
	id, enabled, err = r.GetOrCreateProjectWithPIIRedaction(ctx, org, ws, "fresh", ProjectTypeObserve)
	if err != nil || id == "" || id == existingID || enabled {
		t.Errorf("new project = %q, %v, %v; want a new id, false", id, enabled, err)
	}
	again, err := r.GetOrCreateProject(ctx, org, ws, "fresh", ProjectTypeObserve)
	if err != nil || again != id {
		t.Errorf("GetOrCreateProject = %q, %v; want %q", again, err, id)
	}
}
