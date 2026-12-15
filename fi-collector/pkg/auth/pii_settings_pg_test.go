package auth

import (
	"context"
	"errors"
	"io"
	"log/slog"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"
)

const (
	piiFlagOn  = `{"pii_redaction_enabled": true}`
	piiFlagOff = `{"pii_redaction_enabled": false}`
)

// piiProject inserts a project and returns its id. An empty metadata is
// NULL; a nil workspace or agent is NULL.
func (f routingFixture) piiProject(
	org string, workspace *string, name, traceType, metadata string, deleted bool, agent *string,
) string {
	f.t.Helper()
	id := uuid.NewString()
	var meta any
	if metadata != "" {
		meta = metadata
	}
	f.exec(`INSERT INTO tracer_project (id, name, organization_id, workspace_id, model_type, trace_type, source, tags, metadata, created_at, updated_at, deleted, simulation_agent_id)
		VALUES ($1, $2, $3, $4, 'GenerativeLLM', $5, 'prototype', '[]', $6::jsonb, now(), now(), $7, $8)`,
		id, name, org, workspace, traceType, meta, deleted, agent)
	return id
}

// piiProvider inserts an observability provider of project and returns its
// id. Its own metadata has the flag on, which must never count.
func (f routingFixture) piiProvider(org, project string) string {
	f.t.Helper()
	id := uuid.NewString()
	f.exec(`INSERT INTO tracer_observability_provider (id, project_id, provider, enabled, organization_id, workspace_id, metadata, poll_state, created_at, updated_at, deleted)
		VALUES ($1, $2, 'others', true, $3, NULL, $4::jsonb, '{}', now(), now(), false)`,
		id, project, org, piiFlagOn)
	return id
}

// piiHiddenProject makes an agent linked to the given sources (none when
// empty) and its hidden project with the given own metadata, and returns the
// agent and the hidden project's id.
func (f routingFixture) piiHiddenProject(org, ws, own, production, providerProject string) (agent, id string) {
	f.t.Helper()
	agent = f.agent(org, &ws, false)
	var prod, prov any
	if production != "" {
		prod = production
	}
	if providerProject != "" {
		prov = f.piiProvider(org, providerProject)
	}
	f.exec(`UPDATE simulate_agent_definition SET production_project_id = $1, observability_provider_id = $2 WHERE id = $3`,
		prod, prov, agent)
	return agent, f.piiProject(org, &ws, hiddenNamePrefix+agent, "observe", own, false, &agent)
}

func readPII(t *testing.T, r *PGResolver, ids ...string) map[string]PIIRead {
	t.Helper()
	got, err := r.ReadProjectPIIRedaction(context.Background(), ids)
	if err != nil {
		t.Fatal(err)
	}
	if len(got) != len(ids) {
		t.Fatalf("answered %d ids, want %d", len(got), len(ids))
	}
	return got
}

