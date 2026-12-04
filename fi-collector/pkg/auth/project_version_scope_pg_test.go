package auth

import (
	"context"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/google/uuid"
	"go.opentelemetry.io/collector/pdata/pcommon"
)

// versionWorkspace is one authenticated workspace stamping resources through
// the production stampProjectVersion against a real PostgreSQL.
type versionWorkspace struct {
	org, ws    string
	stamp      func(ctx context.Context, project, id, name string) string
	newProject func(traceType string) string
}

func newVersionWorkspace(f routingFixture, pg *PGResolver, org string, isDefault bool) versionWorkspace {
	w := versionWorkspace{org: org, ws: f.workspace(org, isDefault, true, false)}
	a, result, key := newTypedAuth(nil)
	a.pg = pg
	result.OrgID, result.WorkspaceID = w.org, w.ws
	w.newProject = func(traceType string) string {
		id := uuid.NewString()
		f.exec(`INSERT INTO tracer_project (id, name, organization_id, workspace_id, model_type, trace_type, source, tags, created_at, updated_at, deleted)
 VALUES ($1, $1, $2, $3, 'GenerativeLLM', $4, 'prototype', '[]', now(), now(), false)`, id, w.org, w.ws, traceType)
		result.SetProject(id, id)
		result.SetProjectTypesInWorkspace(w.ws, map[string]string{id: traceType})
		return id
	}
	w.stamp = func(ctx context.Context, project, id, name string) string {
		attrs := pcommon.NewMap()
		attrs.PutStr("project_name", project)
		attrs.PutStr("project_version_id", id)
		attrs.PutStr("project_version_name", name)
		if err := a.stampProjectVersion(ctx, key, result, project, attrs); err != nil {
			f.t.Errorf("stamp: %v", err)
		}
		return getStrAttr(attrs, "fi.project_version_id")
	}
	return w
}

func TestPostgresProjectVersionIgnoresForeignDeletedAndInvalidIDs(t *testing.T) {
	f, stamp, newProject := versionStamper(t)
	ctx := context.Background()
	owner, other := newProject("experiment"), newProject("experiment")
	id := uuid.NewString()
	if got := stamp(ctx, owner, id, "private"); got != id {
		t.Fatalf("owner stamped %q, want %s", got, id)
	}
	if got := stamp(ctx, other, id, "stolen"); got != "" {
		t.Fatalf("an id from another project was adopted: %q", got)
	}
	f.exec(`UPDATE tracer_project_version SET deleted=true WHERE id=$1`, id)
	if got := stamp(ctx, owner, id, "private"); got != "" {
		t.Fatalf("a deleted version was adopted: %q", got)
	}
	for _, invalid := range []string{"not-a-uuid", "00000000-0000-0000-0000-000000000000", id + "0"} {
		if got := stamp(ctx, owner, invalid, "private"); got != "" {
			t.Fatalf("invalid id %q stamped %q", invalid, got)
		}
	}
	if got := stamp(ctx, owner, "", strings.Repeat("n", 256)); got != "" {
		t.Fatalf("an over-long name stamped %q", got)
	}
	if n := f.count(`SELECT count(*) FROM tracer_project_version`); n != 1 {
		t.Fatalf("ignored input left %d version rows, want only the original 1", n)
	}
}

// A second project loses the race for a new version id: the first
// transaction's row is uncommitted when the second reaches its insert. The
// loser must be ignored, not fail with a retryable unique violation.
func TestPostgresProjectVersionLosingIDRaceStaysUnversioned(t *testing.T) {
	f, stamp, newProject := versionStamper(t)
	ctx, cancel := context.WithTimeout(context.Background(), 30*time.Second)
	defer cancel()
	winner, loser := newProject("experiment"), newProject("experiment")
	id := uuid.NewString()
	tx, err := f.pool.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback(ctx)
	if _, err := tx.Exec(ctx, `INSERT INTO tracer_project_version (id, project_id, name, version, created_at, updated_at, deleted)
 VALUES ($1, $2, 'winner', 'v1', now(), now(), false)`, id, winner); err != nil {
		t.Fatal(err)
	}
	var got string
	var wg sync.WaitGroup
	wg.Add(1)
	go func() { defer wg.Done(); got = stamp(ctx, loser, id, "loser") }()
	// The loser is blocked on the winner's uncommitted key once it waits on a transaction id.
	for f.count(`SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND wait_event_type = 'Lock' AND wait_event = 'transactionid'`) == 0 {
		if ctx.Err() != nil {
			t.Fatal("the losing stamp never reached the conflicting insert")
		}
		time.Sleep(20 * time.Millisecond)
	}
	if err := tx.Commit(ctx); err != nil {
		t.Fatal(err)
	}
	wg.Wait()
	if got != "" {
		t.Fatalf("the losing project stamped %q", got)
	}
	if n := f.count(`SELECT count(*) FROM tracer_project_version WHERE id=$1 AND project_id=$2`, id, winner); n != 1 {
		t.Fatal("the winner's version row was changed")
	}
	if n := f.count(`SELECT count(*) FROM tracer_project_version`); n != 1 {
		t.Fatalf("the race left %d version rows, want 1", n)
	}
}

func TestPostgresProjectVersionNeverCrossesWorkspaces(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	f.exec(projectVersionSchema)
	pg := routingResolver(pool, columnsPresent)
	ctx := context.Background()
	org1, org2 := uuid.NewString(), uuid.NewString()
	first := newVersionWorkspace(f, pg, org1, true)
	for name, second := range map[string]versionWorkspace{
		"same organization":    newVersionWorkspace(f, pg, org1, false),
		"another organization": newVersionWorkspace(f, pg, org2, true),
	} {
		t.Run(name, func(t *testing.T) {
			p1, p2 := first.newProject("experiment"), second.newProject("experiment")
			id, shared := uuid.NewString(), "shared-"+uuid.NewString()
			if got := first.stamp(ctx, p1, id, shared); got != id {
				t.Fatalf("workspace 1 stamped %q, want %s", got, id)
			}
			if got := second.stamp(ctx, p2, id, ""); got != "" {
				t.Fatalf("workspace 2 adopted workspace 1's version id: %q", got)
			}
			if got := second.stamp(ctx, p2, id, shared); got != "" {
				t.Fatalf("workspace 2 adopted workspace 1's id together with its name: %q", got)
			}
			// A name alone is project-scoped: workspace 2 gets its own new version.
			got := second.stamp(ctx, p2, "", shared)
			if got == "" || got == id || f.count(`SELECT count(*) FROM tracer_project_version WHERE id=$1 AND project_id=$2`, got, p2) != 1 {
				t.Fatalf("workspace 2 name-only stamped %q, want a new version of its own project", got)
			}
			// Workspace 1's project is not addressable through workspace 2's scope.
			if got, err := pg.GetOrCreateProjectVersion(ctx, second.org, second.ws, p1, id, ""); got != "" || err != ErrProjectVersionIgnored {
				t.Fatalf("workspace 1's project through workspace 2 = %q, %v", got, err)
			}
			if f.count(`SELECT count(*) FROM tracer_project_version WHERE project_id=$1`, p1) != 1 {
				t.Fatal("workspace 1's versions changed")
			}
		})
	}
}
