package chwriter

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"net/url"
	"sort"
	"strings"
	"sync"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
	"github.com/redis/go-redis/v9"
)

// definitionsCH is a ClickHouse HTTP double for the gate's definition probes:
// system.columns with defaults on the writer's endpoint, the
// clusterAllReplicas host list and per-host columns, and local
// ReplacingMergeTree tables. It records every request.
type definitionsCH struct {
	mu sync.Mutex
	// local maps a table to the columns the writer's endpoint reports.
	local map[string][]trajectory.ColumnContract
	// hosts answers clusterAllReplicas(cluster, system.one).
	hosts []string
	// byHost answers clusterAllReplicas(cluster, system.columns).
	byHost map[string][]trajectory.ColumnContract
	// failColumns answers every system.columns query with an exception.
	failColumns bool
	// failCluster answers every clusterAllReplicas query with an exception.
	failCluster bool
	// requests are the raw URL query and the body of every request.
	requests []string
}

func newDefinitionsCH() *definitionsCH {
	ch := &definitionsCH{local: map[string][]trajectory.ColumnContract{}}
	ch.local["spans"] = spans040()
	ch.local[trajectory.ItemsTable] = trajectory.ItemsColumns
	return ch
}

func (c *definitionsCH) handler() http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		body, _ := io.ReadAll(r.Body)
		sql := string(body)
		c.mu.Lock()
		defer c.mu.Unlock()
		c.requests = append(c.requests, r.URL.RawQuery+"\n"+sql)
		cluster := strings.Contains(sql, "clusterAllReplicas")
		if (c.failColumns && strings.Contains(sql, "system.columns")) || (c.failCluster && cluster) {
			w.Header().Set("X-ClickHouse-Exception-Code", "497")
			http.Error(w, "Code: 497. DB::Exception: Not enough privileges", http.StatusForbidden)
			return
		}
		enc := json.NewEncoder(w)
		switch {
		case cluster && strings.Contains(sql, "system.one"):
			for _, host := range c.hosts {
				_ = enc.Encode(map[string]string{"host": host})
			}
		case cluster && strings.Contains(sql, "system.columns"):
			hosts := make([]string, 0, len(c.byHost))
			for host := range c.byHost {
				hosts = append(hosts, host)
			}
			sort.Strings(hosts)
			for _, host := range hosts {
				for _, col := range c.byHost[host] {
					row := definitionRow(col)
					row["host"] = host
					_ = enc.Encode(row)
				}
			}
		case strings.Contains(sql, "system.columns"):
			for _, col := range c.local[r.URL.Query().Get("param_table")] {
				_ = enc.Encode(definitionRow(col))
			}
		case strings.Contains(sql, "system.tables"):
			_ = enc.Encode(map[string]string{"engine": "ReplacingMergeTree"})
		}
	}
}

// requestsMatching returns the recorded requests whose body contains s.
func (c *definitionsCH) requestsMatching(s string) []string {
	c.mu.Lock()
	defer c.mu.Unlock()
	var out []string
	for _, req := range c.requests {
		if _, body, _ := strings.Cut(req, "\n"); strings.Contains(body, s) {
			out = append(out, req)
		}
	}
	return out
}

func (c *definitionsCH) set(edit func(c *definitionsCH)) {
	c.mu.Lock()
	defer c.mu.Unlock()
	edit(c)
}

func definitionRow(col trajectory.ColumnContract) map[string]string {
	return map[string]string{"name": col.Name, "type": col.Type,
		"default_kind": col.DefaultKind, "default_expression": col.DefaultExpression}
}

// spans040 is a spans table after 028 and 040: one 002 column, the 028 base
// columns and the six pointer columns with their 028 and 040 types and
// defaults.
func spans040() []trajectory.ColumnContract {
	return append([]trajectory.ColumnContract{{Name: "span_id", Type: "String"}}, trajectory.SpansGateColumns()...)
}

// edited returns a copy of cols with the column name changed by edit, or
// without it when edit is nil.
func edited(cols []trajectory.ColumnContract, name string, edit func(*trajectory.ColumnContract)) []trajectory.ColumnContract {
	var out []trajectory.ColumnContract
	for _, col := range cols {
		if col.Name == name {
			if edit == nil {
				continue
			}
			edit(&col)
		}
		out = append(out, col)
	}
	return out
}