// The setting of a project is that of its name: on when any live project of
// that name in the same organization and workspace, of any trace_type, has
// it on. A NULL workspace matches a NULL workspace and the organization's
// active default workspace.
func TestPostgresPIINameWideAcrossTraceTypes(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	otherWS := f.workspace(org, false, true, false)

	want := map[string]bool{}
	want[f.piiProject(org, &ws, "mixed", "observe", piiFlagOff, false, nil)] = true
	f.piiProject(org, &ws, "mixed", "experiment", piiFlagOn, false, nil)
	want[f.piiProject(org, &ws, "own", "experiment", piiFlagOn, false, nil)] = true
	plain := f.piiProject(org, &ws, "plain", "observe", "", false, nil)
	want[plain] = false
	// On only in a deleted twin, another workspace, another organization or
	// the NULL workspace: off.
	twins := f.piiProject(org, &ws, "twins", "observe", piiFlagOff, false, nil)
	want[twins] = false
	f.piiProject(org, &ws, "twins", "experiment", piiFlagOn, true, nil)
	f.piiProject(org, &otherWS, "twins", "experiment", piiFlagOn, false, nil)
	f.piiProject(uuid.NewString(), &ws, "twins", "experiment", piiFlagOn, false, nil)
	f.piiProject(org, nil, "twins", "experiment", piiFlagOn, false, nil)
	// A project with no workspace reads its own flag, that of its NULL-workspace
	// twins, and that of same-name live projects in the organization's active
	// default workspace, but not a twin in a non-default workspace.
	want[f.piiProject(org, nil, "null-own", "observe", piiFlagOn, false, nil)] = true
	want[f.piiProject(org, nil, "null-twin", "observe", piiFlagOff, false, nil)] = true
	f.piiProject(org, nil, "null-twin", "experiment", piiFlagOn, false, nil)
	want[f.piiProject(org, nil, "null-default", "observe", piiFlagOff, false, nil)] = true
	f.piiProject(org, &ws, "null-default", "experiment", piiFlagOn, false, nil)
	want[f.piiProject(org, nil, "null-off", "observe", piiFlagOff, false, nil)] = false
	f.piiProject(org, &otherWS, "null-off", "experiment", piiFlagOn, false, nil)

	r := routingResolver(pool, columnsPresent)
	ids := make([]string, 0, len(want))
	for id := range want {
		ids = append(ids, id)
	}
	got := readPII(t, r, ids...)
	for id, w := range want {
		if got[id] != (PIIRead{Enabled: w, Known: true}) {
			t.Errorf("%s: read = %+v, want enabled %v", id, got[id], w)
		}
	}

	// A twin created with the flag on, and a rename onto a name that has it
	// on, land on the next read.
	f.piiProject(org, &ws, "plain", "experiment", piiFlagOn, false, nil)
	f.exec(`UPDATE tracer_project SET name = 'own' WHERE id = $1`, twins)
	got = readPII(t, r, plain, twins)
	if !got[plain].Enabled || !got[twins].Enabled {
		t.Fatalf("after the change: %+v", got)
	}
}

// A deleted project, an id with no row and an id that is not a canonical
// UUID are unknown. More ids than one statement reads are answered in full.
func TestPostgresPIIDeletedOrMissingIsUnknown(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	on := f.piiProject(org, &ws, "on", "observe", piiFlagOn, false, nil)
	deleted := f.piiProject(org, &ws, "deleted", "observe", piiFlagOn, true, nil)

	ids := []string{on, deleted, "not-a-uuid", strings.ToUpper(on)}
	for len(ids) < 2*piiReadChunk+5 {
		ids = append(ids, uuid.NewString())
	}
	r := routingResolver(pool, columnsPresent)
	got := readPII(t, r, ids...)
	for _, id := range ids {
		want := PIIRead{}
		if id == on {
			want = PIIRead{Enabled: true, Known: true}
		}
		if got[id] != want {
			t.Fatalf("%s: read = %+v, want %+v", id, got[id], want)
		}
	}
	// A duplicate id is answered once.
	if got, err := r.ReadProjectPIIRedaction(context.Background(), []string{on, on}); err != nil || len(got) != 1 || !got[on].Enabled {
		t.Fatalf("duplicate ids: %+v, %v", got, err)
	}
}

