package auth

import (
	"context"
	"errors"
	"regexp"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
)

func piiHide(string) (PIIRead, error) {
	return PIIRead{Enabled: true, HideIO: true, Known: true}, nil
}

func piiReadA(a *Authenticator, result *ResolveResult) PIIReading {
	return a.ProjectPIIRedactions(context.Background(), piiKey, result, []string{piiVisibleA})[piiVisibleA]
}

// The mode is read with the setting, and a change of either lands on the next
// refresh.
func TestPIIHideIOIsReadWithTheSetting(t *testing.T) {
	clock := newPIIClock()
	reader := &fakePIIReader{answer: piiAnswer(piiHide)}
	a, result := newPIIAuth(clock, reader, 30*time.Second)
	if r := piiReadA(a, result); r.State != PIIFresh || !r.Enabled || !r.HideIO {
		t.Fatalf("reading = %+v, want fresh, on and hide_io", r)
	}
	for _, step := range []struct {
		name string
		read PIIRead
		want bool
	}{
		{"default mode", PIIRead{Enabled: true, Known: true}, false},
		{"hide_io again", PIIRead{Enabled: true, HideIO: true, Known: true}, true},
		// The mode stays stored while the setting is off, and must not count.
		{"turned off", PIIRead{HideIO: true, Known: true}, false},
	} {
		clock.Advance(time.Second)
		reader.setAnswer(piiAnswer(func(string) (PIIRead, error) { return step.read, nil }))
		a.refreshPIISettings(context.Background())
		if r := piiReadA(a, result); r.State != PIIFresh || r.Enabled != step.read.Enabled || r.HideIO != step.want {
			t.Errorf("%s: reading = %+v, want hide_io %v", step.name, r, step.want)
		}
	}
}

// The last known mode survives failed refreshes for as long as the last known
// on setting does.
func TestPIIHideIOSurvivesFailedRefresh(t *testing.T) {
	clock := newPIIClock()
	reader := &fakePIIReader{answer: piiAnswer(piiHide)}
	a, result := newPIIAuth(clock, reader, 30*time.Second)
	if r := piiReadA(a, result); !r.HideIO {
		t.Fatalf("first reading = %+v", r)
	}
	reader.setAnswer(func([]string) (map[string]PIIRead, error) { return nil, errors.New("primary unavailable") })
	for _, wait := range []time.Duration{time.Minute, time.Hour} {
		clock.Advance(wait)
		if r := piiReadA(a, result); r.State != PIIRefreshFailed || !r.Enabled || !r.HideIO {
			t.Errorf("after %v: reading = %+v, want a failed refresh that is on and hide_io", wait, r)
		}
	}
}

// Both queries read the mode only of projects that turn the setting on, and
// return it just before the setting.
func TestPIIQueriesReadTheRedactionMode(t *testing.T) {
	mode := regexp.MustCompile(`AND metadata -> 'pii_redaction_mode' = '"hide_io"'::jsonb\n\s*AND \(` +
		regexp.QuoteMeta(projectPIIRedactionExpr) + `\)`)
	for _, c := range []struct {
		name  string
		query string
		want  int
	}{
		{"piiEffectiveQuery", piiEffectiveQuery, 2},
		{"piiNameWideQuery", piiNameWideQuery, 1},
	} {
		if n := len(mode.FindAllString(c.query, -1)); n != c.want {
			t.Errorf("%s reads the mode with the setting %d times, want %d", c.name, n, c.want)
		}
		if n := strings.Count(c.query, "pii_redaction_mode"); n != c.want {
			t.Errorf("%s names the mode %d times, want %d", c.name, n, c.want)
		}
	}
}

const (
	piiModeHide       = `{"pii_redaction_enabled": true, "pii_redaction_mode": "hide_io"}`
	piiModeMask       = `{"pii_redaction_enabled": true, "pii_redaction_mode": "mask_pii"}`
	piiModeHideButOff = `{"pii_redaction_enabled": false, "pii_redaction_mode": "hide_io"}`
)

// The mode follows the same projects as the setting: the name's live projects
// of any trace_type, and the sources of a hidden simulation project. The
// stricter mode wins.
func TestPostgresPIIReadsTheRedactionMode(t *testing.T) {
	pool := routingDatabase(t)
	f := routingFixture{t: t, pool: pool}
	org := uuid.NewString()
	ws := f.workspace(org, true, true, false)

	want := map[string]PIIRead{}
	project := func(name, traceType, metadata string) string {
		return f.piiProject(org, &ws, name, traceType, metadata, false, nil)
	}
	hide := project("hide", "observe", piiModeHide)
	want[hide] = PIIRead{Enabled: true, HideIO: true, Known: true}
	mask := project("mask", "observe", piiModeMask)
	want[mask] = PIIRead{Enabled: true, Known: true}
	want[project("no-mode", "observe", piiFlagOn)] = PIIRead{Enabled: true, Known: true}
	off := project("off", "observe", piiModeHideButOff)
	want[off] = PIIRead{Known: true}
	want[project("twin", "observe", piiModeMask)] = PIIRead{Enabled: true, HideIO: true, Known: true}
	project("twin", "experiment", piiModeHide)
	// The mode of a project that is off does not count for its name.
	want[project("off-twin", "observe", piiModeMask)] = PIIRead{Enabled: true, Known: true}
	project("off-twin", "experiment", piiModeHideButOff)

	hidden := func(own, production, provider string) string {
		_, id := f.piiHiddenProject(org, ws, own, production, provider)
		return id
	}
	want[hidden("{}", hide, "")] = PIIRead{Enabled: true, HideIO: true, Known: true, Hidden: true}
	want[hidden("{}", mask, hide)] = PIIRead{Enabled: true, HideIO: true, Known: true, Hidden: true}
	want[hidden("{}", mask, "")] = PIIRead{Enabled: true, Known: true, Hidden: true}
	want[hidden("{}", off, "")] = PIIRead{Known: true, Hidden: true}

	ids := make([]string, 0, len(want))
	for id := range want {
		ids = append(ids, id)
	}
	got := readPII(t, routingResolver(pool, columnsPresent), ids...)
	for id, w := range want {
		if got[id] != w {
			t.Errorf("%s: read = %+v, want %+v", id, got[id], w)
		}
	}

	// Without the source links a visible project's mode is read as before.
	mq := &piiMissingLinkQuerier{q: pool}
	fallback, err := readProjectPIIRedaction(context.Background(), mq, []string{hide, mask, off})
	if err != nil {
		t.Fatalf("without source links: %v", err)
	}
	if !mq.fellBack {
		t.Fatal("without source links: expected fallback to piiNameWideQuery")
	}
	for _, id := range []string{hide, mask, off} {
		if fallback[id] != want[id] {
			t.Errorf("without source links, %s: read = %+v, want %+v", id, fallback[id], want[id])
		}
	}
}

// piiMissingLinkQuerier wraps a real PostgreSQL pool so piiEffectiveQuery
// reports a missing link column (42703) and exercises piiNameWideQuery.
type piiMissingLinkQuerier struct {
	q        pgQuerier
	fellBack bool
}

func (m *piiMissingLinkQuerier) Query(ctx context.Context, sql string, args ...any) (pgx.Rows, error) {
	if sql == piiEffectiveQuery {
		return nil, &pgconn.PgError{Code: "42703", Message: `column "production_project_id" does not exist`}
	}
	if sql == piiNameWideQuery {
		m.fellBack = true
	}
	return m.q.Query(ctx, sql, args...)
}
