package auth

import (
	"context"
	"sync"
	"testing"
	"time"

	"github.com/google/uuid"
	"go.opentelemetry.io/collector/pdata/pcommon"
)

const projectVersionSchema = `
CREATE TABLE tracer_project_version (
 id uuid PRIMARY KEY, project_id uuid NOT NULL REFERENCES tracer_project(id),
 name varchar(255) NOT NULL, version varchar(10) NOT NULL, start_time timestamptz NULL,
 metadata jsonb NULL, eval_tags jsonb NULL, config jsonb NULL,
 created_at timestamptz NOT NULL, updated_at timestamptz NOT NULL, deleted boolean NOT NULL
);
CREATE UNIQUE INDEX unique_version_per_project ON tracer_project_version(project_id, version) WHERE NOT deleted;
`

// versionStamper stamps one resource through the production stampProjectVersion
// against a real PostgreSQL, for a project of the given trace type.
func versionStamper(t *testing.T) (f routingFixture, stamp func(ctx context.Context, project, id, name string) string, newProject func(traceType string) string) {
	pool := routingDatabase(t)
	f = routingFixture{t: t, pool: pool}
	f.exec(projectVersionSchema)
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	a, result, key := newTypedAuth(nil)
	a.pg = routingResolver(pool, columnsPresent)
	result.OrgID, result.WorkspaceID = org, ws
	newProject = func(traceType string) string {
		id := uuid.NewString()
		f.exec(`INSERT INTO tracer_project (id, name, organization_id, workspace_id, model_type, trace_type, source, tags, created_at, updated_at, deleted)
 VALUES ($1, $1, $2, $3, 'GenerativeLLM', $4, 'prototype', '[]', now(), now(), false)`, id, org, ws, traceType)
		result.SetProject(id, id)
		result.SetProjectTypesInWorkspace(ws, map[string]string{id: traceType})
		return id
	}
	stamp = func(ctx context.Context, project, id, name string) string {
		attrs := pcommon.NewMap()
		attrs.PutStr("project_name", project)
		attrs.PutStr("project_version_id", id)
		attrs.PutStr("project_version_name", name)
		if err := a.stampProjectVersion(ctx, key, result, project, attrs); err != nil {
			t.Errorf("stamp: %v", err)
		}
		return getStrAttr(attrs, "fi.project_version_id")
	}
	return f, stamp, newProject
}

func TestPostgresProjectVersionObserveUnversionedAndNameReusesNewest(t *testing.T) {
	f, stamp, newProject := versionStamper(t)
	ctx := context.Background()
	observe, experiment := newProject("observe"), newProject("experiment")
	if got := stamp(ctx, observe, uuid.NewString(), "run"); got != "" || f.count(`SELECT count(*) FROM tracer_project_version`) != 0 {
		t.Fatalf("observe project got version %q or a version row", got)
	}
	older, newer := uuid.NewString(), uuid.NewString()
	for _, id := range []string{older, newer} {
		if got := stamp(ctx, experiment, id, "repeat"); got != id {
			t.Fatalf("explicit id %s stamped %q", id, got)
		}
	}
	f.exec(`UPDATE tracer_project_version SET created_at='2026-01-01' WHERE id=$1`, older)
	f.exec(`UPDATE tracer_project_version SET created_at='2026-01-02' WHERE id=$1`, newer)
	if got := stamp(ctx, experiment, "", "repeat"); got != newer {
		t.Fatalf("name-only stamped %q, want newest %s", got, newer)
	}
	if n := f.count(`SELECT count(*) FROM tracer_project_version`); n != 2 {
		t.Fatalf("name-only reuse left %d version rows, want 2", n)
	}
}

func TestPostgresProjectVersionConcurrentNewNameCreatesOneRow(t *testing.T) {
	f, stamp, newProject := versionStamper(t)
	project := newProject("experiment")
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	const n = 16
	got := make([]string, n)
	var wg sync.WaitGroup
	for i := range got {
		wg.Add(1)
		go func(i int) { defer wg.Done(); got[i] = stamp(ctx, project, "", "burst") }(i)
	}
	wg.Wait()
	if ctx.Err() != nil {
		t.Fatalf("lock wait exceeded the deadline: %v", ctx.Err())
	}
	for i, id := range got {
		if id == "" || id != got[0] {
			t.Fatalf("call %d stamped %q, want %q", i, id, got[0])
		}
	}
	if rows := f.count(`SELECT count(*) FROM tracer_project_version`); rows != 1 {
		t.Fatalf("%d concurrent batches created %d versions, want 1", n, rows)
	}
}