func newDefinitionsWriter(t *testing.T, ch *definitionsCH, database string) *Writer {
	t.Helper()
	srv := httptest.NewServer(ch.handler())
	t.Cleanup(srv.Close)
	cfg := mkConfig(t, srv.URL)
	cfg.Database = database
	w, err := New(cfg)
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { w.Close() })
	return w
}

// gateOverWriter builds a real gate that probes through a Writer on ch, with
// the operator key present, a settable clock and a JSON log.
func gateOverWriter(t *testing.T, ch *definitionsCH, cluster string) (*trajectory.Gate, *time.Time, *bytes.Buffer) {
	t.Helper()
	w := newDefinitionsWriter(t, ch, "default")
	mr := miniredis.RunT(t)
	if err := mr.Set(trajectory.DefaultGateKey, "1"); err != nil {
		t.Fatal(err)
	}
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { rdb.Close() })
	now := time.Date(2026, 12, 2, 12, 0, 0, 0, time.UTC)
	logs := &bytes.Buffer{}
	g := trajectory.NewGate(trajectory.GateConfig{
		Prober:     w,
		Redis:      rdb,
		SpansTable: "spans",
		Cluster:    cluster,
		Now:        func() time.Time { return now },
		Log:        slog.New(slog.NewJSONHandler(logs, nil)),
	})
	return g, &now, logs
}

// checkGate runs one check and requires its verdict.
func checkGate(t *testing.T, g *trajectory.Gate, label string, open bool, reason string) {
	t.Helper()
	g.Check(context.Background())
	state, got := g.State()
	if g.Open() != open || got != reason {
		t.Fatalf("%s: gate open=%v (state %s, reason %q), want open=%v reason %q", label, g.Open(), state, got, open, reason)
	}
}

// TestTableColumnDefinitionsReadsDefaults: the Writer reads type,
// default_kind and default_expression from system.columns under readonly=1
// with the database and table bound, so the 040 spans columns satisfy
// DefinitionProblems; a missing table reads as no columns.
func TestTableColumnDefinitionsReadsDefaults(t *testing.T) {
	ch := newDefinitionsCH()
	w := newDefinitionsWriter(t, ch, "tenant_db")
	defs, err := w.TableColumnDefinitions(context.Background(), "spans")
	if err != nil {
		t.Fatal(err)
	}
	want := trajectory.ColumnDefinition{Type: "LowCardinality(String)", DefaultKind: "DEFAULT", DefaultExpression: "'inline'"}
	if defs["payload_encoding"] != want || len(defs) != len(spans040()) {
		t.Fatalf("definitions %v", defs)
	}
	if problems := trajectory.DefinitionProblems(trajectory.SpansPointerColumns, defs); len(problems) != 0 {
		t.Fatalf("the 040 spans columns must match the contract: %v", problems)
	}
	reqs := ch.requestsMatching("default_kind, default_expression FROM system.columns")
	if len(reqs) != 1 {
		t.Fatalf("%d definitions queries, want 1", len(reqs))
	}
	rawQuery, body, _ := strings.Cut(reqs[0], "\n")
	q, _ := url.ParseQuery(rawQuery)
	if q.Get("readonly") != "1" || q.Get("param_db") != "tenant_db" || q.Get("param_table") != "spans" ||
		q.Get("database") != "tenant_db" || q.Has("param_cluster") {
		t.Fatalf("definitions params %v", q)
	}
	if !strings.Contains(body, "{db:String}") || !strings.Contains(body, "{table:String}") {
		t.Fatalf("the database and table must be bound, not interpolated: %s", body)
	}
	defs, err = w.TableColumnDefinitions(context.Background(), "spans'; --")
	if err != nil || len(defs) != 0 {
		t.Fatalf("a missing table reads as no columns: %v %v", defs, err)
	}
}