// A hidden simulation project reads on when its own name has the flag on, or
// when a live source project of its agent (the production project, or the
// project of its observability provider) or a same-name twin of that source
// has it on. It reads off, and known, when none does.
func TestPostgresPIIHiddenProjectSources(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	providerWS := f.workspace(org, false, true, false)

	prodOn := f.piiProject(org, &ws, "prod-on", "observe", piiFlagOn, false, nil)
	prodOff := f.piiProject(org, &ws, "prod-off", "observe", piiFlagOff, false, nil)
	provOn := f.piiProject(org, &providerWS, "prov-on", "observe", piiFlagOn, false, nil)
	provOff := f.piiProject(org, &providerWS, "prov-off", "observe", piiFlagOff, false, nil)
	prodTwin := f.piiProject(org, &ws, "prod-twin", "observe", piiFlagOff, false, nil)
	f.piiProject(org, &ws, "prod-twin", "experiment", piiFlagOn, false, nil)
	provTwin := f.piiProject(org, &providerWS, "prov-twin", "observe", piiFlagOff, false, nil)
	f.piiProject(org, &providerWS, "prov-twin", "experiment", piiFlagOn, false, nil)
	deletedSource := f.piiProject(org, &ws, "deleted-source", "observe", piiFlagOn, true, nil)
	nullOn := f.piiProject(org, nil, "null-source-on", "observe", piiFlagOn, false, nil)
	nullDefaultOn := f.piiProject(org, nil, "null-source-default-on", "observe", piiFlagOff, false, nil)
	f.piiProject(org, &ws, "null-source-default-on", "experiment", piiFlagOn, false, nil)
	nullOff := f.piiProject(org, nil, "null-source-off", "observe", piiFlagOff, false, nil)
	f.piiProject(org, &providerWS, "null-source-off", "experiment", piiFlagOn, false, nil)

	cases := []struct {
		name       string
		own        string
		production string
		provider   string
		want       bool
	}{
		{name: "own flag on", own: piiFlagOn, want: true},
		{name: "production source on", own: "{}", production: prodOn, want: true},
		{name: "provider source on", own: "{}", provider: provOn, want: true},
		{name: "production source twin on", own: "{}", production: prodTwin, want: true},
		{name: "provider source twin on", own: "{}", provider: provTwin, want: true},
		{name: "NULL-workspace source on", own: "{}", production: nullOn, want: true},
		{name: "both sources off, provider metadata on", own: "{}", production: prodOff, provider: provOff, want: false},
		// With both sources linked, either one on is enough.
		{name: "production source off, provider source on", own: "{}", production: prodOff, provider: provOn, want: true},
		{name: "production source on, provider source off", own: "{}", production: prodOn, provider: provOff, want: true},
		{name: "deleted production source, provider source on", own: "{}", production: deletedSource, provider: provOn, want: true},
		{name: "deleted source", own: "{}", production: deletedSource, want: false},
		{name: "NULL-workspace source off, on in default workspace", own: "{}", production: nullDefaultOn, want: true},
		{name: "NULL-workspace source off, on in non-default workspace", own: "{}", production: nullOff, want: false},
		{name: "no source", own: "{}", want: false},
	}
	ids := make([]string, len(cases))
	for i, c := range cases {
		_, ids[i] = f.piiHiddenProject(org, ws, c.own, c.production, c.provider)
	}
	r := routingResolver(pool, columnsPresent)
	got := readPII(t, r, ids...)
	for i, c := range cases {
		if want := (PIIRead{Enabled: c.want, Known: true, Hidden: true}); got[ids[i]] != want {
			t.Errorf("%s: read = %+v, want %+v", c.name, got[ids[i]], want)
		}
	}
	// A visible project is never read through an agent.
	if got := readPII(t, r, prodOff)[prodOff]; got != (PIIRead{Known: true}) {
		t.Errorf("visible project: read = %+v", got)
	}
}

// Linking, unlinking or rebinding a source, and a change of a source's flag,
// land on the next read with no write to the hidden project.
func TestPostgresPIIRebindLandsOnNextRead(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	on := f.piiProject(org, &ws, "source-on", "observe", piiFlagOn, false, nil)
	off := f.piiProject(org, &ws, "source-off", "observe", piiFlagOff, false, nil)
	agent, hidden := f.piiHiddenProject(org, ws, "{}", "", "")
	r := routingResolver(pool, columnsPresent)

	step := func(name, sql string, want bool, args ...any) {
		t.Helper()
		if sql != "" {
			f.exec(sql, args...)
		}
		if got := readPII(t, r, hidden)[hidden]; got != (PIIRead{Enabled: want, Known: true, Hidden: true}) {
			t.Fatalf("%s: read = %+v, want enabled %v", name, got, want)
		}
	}
	step("no source", "", false)
	step("production source linked", `UPDATE simulate_agent_definition SET production_project_id = $1 WHERE id = $2`, true, on, agent)
	step("production source rebound", `UPDATE simulate_agent_definition SET production_project_id = $1 WHERE id = $2`, false, off, agent)
	step("production source unlinked", `UPDATE simulate_agent_definition SET production_project_id = NULL WHERE id = $1`, false, agent)
	provider := f.piiProvider(org, off)
	step("provider linked", `UPDATE simulate_agent_definition SET observability_provider_id = $1 WHERE id = $2`, false, provider, agent)
	step("provider rebound", `UPDATE tracer_observability_provider SET project_id = $1 WHERE id = $2`, true, on, provider)
	step("source flag turned off", `UPDATE tracer_project SET metadata = $1::jsonb WHERE id = $2`, false, piiFlagOff, on)
	step("source flag turned on", `UPDATE tracer_project SET metadata = $1::jsonb WHERE id = $2`, true, piiFlagOn, on)
	step("source deleted", `UPDATE tracer_project SET deleted = true WHERE id = $1`, false, on)
}

