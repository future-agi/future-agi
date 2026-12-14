package auth

import (
	"context"
	"errors"
	"fmt"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	chexp "github.com/future-agi/future-agi/fi-collector/exporter/clickhouse25exporter"
	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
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

// versionAuth is an authenticated workspace on a real PostgreSQL whose
// StampResourceAttrs uses the production PGResolver. newProject adds a
// project of the given trace type, named by its id.
type versionAuth struct {
	f          routingFixture
	a          *Authenticator
	result     *ResolveResult
	key        string
	newProject func(traceType string) string
}

func newVersionAuth(t *testing.T) versionAuth {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	f.exec(projectVersionSchema)
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	a, result, key := newTypedAuth(nil)
	a.pg = routingResolver(pool, columnsPresent)
	result.OrgID, result.WorkspaceID = org, ws
	newProject := func(traceType string) string {
		id := uuid.NewString()
		f.exec(`INSERT INTO tracer_project (id, name, organization_id, workspace_id, model_type, trace_type, source, tags, created_at, updated_at, deleted)
 VALUES ($1::text::uuid, $1::text, $2, $3, 'GenerativeLLM', $4, 'prototype', '[]', now(), now(), false)`, id, org, ws, traceType)
		result.SetProject(id, id)
		result.SetProjectTypesInWorkspace(ws, map[string]string{id: traceType})
		return id
	}
	return versionAuth{f: f, a: a, result: result, key: key, newProject: newProject}
}

// versionResource adds a resource of project asking for version id/name.
func versionResource(td ptrace.Traces, project, id, name string) pcommon.Map {
	attrs := td.ResourceSpans().AppendEmpty().Resource().Attributes()
	attrs.PutStr("project_name", project)
	attrs.PutStr("project_version_id", id)
	attrs.PutStr("project_version_name", name)
	return attrs
}

// versionStamper stamps one resource through StampResourceAttrs against a
// real PostgreSQL, for a project of the given trace type.
func versionStamper(t *testing.T) (f routingFixture, stamp func(ctx context.Context, project, id, name string) string, newProject func(traceType string) string) {
	v := newVersionAuth(t)
	stamp = func(ctx context.Context, project, id, name string) string {
		td := ptrace.NewTraces()
		attrs := versionResource(td, project, id, name)
		if _, err := StampResourceAttrs(ctx, v.a, v.key, td, v.result); err != nil {
			t.Errorf("stamp: %v", err)
		}
		return getStrAttr(attrs, "fi.project_version_id")
	}
	return v.f, stamp, v.newProject
}

func TestPostgresProjectVersionObserveUnversionedAndNameReusesNewest(t *testing.T) {
	f, stamp, newProject := versionStamper(t)
	ctx := context.Background()
	observe, experiment := newProject("observe"), newProject("experiment")
	if got := stamp(ctx, observe, uuid.NewString(), "run"); got != "" || f.count(`SELECT count(*) FROM tracer_project_version`) != 0 {
		t.Fatalf("observe project got version %q or a version row", got)
	}
	// The newest by created_at is inserted first, so insertion order cannot decide.
	newer, older := uuid.NewString(), uuid.NewString()
	for _, id := range []string{newer, older} {
		if got := stamp(ctx, experiment, id, "repeat"); got != id {
			t.Fatalf("explicit id %s stamped %q", id, got)
		}
	}
	f.exec(`UPDATE tracer_project_version SET created_at='2026-01-02' WHERE id=$1`, newer)
	f.exec(`UPDATE tracer_project_version SET created_at='2026-01-01' WHERE id=$1`, older)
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

// queryCounter counts the statements sent on a pool.
type queryCounter struct{ n atomic.Int64 }

func (c *queryCounter) TraceQueryStart(ctx context.Context, _ *pgx.Conn, _ pgx.TraceQueryStartData) context.Context {
	c.n.Add(1)
	return ctx
}

func (c *queryCounter) TraceQueryEnd(context.Context, *pgx.Conn, pgx.TraceQueryEndData) {}

// countQueries moves v's resolver to its own pool on the same database,
// whose statements are counted.
func countQueries(t *testing.T, v versionAuth) *queryCounter {
	t.Helper()
	cfg := v.f.pool.Config()
	counter := &queryCounter{}
	cfg.ConnConfig.Tracer = counter
	pool, err := pgxpool.NewWithConfig(context.Background(), cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(pool.Close)
	v.a.pg = routingResolver(pool, columnsPresent)
	return counter
}

// One request with many resources over a few versions creates only the new
// ones, and stamps each resource with its own version. An existing version is
// found while another transaction holds the project row lock.
func TestPostgresProjectVersionResolvesEachKeyOncePerRequest(t *testing.T) {
	v := newVersionAuth(t)
	project := v.newProject("experiment")
	existing := uuid.NewString()
	v.f.exec(`INSERT INTO tracer_project_version (id, project_id, name, version, created_at, updated_at, deleted)
 VALUES ($1, $2, 'existing', 'v1', now(), now(), false)`, existing, project)

	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	td := ptrace.NewTraces()
	names := []string{"existing", "a", "b"}
	for i := 0; i < 300; i++ {
		versionResource(td, project, "", names[i%len(names)])
	}
	if dropped, err := StampResourceAttrs(ctx, v.a, v.key, td, v.result); err != nil || dropped != 0 {
		t.Fatalf("stamp: dropped %d, err %v", dropped, err)
	}
	if n := v.f.count(`SELECT count(*) FROM tracer_project_version`); n != 3 {
		t.Fatalf("%d version rows, want 3", n)
	}
	for i := 0; i < td.ResourceSpans().Len(); i++ {
		name := names[i%len(names)]
		got := getStrAttr(td.ResourceSpans().At(i).Resource().Attributes(), "fi.project_version_id")
		if v.f.count(`SELECT count(*) FROM tracer_project_version WHERE id=$1 AND project_id=$2 AND name=$3`, got, project, name) != 1 {
			t.Fatalf("resource %d (%s) stamped %q, not its version", i, name, got)
		}
	}

	// A held project row lock does not delay finding an existing version.
	tx, err := v.f.pool.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer tx.Rollback(ctx)
	if _, err := tx.Exec(ctx, `SELECT 1 FROM tracer_project WHERE id=$1 FOR UPDATE`, project); err != nil {
		t.Fatal(err)
	}
	short, cancelShort := context.WithTimeout(ctx, 2*time.Second)
	defer cancelShort()
	locked := ptrace.NewTraces()
	attrs := versionResource(locked, project, "", "existing")
	if _, err := StampResourceAttrs(short, v.a, v.key, locked, v.result); err != nil {
		t.Fatalf("existing version under a held project lock: %v", err)
	}
	if got := getStrAttr(attrs, "fi.project_version_id"); got != existing {
		t.Fatalf("existing version under a held project lock stamped %q, want %s", got, existing)
	}
}

// A request naming more new versions than one request may create creates the
// first MaxNewProjectVersionsPerRequest (in name order) and is refused as
// retryable; each retry creates the next ones, until the request is stamped.
func TestPostgresProjectVersionCapsNewVersionsPerRequest(t *testing.T) {
	v := newVersionAuth(t)
	project := v.newProject("experiment")
	ctx, cancel := context.WithTimeout(context.Background(), 60*time.Second)
	defer cancel()
	const total = 2*MaxNewProjectVersionsPerRequest + 8
	td := ptrace.NewTraces()
	for i := total - 1; i >= 0; i-- {
		versionResource(td, project, "", fmt.Sprintf("version-%02d", i))
	}
	for attempt, created := range []int{MaxNewProjectVersionsPerRequest, 2 * MaxNewProjectVersionsPerRequest} {
		_, err := StampResourceAttrs(ctx, v.a, v.key, td, v.result)
		if !errors.Is(err, ErrTooManyNewProjectVersions) {
			t.Fatalf("attempt %d: %v, want ErrTooManyNewProjectVersions", attempt, err)
		}
		if n := v.f.count(`SELECT count(*) FROM tracer_project_version`); n != created {
			t.Fatalf("attempt %d: %d version rows, want %d", attempt, n, created)
		}
		last := fmt.Sprintf("version-%02d", created-1)
		if v.f.count(`SELECT count(*) FROM tracer_project_version WHERE name <= $1`, last) != created {
			t.Fatalf("attempt %d: versions not created in name order", attempt)
		}
		if _, ok := td.ResourceSpans().At(0).Resource().Attributes().Get("fi.project_version_id"); ok {
			t.Fatalf("attempt %d: a refused request was stamped", attempt)
		}
	}
	if dropped, err := StampResourceAttrs(ctx, v.a, v.key, td, v.result); err != nil || dropped != 0 {
		t.Fatalf("last attempt: dropped %d, err %v; want every ResourceSpans stamped", dropped, err)
	}
	if n := v.f.count(`SELECT count(*) FROM tracer_project_version`); n != total {
		t.Fatalf("%d version rows in all, want %d", n, total)
	}
	for i := 0; i < td.ResourceSpans().Len(); i++ {
		if getStrAttr(td.ResourceSpans().At(i).Resource().Attributes(), "fi.project_version_id") == "" {
			t.Fatalf("resource %d left unversioned", i)
		}
	}
}

// existingVersions inserts n live versions of project, named prefix-NNN, and
// returns their ids by name. Each is created a second after the one before.
func existingVersions(v versionAuth, project, prefix string, n int) map[string]string {
	ids := make(map[string]string, n)
	for i := 0; i < n; i++ {
		id, name := uuid.NewString(), fmt.Sprintf("%s-%03d", prefix, i)
		v.f.exec(`INSERT INTO tracer_project_version (id, project_id, name, version, created_at, updated_at, deleted)
 VALUES ($1, $2, $3, $4, timestamptz '2026-01-01' + $5::int * interval '1 second', now(), false)`, id, project, name, fmt.Sprintf("v%d", i+1), i)
		ids[name] = id
	}
	return ids
}

// Existing versions are read in a bounded number of statements per project,
// whatever the number of keys: here two projects, 200 and 50 keys, by name and
// by id, take two statements each and no transaction.
func TestPostgresProjectVersionBatchedLookupIsBoundedPerProject(t *testing.T) {
	v := newVersionAuth(t)
	first, second := v.newProject("experiment"), v.newProject("experiment")
	byName := existingVersions(v, first, "first", 200)
	for name, id := range existingVersions(v, second, "second", 50) {
		byName[name] = id
	}
	td := ptrace.NewTraces()
	want := make([]string, 0, len(byName))
	i := 0
	for name, id := range byName {
		project := first
		if name[0] == 's' {
			project = second
		}
		if i%2 == 0 {
			versionResource(td, project, "", name)
		} else {
			versionResource(td, project, id, "") // by id
		}
		want = append(want, id)
		i++
	}
	counter := countQueries(t, v)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	if dropped, err := StampResourceAttrs(ctx, v.a, v.key, td, v.result); err != nil || dropped != 0 {
		t.Fatalf("stamp: dropped %d, err %v", dropped, err)
	}
	if n := counter.n.Load(); n > 4 {
		t.Errorf("%d statements for 250 existing versions in 2 projects, want at most 2 per project", n)
	}
	for i, id := range want {
		if got := getStrAttr(td.ResourceSpans().At(i).Resource().Attributes(), "fi.project_version_id"); got != id {
			t.Fatalf("resource %d stamped %q, want %s", i, got, id)
		}
	}
	if n := v.f.count(`SELECT count(*) FROM tracer_project_version`); n != 250 {
		t.Fatalf("%d version rows, want the 250 existing", n)
	}
}

// Keys past the per-request cap, in key order, cost no statement and stay
// unversioned; the rest are versioned and the request is accepted.
func TestPostgresProjectVersionKeysPastTheCapCostNoRead(t *testing.T) {
	v := newVersionAuth(t)
	p1, p2 := v.newProject("experiment"), v.newProject("experiment")
	if p2 < p1 {
		p1, p2 = p2, p1 // p1 sorts first, so p2's keys fall past the cap
	}
	ids := existingVersions(v, p1, "kept", 10)
	existingVersions(v, p2, "past", 10)
	v.a.cfg.MaxProjectVersionKeys = 10
	td := ptrace.NewTraces()
	for i := 0; i < 10; i++ {
		versionResource(td, p2, "", fmt.Sprintf("past-%03d", i))
		versionResource(td, p1, "", fmt.Sprintf("kept-%03d", i))
	}
	counter := countQueries(t, v)
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	if dropped, err := StampResourceAttrs(ctx, v.a, v.key, td, v.result); err != nil || dropped != 0 {
		t.Fatalf("stamp: dropped %d, err %v; want the request accepted", dropped, err)
	}
	if n := counter.n.Load(); n != 2 {
		t.Errorf("%d statements, want the 2 of the first project only", n)
	}
	for i := 0; i < td.ResourceSpans().Len(); i++ {
		attrs := td.ResourceSpans().At(i).Resource().Attributes()
		name, got := getStrAttr(attrs, "project_version_name"), getStrAttr(attrs, "fi.project_version_id")
		if got != ids[name] { // "" for the keys past the cap
			t.Errorf("%s stamped %q, want %q", name, got, ids[name])
		}
	}
}

// A project whose newest version cannot be numbered leaves a new name
// unversioned, without a transaction or a row.
func TestPostgresProjectVersionUnnumberableStaysUnversioned(t *testing.T) {
	v := newVersionAuth(t)
	project := v.newProject("experiment")
	v.f.exec(`INSERT INTO tracer_project_version (id, project_id, name, version, created_at, updated_at, deleted)
 VALUES ($1, $2, 'odd', 'abcdefghij', now(), now(), false)`, uuid.NewString(), project)
	counter := countQueries(t, v)
	td := ptrace.NewTraces()
	attrs := versionResource(td, project, "", "next")
	if _, err := StampResourceAttrs(context.Background(), v.a, v.key, td, v.result); err != nil {
		t.Fatalf("stamp: %v", err)
	}
	if got := getStrAttr(attrs, "fi.project_version_id"); got != "" {
		t.Fatalf("stamped %q, want unversioned", got)
	}
	if n := counter.n.Load(); n != 2 {
		t.Errorf("%d statements, want the 2 reads and no transaction", n)
	}
	if n := v.f.count(`SELECT count(*) FROM tracer_project_version`); n != 1 {
		t.Fatalf("%d version rows, want only the original", n)
	}
}

// A deleted version does not number the next one, even when it is the newest:
// a newer deleted unnumberable row over an older live v3 gives v4.
func TestPostgresProjectVersionNumbersFromNewestLiveNotDeleted(t *testing.T) {
	v := newVersionAuth(t)
	project := v.newProject("experiment")
	// The deleted row is inserted first; created_at alone sets the order.
	v.f.exec(`INSERT INTO tracer_project_version (id, project_id, name, version, created_at, updated_at, deleted)
 VALUES ($1, $2, 'gone', 'abcdefghij', '2026-01-02', now(), true)`, uuid.NewString(), project)
	v.f.exec(`INSERT INTO tracer_project_version (id, project_id, name, version, created_at, updated_at, deleted)
 VALUES ($1, $2, 'live', 'v3', '2026-01-01', now(), false)`, uuid.NewString(), project)
	td := ptrace.NewTraces()
	attrs := versionResource(td, project, "", "next")
	if _, err := StampResourceAttrs(context.Background(), v.a, v.key, td, v.result); err != nil {
		t.Fatalf("stamp: %v", err)
	}
	got := getStrAttr(attrs, "fi.project_version_id")
	if got == "" || v.f.count(`SELECT count(*) FROM tracer_project_version WHERE id=$1 AND project_id=$2 AND name='next' AND version='v4'`, got, project) != 1 {
		t.Fatalf("stamped %q, want a new version v4 named next", got)
	}
}

// The newest live version numbers the next one: a newer live unnumberable row
// over an older numberable one leaves a new name unversioned, in 2 statements.
func TestPostgresProjectVersionNewestLiveUnnumberableStaysUnversioned(t *testing.T) {
	v := newVersionAuth(t)
	project := v.newProject("experiment")
	// The newest row is inserted first; created_at alone sets the order.
	v.f.exec(`INSERT INTO tracer_project_version (id, project_id, name, version, created_at, updated_at, deleted)
 VALUES ($1, $2, 'odd', 'abcdefghij', '2026-01-02', now(), false)`, uuid.NewString(), project)
	v.f.exec(`INSERT INTO tracer_project_version (id, project_id, name, version, created_at, updated_at, deleted)
 VALUES ($1, $2, 'plain', 'v1', '2026-01-01', now(), false)`, uuid.NewString(), project)
	counter := countQueries(t, v)
	td := ptrace.NewTraces()
	attrs := versionResource(td, project, "", "next")
	if _, err := StampResourceAttrs(context.Background(), v.a, v.key, td, v.result); err != nil {
		t.Fatalf("stamp: %v", err)
	}
	if got := getStrAttr(attrs, "fi.project_version_id"); got != "" {
		t.Fatalf("stamped %q, want unversioned", got)
	}
	if n := counter.n.Load(); n != 2 {
		t.Errorf("%d statements, want the 2 reads and no transaction", n)
	}
	if n := v.f.count(`SELECT count(*) FROM tracer_project_version`); n != 2 {
		t.Fatalf("%d version rows, want only the original 2", n)
	}
}

// End to end on a real PostgreSQL: StampResourceAttrs stamps the version the
// resolver created, and the converter carries it to the spans row and the
// traces row. An Observe project's resource stays unversioned.
func TestPostgresStampedProjectVersionReachesSpanAndTraceRows(t *testing.T) {
	v := newVersionAuth(t)
	experiment, observe := v.newProject("experiment"), v.newProject("observe")
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	td := ptrace.NewTraces()
	for i, project := range []string{experiment, observe} {
		attrs := versionResource(td, project, "", "release")
		attrs.PutStr("service.name", "project-version-pg")
		attrs.PutStr("fi.semconv", "openinference")
		sp := td.ResourceSpans().At(i).ScopeSpans().AppendEmpty().Spans().AppendEmpty()
		sp.SetTraceID([16]byte{0x70, 0x76, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, byte(i + 1)})
		sp.SetSpanID([8]byte{0x70, 0x76, 0, 0, 0, 0, 0, byte(i + 1)})
		sp.SetName(project)
		sp.SetStartTimestamp(pcommon.NewTimestampFromTime(time.Now().Add(-time.Second)))
		sp.SetEndTimestamp(pcommon.NewTimestampFromTime(time.Now()))
		sp.Attributes().PutStr("openinference.span.kind", "LLM")
	}
	if dropped, err := StampResourceAttrs(ctx, v.a, v.key, td, v.result); err != nil || dropped != 0 {
		t.Fatalf("stamp: dropped %d, err %v", dropped, err)
	}
	var want string
	if err := v.f.pool.QueryRow(ctx, `SELECT id::text FROM tracer_project_version WHERE project_id=$1 AND name='release'`, experiment).Scan(&want); err != nil {
		t.Fatalf("created version: %v", err)
	}
	if got := getStrAttr(td.ResourceSpans().At(0).Resource().Attributes(), "fi.project_version_id"); got != want {
		t.Fatalf("experiment resource stamped %q, want %s", got, want)
	}
	if _, ok := td.ResourceSpans().At(1).Resource().Attributes().Get("fi.project_version_id"); ok {
		t.Fatal("observe resource was versioned")
	}
	if n := v.f.count(`SELECT count(*) FROM tracer_project_version WHERE project_id=$1`, observe); n != 0 {
		t.Fatalf("observe project got %d version rows", n)
	}

	rows, batch, err := chexp.ConvertWithIdentities(ctx, td, nil)
	if err != nil || len(rows) != 2 {
		t.Fatalf("convert: rows=%d err=%v", len(rows), err)
	}
	wants := map[string]any{experiment: want, observe: nil}
	for _, row := range rows {
		name, _ := row["name"].(string)
		if row["project_version_id"] != wants[name] {
			t.Errorf("span of %s: project_version_id = %v, want %v", name, row["project_version_id"], wants[name])
		}
	}
	if len(batch.Traces()) != 2 {
		t.Fatalf("%d traces rows, want 2", len(batch.Traces()))
	}
	for _, tr := range batch.Traces() {
		w, _ := wants[tr.ProjectID].(string)
		if tr.ProjectVersionID != w {
			t.Errorf("trace of %s: project_version_id = %q, want %q", tr.ProjectID, tr.ProjectVersionID, w)
		}
	}
}