// TestClusterTableColumnDefinitionsUnionOfHosts: as the backend's cluster
// probe does, the replicas are the union of the clusterAllReplicas(system.one)
// hosts and the hosts that report columns, and a replica without the table is
// present with no columns. The cluster is bound, under readonly=2.
func TestClusterTableColumnDefinitionsUnionOfHosts(t *testing.T) {
	ch := newDefinitionsCH()
	ch.hosts = []string{"ch-0", "ch-1", "ch-2"}
	ch.byHost = map[string][]trajectory.ColumnContract{
		"ch-0":    spans040(),
		"ch-1":    edited(spans040(), "payload_envelope", nil),
		"ch-late": spans040(),
	}
	w := newDefinitionsWriter(t, ch, "tenant_db")
	byHost, err := w.ClusterTableColumnDefinitions(context.Background(), "fi_cluster", "spans")
	if err != nil {
		t.Fatal(err)
	}
	if len(byHost) != 4 {
		t.Fatalf("replicas %v, want ch-0, ch-1, ch-2 and ch-late", byHost)
	}
	if problems := trajectory.DefinitionProblems(trajectory.SpansPointerColumns, byHost["ch-0"]); len(problems) != 0 {
		t.Fatalf("ch-0: %v", problems)
	}
	if problems := trajectory.DefinitionProblems(trajectory.SpansPointerColumns, byHost["ch-1"]); fmt.Sprint(problems) != "[payload_envelope]" {
		t.Fatalf("ch-1: %v", problems)
	}
	if defs, ok := byHost["ch-2"]; !ok || len(defs) != 0 {
		t.Fatalf("a replica without the table must be present with no columns: %v present=%v", defs, ok)
	}
	if _, ok := byHost["ch-late"]; !ok {
		t.Fatal("a host that reports columns but not in the host list must be checked too")
	}
	reqs := ch.requestsMatching("clusterAllReplicas")
	if len(reqs) != 2 {
		t.Fatalf("%d cluster queries, want 2 (hosts, columns)", len(reqs))
	}
	for _, req := range reqs {
		rawQuery, body, _ := strings.Cut(req, "\n")
		q, _ := url.ParseQuery(rawQuery)
		if q.Get("param_cluster") != "fi_cluster" || q.Get("readonly") != "2" ||
			q.Get("param_db") != "tenant_db" || q.Get("param_table") != "spans" {
			t.Fatalf("cluster query params %v", q)
		}
		if strings.Contains(body, "fi_cluster") || !strings.Contains(body, "clusterAllReplicas({cluster:String}, system.") {
			t.Fatalf("the cluster must be bound, not interpolated: %s", body)
		}
	}
}

// TestClusterTableColumnDefinitionsErrors: a cluster that reports no host is
// an error even when column rows came back, and a failed cluster query is an
// error.
func TestClusterTableColumnDefinitionsErrors(t *testing.T) {
	ch := newDefinitionsCH()
	ch.byHost = map[string][]trajectory.ColumnContract{"ch-0": spans040()}
	w := newDefinitionsWriter(t, ch, "default")
	byHost, err := w.ClusterTableColumnDefinitions(context.Background(), "fi_cluster", "spans")
	if err == nil || byHost != nil || !strings.Contains(err.Error(), "reported no replicas") {
		t.Fatalf("no hosts must be an error: %v %v", byHost, err)
	}
	ch.set(func(c *definitionsCH) {
		c.hosts = []string{"ch-0"}
		c.failCluster = true
	})
	if byHost, err := w.ClusterTableColumnDefinitions(context.Background(), "fi_cluster", "spans"); err == nil || byHost != nil {
		t.Fatalf("a refused cluster query must be an error: %v %v", byHost, err)
	}
}

// TestGateOverWriterComparesDefaults: with the real Writer as its prober the
// gate compares the spans pointer columns' defaults, as the backend's
// read-state probe does, and never sends the types-only query.
func TestGateOverWriterComparesDefaults(t *testing.T) {
	ch := newDefinitionsCH()
	g, _, logs := gateOverWriter(t, ch, "")
	checkGate(t, g, "040 defaults", true, "")
	for _, tc := range []struct {
		name, column string
		edit         func(*trajectory.ColumnContract)
	}{
		{"drifted value", "payload_encoding", func(c *trajectory.ColumnContract) { c.DefaultExpression = "'items_v1'" }},
		{"materialized", "item_scope_id", func(c *trajectory.ColumnContract) { c.DefaultKind = "MATERIALIZED" }},
		{"no default", "input_item_hashes", func(c *trajectory.ColumnContract) { c.DefaultKind, c.DefaultExpression = "", "" }},
		{"space literal", "payload_envelope", func(c *trajectory.ColumnContract) { c.DefaultExpression = "' '" }},
	} {
		ch.set(func(c *definitionsCH) { c.local["spans"] = edited(spans040(), tc.column, tc.edit) })
		checkGate(t, g, tc.name, false, "schema_missing:spans")
		ch.set(func(c *definitionsCH) { c.local["spans"] = spans040() })
		checkGate(t, g, tc.name+" fixed", true, "")
	}
	if typesOnly := ch.requestsMatching("SELECT name, type FROM"); len(typesOnly) != 0 {
		t.Fatalf("the gate sent the types-only query: %q", typesOnly)
	}
	if strings.Contains(logs.String(), "trajectory_gate_defaults_unchecked") {
		t.Fatalf("the Writer reports defaults; the gate must not fall back to types only: %s", logs.String())
	}
}