// Without source links, a live hidden project redacts, a deleted one stays
// absent, and a visible project is read as before.
func TestPostgresPIIFallsBackWithoutLinkColumns(t *testing.T) {
	for _, c := range []struct {
		name string
		drop string
	}{
		{"production link column", `ALTER TABLE simulate_agent_definition DROP COLUMN production_project_id`},
		{"provider link column", `ALTER TABLE simulate_agent_definition DROP COLUMN observability_provider_id`},
		{"provider table", `DROP TABLE tracer_observability_provider`},
		{"project agent column", `ALTER TABLE tracer_project DROP COLUMN simulation_agent_id`},
	} {
		t.Run(c.name, func(t *testing.T) {
			pool := routingDatabase(t)
			f := routingFixture{t: t, pool: pool}
			org := uuid.NewString()
			ws := f.workspace(org, true, true, false)
			visibleOn := f.piiProject(org, &ws, "visible-on", "observe", piiFlagOn, false, nil)
			visibleOff := f.piiProject(org, &ws, "visible-off", "observe", piiFlagOff, false, nil)
			_, hidden := f.piiHiddenProject(org, ws, "{}", visibleOn, visibleOn)
			_, deleted := f.piiHiddenProject(org, ws, piiFlagOn, "", "")
			f.exec(`UPDATE tracer_project SET deleted = true WHERE id = $1`, deleted)
			f.exec(c.drop)

			// A new resolver, so no statement was prepared before the drop.
			got := readPII(t, routingResolver(pool, columnsPresent), visibleOn, visibleOff, hidden, deleted)
			if got[visibleOn] != (PIIRead{Enabled: true, Known: true}) || got[visibleOff] != (PIIRead{Known: true}) {
				t.Errorf("visible projects: %+v", got)
			}
			if got[hidden] != (PIIRead{Known: true, Hidden: true, Enabled: true}) {
				t.Error("live hidden project should redact without source links")
			}
			if got[deleted] != (PIIRead{}) {
				t.Error("deleted hidden project should have no setting")
			}
		})
	}
}

// The background read never waits for the write pool: while its only
// connection is taken, it reports the pool busy at once.
func TestPostgresPIIRefreshNeverWaitsForTheWritePool(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	ctx := context.Background()
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	on := f.piiProject(org, &ws, "on", "observe", piiFlagOn, false, nil)

	cfg := pool.Config()
	cfg.MaxConns = 1
	one, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer one.Close()
	r := routingResolver(one, columnsPresent)

	if got := readPII(t, r, on)[on]; !got.Enabled {
		t.Fatalf("read = %+v", got)
	}
	// The read returned its connection, which is idle now.
	got, err := r.ReadProjectPIIRedactionIfIdle(ctx, []string{on})
	if err != nil || !got[on].Enabled {
		t.Fatalf("refresh with an idle connection: %+v, %v", got, err)
	}

	held, err := one.Acquire(ctx)
	if err != nil {
		t.Fatal(err)
	}
	defer held.Release()
	start := time.Now()
	if _, err := r.ReadProjectPIIRedactionIfIdle(ctx, []string{on}); !errors.Is(err, errPIIPoolBusy) {
		t.Fatalf("refresh with the pool taken: err = %v, want busy", err)
	}
	if waited := time.Since(start); waited > time.Second {
		t.Fatalf("the refresh waited %v for the pool", waited)
	}
}

// A write pool with no open connection, as when it was just created or its
// connections were retired, is not busy: the background read opens a
// connection and reads.
func TestPostgresPIIRefreshOpensAConnectionOnAnEmptyPool(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	ctx := context.Background()
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	on := f.piiProject(org, &ws, "on", "observe", piiFlagOn, false, nil)

	cfg := pool.Config()
	cfg.MaxConns = 1
	cfg.MinConns = 0
	empty, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		t.Fatal(err)
	}
	defer empty.Close()
	if n := empty.Stat().TotalConns(); n != 0 {
		t.Fatalf("the new pool has %d connections, want none", n)
	}

	got, err := routingResolver(empty, columnsPresent).ReadProjectPIIRedactionIfIdle(ctx, []string{on})
	if err != nil || !got[on].Enabled {
		t.Fatalf("refresh on an empty pool: %+v, %v", got, err)
	}
}