// TestGateOverWriterFailsClosedWithoutDefinitions: when the definitions
// probe cannot be read the gate never opens, and an open gate closes after
// two intervals; it never falls back to the types-only query.
func TestGateOverWriterFailsClosedWithoutDefinitions(t *testing.T) {
	ch := newDefinitionsCH()
	ch.failColumns = true
	g, clock, logs := gateOverWriter(t, ch, "")
	g.Check(context.Background())
	if state, _ := g.State(); g.Open() || state != trajectory.GateUnknown {
		t.Fatalf("an unreadable definitions probe must keep the gate closed: open=%v state %s", g.Open(), state)
	}
	ch.set(func(c *definitionsCH) { c.failColumns = false })
	checkGate(t, g, "definitions readable", true, "")
	ch.set(func(c *definitionsCH) { c.failColumns = true })
	*clock = clock.Add(2*trajectory.DefaultGateInterval + time.Second)
	checkGate(t, g, "definitions unreadable for two intervals", false, "checks_failing")
	if typesOnly := ch.requestsMatching("SELECT name, type FROM"); len(typesOnly) != 0 {
		t.Fatalf("an unreadable definitions probe must not fall back to the types-only query: %q", typesOnly)
	}
	if strings.Contains(logs.String(), "trajectory_gate_defaults_unchecked") {
		t.Fatalf("the gate fell back to types only: %s", logs.String())
	}
}

// TestGateOverWriterChecksEveryReplica: with a cluster the gate, probing
// through the Writer, keeps dedup off while any replica (including one only
// seen in the column rows) misses a spans pointer column, declares it
// otherwise or lacks the table, and reopens when the replica catches up. A
// cluster that reports no replica never opens it.
func TestGateOverWriterChecksEveryReplica(t *testing.T) {
	ch := newDefinitionsCH()
	ch.hosts = []string{"ch-0", "ch-1"}
	ch.byHost = map[string][]trajectory.ColumnContract{"ch-0": spans040(), "ch-1": spans040()}
	g, _, logs := gateOverWriter(t, ch, "fi_cluster")
	checkGate(t, g, "every replica exact", true, "")
	drifted := edited(spans040(), "payload_encoding", func(c *trajectory.ColumnContract) { c.DefaultExpression = "'items_v1'" })
	for _, tc := range []struct {
		name   string
		byHost map[string][]trajectory.ColumnContract
	}{
		{"default drifted on one replica", map[string][]trajectory.ColumnContract{"ch-0": spans040(), "ch-1": drifted}},
		{"column missing on one replica", map[string][]trajectory.ColumnContract{"ch-0": spans040(), "ch-1": edited(spans040(), "payload_envelope", nil)}},
		{"table missing on one replica", map[string][]trajectory.ColumnContract{"ch-0": spans040()}},
		{"lagging replica seen only in the column rows", map[string][]trajectory.ColumnContract{"ch-0": spans040(), "ch-1": spans040(), "ch-2": drifted}},
	} {
		ch.set(func(c *definitionsCH) { c.byHost = tc.byHost })
		checkGate(t, g, tc.name, false, "schema_lagging_replicas:spans")
		ch.set(func(c *definitionsCH) {
			c.byHost = map[string][]trajectory.ColumnContract{"ch-0": spans040(), "ch-1": spans040()}
		})
		checkGate(t, g, tc.name+" caught up", true, "")
	}
	if !strings.Contains(logs.String(), `"event":"trajectory_schema_lagging_replicas"`) {
		t.Fatalf("a lagging replica must be logged: %s", logs.String())
	}
	if strings.Contains(logs.String(), "trajectory_cluster_probe_unsupported") {
		t.Fatalf("the Writer reads every replica: %s", logs.String())
	}

	empty := newDefinitionsCH()
	empty.byHost = map[string][]trajectory.ColumnContract{"ch-0": spans040()}
	g, _, _ = gateOverWriter(t, empty, "fi_cluster")
	g.Check(context.Background())
	if state, _ := g.State(); g.Open() || state != trajectory.GateUnknown {
		t.Fatalf("a cluster without replicas must not open the gate: open=%v state %s", g.Open(), state)
	}
}