// Two authenticators on one database stand for two replicas, one with the
// background refresh and one without. After a commit that turns the flag on
// returns, no reading taken PIIMaxAge or more later is a fresh off, and both
// replicas come to read it on.
func TestPostgresPIIBoundAcrossCommit(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)
	project := f.piiProject(org, &ws, "bound", "observe", piiFlagOff, false, nil)

	const maxAge = 300 * time.Millisecond
	// The loops stop before their pools close, and both before the database
	// is dropped.
	ctx, cancel := context.WithCancel(context.Background())
	var watchers sync.WaitGroup
	var pools []*pgxpool.Pool
	t.Cleanup(func() {
		cancel()
		watchers.Wait()
		for _, p := range pools {
			p.Close()
		}
	})

	type replica struct {
		a      *Authenticator
		result *ResolveResult
	}
	replicas := make([]replica, 2)
	for i := range replicas {
		own, err := pgxpool.New(context.Background(), pool.Config().ConnString())
		if err != nil {
			t.Fatal(err)
		}
		pools = append(pools, own)
		a, err := NewWithResolver(Config{}, routingResolver(own, columnsPresent), nil, slog.New(slog.NewTextHandler(io.Discard, nil)))
		if err != nil {
			t.Fatal(err)
		}
		// Below the floor Config.defaults keeps, so it is set afterwards.
		a.cfg.PIIMaxAge = maxAge
		result := &ResolveResult{OrgID: org, WorkspaceID: ws, Projects: map[string]string{"bound": project}}
		a.cache.putPositive(piiKey, result)
		replicas[i] = replica{a: a, result: result}
		// Only the first replica refreshes in the background. The second
		// relies on its readings aging out and on synchronous reads, so the
		// bound is checked without a refresh that would hide a reading kept
		// fresh too long.
		if i > 0 {
			continue
		}
		watchers.Add(1)
		go func() {
			defer watchers.Done()
			a.WatchPIISettings(ctx)
		}()
	}

	type sample struct {
		at      time.Time // taken before the call
		replica int
		reading PIIReading
	}
	var samples []sample
	poll := func() {
		for i, rep := range replicas {
			at := time.Now()
			reading := rep.a.ProjectPIIRedactions(ctx, piiKey, rep.result, []string{project})[project]
			samples = append(samples, sample{at: at, replica: i, reading: reading})
		}
		time.Sleep(5 * time.Millisecond)
	}

	for until := time.Now().Add(2 * maxAge); time.Now().Before(until); {
		poll()
	}
	tx, err := pool.Begin(ctx)
	if err != nil {
		t.Fatal(err)
	}
	if _, err := tx.Exec(ctx, `UPDATE tracer_project SET metadata = $1::jsonb WHERE id = $2`, piiFlagOn, project); err != nil {
		_ = tx.Rollback(ctx)
		t.Fatal(err)
	}
	if err := tx.Commit(ctx); err != nil {
		t.Fatal(err)
	}
	committed := time.Now()
	bound := committed.Add(maxAge)

	seenOn := make([]bool, len(replicas))
	for deadline := committed.Add(15 * time.Second); ; {
		poll()
		done := time.Now().After(bound.Add(4 * maxAge))
		for _, s := range samples[len(samples)-len(replicas):] {
			if s.reading.State == PIIFresh && s.reading.Enabled {
				seenOn[s.replica] = true
			}
		}
		for _, on := range seenOn {
			done = done && on
		}
		if done {
			break
		}
		if time.Now().After(deadline) {
			t.Fatalf("not every replica read the flag on within 15s of the commit: %v", seenOn)
		}
	}

	offBefore := make([]int, len(replicas))
	after := make([]int, len(replicas))
	for _, s := range samples {
		switch {
		case s.at.Before(committed):
			if s.reading.State == PIIFresh && !s.reading.Enabled {
				offBefore[s.replica]++
			}
		case !s.at.Before(bound):
			after[s.replica]++
			if s.reading.State == PIIFresh && !s.reading.Enabled {
				t.Errorf("replica %d, %v after the commit: %+v is a fresh off after the bound",
					s.replica, s.at.Sub(committed), s.reading)
			}
		}
	}
	for i := range replicas {
		if offBefore[i] == 0 || after[i] == 0 {
			t.Fatalf("replica %d: %d fresh off readings before the commit, %d after the bound; the run proves nothing",
				i, offBefore[i], after[i])
		}
	}
}
