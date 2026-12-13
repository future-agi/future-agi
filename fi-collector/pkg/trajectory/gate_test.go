package trajectory

import (
	"bytes"
	"context"
	"errors"
	"io"
	"log/slog"
	"os"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"testing"
	"time"

	"github.com/alicebob/miniredis/v2"
	"github.com/redis/go-redis/v9"
)

// fakeProber serves system.columns / system.tables answers from a schema with
// 028 and 040 applied. Guarded: Run calls it from another goroutine.
type fakeProber struct {
	mu      sync.Mutex
	columns map[string]map[string]string
	topo    map[string]TableTopology
	err     error
	calls   int
}

func fullSchemaProber() *fakeProber {
	p := &fakeProber{columns: map[string]map[string]string{}, topo: map[string]TableTopology{}}
	spans := map[string]string{"span_id": "String", "input": "String"}
	for _, c := range SpansGateColumns() {
		spans[c.Name] = c.Type
	}
	items := map[string]string{}
	for _, c := range ItemsColumns {
		items[c.Name] = c.Type
	}
	p.columns["spans"], p.columns[ItemsTable] = spans, items
	p.topo["spans"] = TableTopology{Exists: true, Engine: "ReplacingMergeTree"}
	p.topo[ItemsTable] = TableTopology{Exists: true, Engine: "ReplacingMergeTree"}
	return p
}

func (p *fakeProber) TableColumns(_ context.Context, table string) (map[string]string, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.calls++
	if p.err != nil {
		return nil, p.err
	}
	out := map[string]string{}
	for k, v := range p.columns[table] {
		out[k] = v
	}
	return out, nil
}

func (p *fakeProber) TableTopology(_ context.Context, table string) (TableTopology, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.calls++
	if p.err != nil {
		return TableTopology{}, p.err
	}
	return p.topo[table], nil
}

func (p *fakeProber) set(f func(p *fakeProber)) {
	p.mu.Lock()
	defer p.mu.Unlock()
	f(p)
}

func (p *fakeProber) callCount() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	return p.calls
}

type fakeClock struct{ nanos atomic.Int64 }

func newFakeClock() *fakeClock {
	c := &fakeClock{}
	c.nanos.Store(time.Date(2026, 11, 28, 12, 0, 0, 0, time.UTC).UnixNano())
	return c
}
func (c *fakeClock) Now() time.Time          { return time.Unix(0, c.nanos.Load()).UTC() }
func (c *fakeClock) Advance(d time.Duration) { c.nanos.Add(int64(d)) }

// syncBuffer is a goroutine-safe log sink.
type syncBuffer struct {
	mu  sync.Mutex
	buf bytes.Buffer
}

func (b *syncBuffer) Write(p []byte) (int, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.Write(p)
}

func (b *syncBuffer) String() string {
	b.mu.Lock()
	defer b.mu.Unlock()
	return b.buf.String()
}

type gateFixture struct {
	gate   *Gate
	prober *fakeProber
	mr     *miniredis.Miniredis
	clock  *fakeClock
	logs   *syncBuffer
}

func newGateFixture(t *testing.T, keyPresent bool) *gateFixture {
	t.Helper()
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { rdb.Close() })
	if keyPresent {
		if err := mr.Set(DefaultGateKey, "1"); err != nil {
			t.Fatal(err)
		}
	}
	f := &gateFixture{prober: fullSchemaProber(), mr: mr, clock: newFakeClock(), logs: &syncBuffer{}}
	f.gate = NewGate(GateConfig{
		Prober: f.prober, Redis: rdb, Now: f.clock.Now,
		Log: slog.New(slog.NewJSONHandler(f.logs, &slog.HandlerOptions{Level: slog.LevelDebug})),
	})
	return f
}

func (f *gateFixture) check(t *testing.T) {
	t.Helper()
	f.gate.Check(context.Background())
}

func TestGateKeyIsTheBackendStopButton(t *testing.T) {
	// The backend's trajectory_store_gate command sets and deletes this key.
	if DefaultGateKey != "fi:trajectory:dedup_allowed" {
		t.Fatalf("gate key changed: %q", DefaultGateKey)
	}
}

// TestTrajectorySchemaContractMatches040 parses 040_trajectory_items.sql so
// the gate's contract cannot drift from the migration.
func TestTrajectorySchemaContractMatches040(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "futureagi", "tracer", "services", "clickhouse", "v2", "schema", "040_trajectory_items.sql"))
	if err != nil {
		t.Fatal(err)
	}
	var lines []string
	for _, line := range strings.Split(string(raw), "\n") {
		line, _, _ = strings.Cut(line, "--")
		if strings.TrimSpace(line) != "" {
			lines = append(lines, strings.TrimSpace(line))
		}
	}
	columnType := func(rest string) string {
		for _, stop := range []string{" DEFAULT ", " CODEC(", " MATERIALIZED "} {
			if i := strings.Index(rest, stop); i >= 0 {
				rest = rest[:i]
			}
		}
		return strings.TrimSpace(strings.TrimSuffix(strings.TrimSpace(rest), ","))
	}
	columnDefault := func(rest string) (kind, expr string) {
		i := strings.Index(rest, " DEFAULT ")
		if i < 0 {
			return "", ""
		}
		expr = rest[i+len(" DEFAULT "):]
		if j := strings.Index(expr, " CODEC("); j >= 0 {
			expr = expr[:j]
		}
		return "DEFAULT", strings.TrimSpace(strings.TrimRight(strings.TrimSpace(expr), ",;"))
	}
	items := map[string]string{}
	spans := map[string]string{}
	spansDefs := map[string]ColumnDefinition{}
	inItems := false
	for i, line := range lines {
		switch {
		case strings.HasSuffix(line, ItemsTable) && i+1 < len(lines) && lines[i+1] == "(":
			inItems = true
		case inItems && line == "(":
		case inItems && line == ")":
			inItems = false
		case inItems:
			name, rest, _ := strings.Cut(line, " ")
			items[name] = columnType(rest)
		case strings.HasPrefix(line, "ADD COLUMN IF NOT EXISTS "):
			name, rest, _ := strings.Cut(strings.TrimPrefix(line, "ADD COLUMN IF NOT EXISTS "), " ")
			spans[name] = columnType(rest)
			kind, expr := columnDefault(rest)
			spansDefs[name] = ColumnDefinition{Type: columnType(rest), DefaultKind: kind, DefaultExpression: expr}
		}
	}
	// The spans pointer columns' defaults are part of the contract (the
	// backend's read-state probe compares them), so they are pinned to 040 too.
	for _, col := range SpansPointerColumns {
		if !col.CheckDefault || col.DefaultKind == "" {
			t.Fatalf("spans.%s: the gate must compare its 040 default", col.Name)
		}
	}
	if problems := DefinitionProblems(SpansPointerColumns, spansDefs); len(problems) > 0 {
		t.Fatalf("spans: gate contract defaults differ from 040: %v", problems)
	}
	for label, pair := range map[string]struct {
		contract []ColumnContract
		parsed   map[string]string
	}{"trajectory_items": {ItemsColumns, items}, "spans": {SpansPointerColumns, spans}} {
		if len(pair.parsed) != len(pair.contract) {
			t.Fatalf("%s: 040 defines %d columns %v, the gate checks %d", label, len(pair.parsed), pair.parsed, len(pair.contract))
		}
		if problems := SchemaProblems(pair.contract, pair.parsed); len(problems) > 0 {
			t.Fatalf("%s: gate contract differs from 040: %v", label, problems)
		}
	}
}

// TestSpansBaseColumnsMatch028 parses 028_environment_release.sql so the
// gate's spans base columns cannot drift from the migration.
func TestSpansBaseColumnsMatch028(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "..", "..", "futureagi", "tracer", "services", "clickhouse", "v2", "schema", "028_environment_release.sql"))
	if err != nil {
		t.Fatal(err)
	}
	defs := map[string]ColumnDefinition{}
	for _, line := range strings.Split(string(raw), "\n") {
		line, _, _ = strings.Cut(line, "--")
		line = strings.TrimSpace(line)
		if !strings.HasPrefix(line, "ADD COLUMN IF NOT EXISTS ") {
			continue
		}
		name, rest, _ := strings.Cut(strings.TrimPrefix(line, "ADD COLUMN IF NOT EXISTS "), " ")
		typ, expr, found := strings.Cut(rest, " DEFAULT ")
		if !found {
			t.Fatalf("spans.%s: 028 declares no DEFAULT", name)
		}
		defs[name] = ColumnDefinition{Type: strings.TrimSpace(typ), DefaultKind: "DEFAULT",
			DefaultExpression: strings.TrimSpace(strings.TrimRight(strings.TrimSpace(expr), ",;"))}
	}
	if len(defs) != len(SpansBaseColumns) {
		t.Fatalf("028 adds %d spans columns %v, the gate checks %d", len(defs), defs, len(SpansBaseColumns))
	}
	for _, col := range SpansBaseColumns {
		if !col.CheckDefault || col.DefaultKind == "" {
			t.Fatalf("spans.%s: the gate must compare its 028 default", col.Name)
		}
	}
	if problems := DefinitionProblems(SpansBaseColumns, defs); len(problems) > 0 {
		t.Fatalf("spans: gate base columns differ from 028: %v", problems)
	}
}

func TestGateUnknownAtStartWritesInline(t *testing.T) {
	f := newGateFixture(t, true)
	if f.gate.Open() {
		t.Fatal("a gate that has not checked yet must be closed")
	}
	if state, _ := f.gate.State(); state != GateUnknown {
		t.Fatalf("state %s, want unknown", state)
	}
	var nilGate *Gate
	if nilGate.Open() {
		t.Fatal("a nil gate must be closed")
	}
	f.check(t)
	if !f.gate.Open() {
		state, reason := f.gate.State()
		t.Fatalf("full schema and key present: gate must open (state %s, %s)", state, reason)
	}
	if got := f.gate.ItemsInsertSettings().Get("insert_quorum"); got != "auto" {
		t.Fatalf("plain MergeTree quorum %q, want auto", got)
	}
}

func TestGateMissingColumnClosed(t *testing.T) {
	for _, tc := range []struct{ table, column string }{
		{"spans", "payload_envelope"},
		{"spans", "input_item_hashes"},
		{ItemsTable, "persisted_at"},
	} {
		t.Run(tc.table+"."+tc.column, func(t *testing.T) {
			f := newGateFixture(t, true)
			f.check(t)
			if !f.gate.Open() {
				t.Fatal("baseline must open")
			}
			f.prober.set(func(p *fakeProber) { delete(p.columns[tc.table], tc.column) })
			f.check(t)
			if f.gate.Open() {
				t.Fatalf("missing %s.%s must close the gate", tc.table, tc.column)
			}
			if !strings.Contains(f.logs.String(), `"event":"trajectory_schema_missing"`) || !strings.Contains(f.logs.String(), tc.column) {
				t.Fatalf("missing column not logged with event trajectory_schema_missing: %s", f.logs.String())
			}
		})
	}
	f := newGateFixture(t, true)
	f.prober.set(func(p *fakeProber) { delete(p.columns, ItemsTable) })
	f.check(t)
	if f.gate.Open() {
		t.Fatal("a missing trajectory_items table must keep the gate closed")
	}
}

// TestGateRequiresSpansBaseColumns: every span row carries environment and
// release (028), and a pointer batch is inserted strictly, so a spans table
// with 040's pointer columns but without 028's keeps the gate closed, locally
// (types-only and definition probers) and on any replica of a cluster, and
// the gate opens once they are present.
func TestGateRequiresSpansBaseColumns(t *testing.T) {
	for _, column := range []string{"environment", "release"} {
		t.Run("types only/"+column, func(t *testing.T) {
			f := newGateFixture(t, true)
			var typ string
			f.prober.set(func(p *fakeProber) {
				typ = p.columns["spans"][column]
				delete(p.columns["spans"], column)
			})
			f.check(t)
			if f.gate.Open() {
				t.Fatalf("spans without %s must keep the gate closed", column)
			}
			if _, reason := f.gate.State(); reason != "schema_missing:spans" {
				t.Fatalf("reason %q, want schema_missing:spans", reason)
			}
			if !strings.Contains(f.logs.String(), `"event":"trajectory_schema_missing"`) || !strings.Contains(f.logs.String(), `"columns":["`+column+`"]`) {
				t.Fatalf("missing base column not logged with event trajectory_schema_missing: %s", f.logs.String())
			}
			f.prober.set(func(p *fakeProber) { p.columns["spans"][column] = typ })
			f.check(t)
			if !f.gate.Open() {
				state, reason := f.gate.State()
				t.Fatalf("spans with %s must open the gate (state %s, %s)", column, state, reason)
			}
		})
		t.Run("definitions/"+column, func(t *testing.T) {
			p := newDefinitionProber()
			g, logs := newProberGate(t, p, "")
			exact := exactSpansDefinitions()[column]
			p.set(func(*fakeProber) { delete(p.defs["spans"], column) })
			g.Check(context.Background())
			if g.Open() {
				t.Fatalf("spans without %s must keep the gate closed", column)
			}
			if !strings.Contains(logs.String(), `"event":"trajectory_schema_missing"`) || !strings.Contains(logs.String(), `"columns":["`+column+`"]`) {
				t.Fatalf("missing base column not logged: %s", logs.String())
			}
			p.setDefinition("spans", column, ColumnDefinition{Type: "String", DefaultKind: exact.DefaultKind, DefaultExpression: exact.DefaultExpression})
			g.Check(context.Background())
			if g.Open() {
				t.Fatalf("spans.%s of another type must keep the gate closed", column)
			}
			p.setDefinition("spans", column, exact)
			g.Check(context.Background())
			if !g.Open() {
				state, reason := g.State()
				t.Fatalf("spans with the 028 %s must open the gate (state %s, %s)", column, state, reason)
			}
		})
		t.Run("cluster/"+column, func(t *testing.T) {
			p := newClusterDefinitionProber("ch-0", "ch-1")
			g, logs := newProberGate(t, p, "fi_cluster")
			p.setReplica("ch-1", func(cols map[string]ColumnDefinition) { delete(cols, column) })
			g.Check(context.Background())
			if g.Open() {
				t.Fatalf("a replica without spans.%s must keep the gate closed", column)
			}
			if state, reason := g.State(); state != GateClosed || reason != "schema_lagging_replicas:spans" {
				t.Fatalf("state %v reason %q", state, reason)
			}
			if !strings.Contains(logs.String(), `"event":"trajectory_schema_lagging_replicas"`) || !strings.Contains(logs.String(), `"columns":{"ch-1":["`+column+`"]}`) {
				t.Fatalf("lagging base column not logged: %s", logs.String())
			}
			p.setReplica("ch-1", func(cols map[string]ColumnDefinition) { cols[column] = exactSpansDefinitions()[column] })
			g.Check(context.Background())
			if !g.Open() {
				t.Fatalf("reopens once every replica has spans.%s: %s", column, logs.String())
			}
		})
	}
}

func TestGateWrongColumnTypeClosed(t *testing.T) {
	f := newGateFixture(t, true)
	f.prober.set(func(p *fakeProber) { p.columns["spans"]["payload_encoding"] = "String" })
	f.check(t)
	if f.gate.Open() {
		t.Fatal("a pointer column of another type must keep the gate closed")
	}
	// Spacing inside a type is not a mismatch.
	f.prober.set(func(p *fakeProber) {
		p.columns["spans"]["payload_encoding"] = "LowCardinality(String)"
		p.columns[ItemsTable]["persisted_at"] = "DateTime64(6,'UTC')"
	})
	f.check(t)
	if !f.gate.Open() {
		t.Fatal("whitespace inside a type must not close the gate")
	}
}

type probeResponseError struct{ error }

func (probeResponseError) ClickHouseStatus() (int, int) { return 503, 159 }

func TestGateProbeDiagnostics(t *testing.T) {
	const canary = "test-metadata-response-text"
	for _, state := range []string{"unknown", "open"} {
		t.Run(state, func(t *testing.T) {
			f := newGateFixture(t, true)
			if state == "open" {
				f.check(t)
			}
			f.prober.set(func(p *fakeProber) { p.err = probeResponseError{errors.New(canary)} })
			f.check(t)
			logs := f.logs.String()
			if strings.Contains(logs, canary) || !strings.Contains(logs, `"reason":"probe_failed"`) ||
				!strings.Contains(logs, `"status":503`) || !strings.Contains(logs, `"code":159`) {
				t.Fatal("expected numeric probe diagnostics without response text")
			}
		})
	}
}

// definitionProber is a fakeProber that also reports column defaults
// (DefinitionProber). Its definitions start exactly as 028 and 040 declare
// them.
type definitionProber struct {
	*fakeProber
	defs map[string]map[string]ColumnDefinition // guarded by fakeProber.mu
}

func exactSpansDefinitions() map[string]ColumnDefinition {
	out := map[string]ColumnDefinition{"span_id": {Type: "String"}, "input": {Type: "String"}}
	for _, c := range SpansGateColumns() {
		out[c.Name] = ColumnDefinition{Type: c.Type, DefaultKind: c.DefaultKind, DefaultExpression: c.DefaultExpression}
	}
	return out
}

func newDefinitionProber() *definitionProber {
	items := map[string]ColumnDefinition{}
	for _, c := range ItemsColumns {
		items[c.Name] = ColumnDefinition{Type: c.Type}
	}
	return &definitionProber{
		fakeProber: fullSchemaProber(),
		defs:       map[string]map[string]ColumnDefinition{"spans": exactSpansDefinitions(), ItemsTable: items},
	}
}

func (p *definitionProber) TableColumnDefinitions(_ context.Context, table string) (map[string]ColumnDefinition, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.calls++
	if p.err != nil {
		return nil, p.err
	}
	out := map[string]ColumnDefinition{}
	for k, v := range p.defs[table] {
		out[k] = v
	}
	return out, nil
}

func (p *definitionProber) setDefinition(table, column string, def ColumnDefinition) {
	p.set(func(*fakeProber) { p.defs[table][column] = def })
}

// clusterDefinitionProber is a definitionProber that also reads every replica
// of a cluster (ClusterProber).
type clusterDefinitionProber struct {
	*definitionProber
	replicas     map[string]map[string]ColumnDefinition // host -> spans columns; guarded by fakeProber.mu
	clusterCalls int
	lastCluster  string
	lastTable    string
}

func newClusterDefinitionProber(hosts ...string) *clusterDefinitionProber {
	p := &clusterDefinitionProber{definitionProber: newDefinitionProber(), replicas: map[string]map[string]ColumnDefinition{}}
	for _, h := range hosts {
		p.replicas[h] = exactSpansDefinitions()
	}
	return p
}

func (p *clusterDefinitionProber) ClusterTableColumnDefinitions(_ context.Context, cluster, table string) (map[string]map[string]ColumnDefinition, error) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.calls++
	p.clusterCalls++
	p.lastCluster, p.lastTable = cluster, table
	if p.err != nil {
		return nil, p.err
	}
	out := map[string]map[string]ColumnDefinition{}
	for host, cols := range p.replicas {
		copied := map[string]ColumnDefinition{}
		for k, v := range cols {
			copied[k] = v
		}
		out[host] = copied
	}
	return out, nil
}

func (p *clusterDefinitionProber) setReplica(host string, f func(cols map[string]ColumnDefinition)) {
	p.set(func(*fakeProber) {
		if p.replicas[host] == nil {
			p.replicas[host] = map[string]ColumnDefinition{}
		}
		f(p.replicas[host])
	})
}

// newProberGate is newGateFixture's gate (key present) over another prober,
// optionally with a cluster.
func newProberGate(t *testing.T, prober SchemaProber, cluster string) (*Gate, *syncBuffer) {
	t.Helper()
	mr := miniredis.RunT(t)
	rdb := redis.NewClient(&redis.Options{Addr: mr.Addr()})
	t.Cleanup(func() { rdb.Close() })
	if err := mr.Set(DefaultGateKey, "1"); err != nil {
		t.Fatal(err)
	}
	logs := &syncBuffer{}
	g := NewGate(GateConfig{
		Prober: prober, Redis: rdb, Now: newFakeClock().Now, Cluster: cluster,
		Log: slog.New(slog.NewJSONHandler(logs, &slog.HandlerOptions{Level: slog.LevelDebug})),
	})
	return g, logs
}

// TestGateComparesSpansDefaultsLikeTheReaders: with a prober that reports
// defaults, a spans pointer column of the 040 type but another default keeps
// the gate closed, as the backend's read-state probe treats it as not exact
// (it would serve the pointer rows' previews as content). Whitespace between
// tokens is not a difference; whitespace inside a literal is. trajectory_items
// defaults are not compared (the backend does not compare them either).
func TestGateComparesSpansDefaultsLikeTheReaders(t *testing.T) {
	p := newDefinitionProber()
	g, logs := newProberGate(t, p, "")
	g.Check(context.Background())
	if !g.Open() {
		state, reason := g.State()
		t.Fatalf("exact 040 definitions must open the gate (state %s, %s)", state, reason)
	}
	if strings.Contains(logs.String(), `"event":"trajectory_gate_defaults_unchecked"`) {
		t.Fatal("a prober that reports defaults must not log the types-only comparison")
	}
	for _, tc := range []struct {
		name   string
		column string
		def    ColumnDefinition
	}{
		{"other default value", "payload_encoding", ColumnDefinition{Type: "LowCardinality(String)", DefaultKind: "DEFAULT", DefaultExpression: "'items_v1'"}},
		{"materialized instead of default", "payload_encoding", ColumnDefinition{Type: "LowCardinality(String)", DefaultKind: "MATERIALIZED", DefaultExpression: "'inline'"}},
		{"no default", "item_scope_id", ColumnDefinition{Type: "String"}},
		{"whitespace inside a literal", "payload_envelope", ColumnDefinition{Type: "String", DefaultKind: "DEFAULT", DefaultExpression: "' '"}},
		{"other array default", "input_item_hashes", ColumnDefinition{Type: "Array(String)", DefaultKind: "DEFAULT", DefaultExpression: "['x']"}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := newDefinitionProber()
			g, logs := newProberGate(t, p, "")
			p.setDefinition("spans", tc.column, tc.def)
			g.Check(context.Background())
			if g.Open() {
				t.Fatalf("spans.%s declared %+v must keep the gate closed", tc.column, tc.def)
			}
			if _, reason := g.State(); reason != "schema_missing:spans" {
				t.Fatalf("reason %q, want schema_missing:spans", reason)
			}
			if !strings.Contains(logs.String(), `"event":"trajectory_schema_missing"`) || !strings.Contains(logs.String(), tc.column+": default got") {
				t.Fatalf("drifted default not logged: %s", logs.String())
			}
		})
	}
	// Whitespace between tokens and drifted trajectory_items defaults open.
	p.setDefinition("spans", "input_item_hashes", ColumnDefinition{Type: "Array(String)", DefaultKind: "DEFAULT", DefaultExpression: " [ ] "})
	p.setDefinition(ItemsTable, "persisted_at", ColumnDefinition{Type: "DateTime64(6, 'UTC')", DefaultKind: "DEFAULT", DefaultExpression: "now()"})
	g.Check(context.Background())
	if !g.Open() {
		state, reason := g.State()
		t.Fatalf("token spacing or an items default must not close the gate (state %s, %s)", state, reason)
	}
}

// TestGateTypesOnlyProberLogsOnce: a prober that reports types only keeps the
// type comparison and says once that the defaults are not compared.
func TestGateTypesOnlyProberLogsOnce(t *testing.T) {
	f := newGateFixture(t, true)
	f.check(t)
	f.check(t)
	if !f.gate.Open() {
		t.Fatal("a types-only prober with the 040 types must open the gate")
	}
	if n := strings.Count(f.logs.String(), `"event":"trajectory_gate_defaults_unchecked"`); n != 1 {
		t.Fatalf("types-only comparison logged %d times, want once", n)
	}
}

// TestGateClusterChecksSpansOnEveryReplica: with a cluster configured, a
// replica whose spans pointer columns are missing or not exact keeps the gate
// closed, though the writer's own endpoint has them all: a reader on that
// replica would serve the pointer rows' previews as content.
func TestGateClusterChecksSpansOnEveryReplica(t *testing.T) {
	p := newClusterDefinitionProber("ch-0", "ch-1", "ch-2")
	g, logs := newProberGate(t, p, "fi_cluster")
	g.Check(context.Background())
	if !g.Open() {
		state, reason := g.State()
		t.Fatalf("every replica exact must open the gate (state %s, %s)", state, reason)
	}
	p.mu.Lock()
	cluster, table := p.lastCluster, p.lastTable
	p.mu.Unlock()
	if cluster != "fi_cluster" || table != "spans" {
		t.Fatalf("cluster probe read %q/%q, want fi_cluster/spans", cluster, table)
	}
	for _, tc := range []struct {
		name  string
		apply func(cols map[string]ColumnDefinition)
	}{
		{"missing column", func(cols map[string]ColumnDefinition) { delete(cols, "payload_envelope") }},
		{"other type", func(cols map[string]ColumnDefinition) { cols["item_scope_id"] = ColumnDefinition{Type: "LowCardinality(String)", DefaultKind: "DEFAULT", DefaultExpression: "''"} }},
		{"other default", func(cols map[string]ColumnDefinition) { cols["payload_encoding"] = ColumnDefinition{Type: "LowCardinality(String)"} }},
		{"no spans table", func(cols map[string]ColumnDefinition) {
			for k := range cols {
				delete(cols, k)
			}
		}},
	} {
		t.Run(tc.name, func(t *testing.T) {
			p := newClusterDefinitionProber("ch-0", "ch-1", "ch-2")
			g, logs := newProberGate(t, p, "fi_cluster")
			p.setReplica("ch-1", tc.apply)
			g.Check(context.Background())
			if g.Open() {
				t.Fatal("a lagging replica must keep the gate closed")
			}
			if state, reason := g.State(); state != GateClosed || reason != "schema_lagging_replicas:spans" {
				t.Fatalf("state %v reason %q", state, reason)
			}
			if !strings.Contains(logs.String(), `"event":"trajectory_schema_lagging_replicas"`) || !strings.Contains(logs.String(), "ch-1") {
				t.Fatalf("lagging replica not logged: %s", logs.String())
			}
			if strings.Contains(logs.String(), `"ch-0"`) || strings.Contains(logs.String(), `"ch-2"`) {
				t.Fatalf("exact replicas logged as lagging: %s", logs.String())
			}
		})
	}
	// A replica catching up reopens the gate.
	p.setReplica("ch-2", func(cols map[string]ColumnDefinition) { delete(cols, "tool_def_hashes") })
	g.Check(context.Background())
	if g.Open() {
		t.Fatal("a lagging replica must close an open gate")
	}
	p.setReplica("ch-2", func(cols map[string]ColumnDefinition) {
		for k, v := range exactSpansDefinitions() {
			cols[k] = v
		}
	})
	g.Check(context.Background())
	if !g.Open() {
		t.Fatalf("reopens once every replica is exact: %s", logs.String())
	}
}

// TestGateClusterWithoutRepliesOrSupportStaysClosed: a cluster that reports
// no replica is a failed check (the gate never opens on it), and a cluster
// configured with a prober that cannot read every replica keeps the gate
// closed.
func TestGateClusterWithoutRepliesOrSupportStaysClosed(t *testing.T) {
	empty := newClusterDefinitionProber()
	g, logs := newProberGate(t, empty, "fi_cluster")
	g.Check(context.Background())
	if g.Open() {
		t.Fatal("a cluster without replicas must not open the gate")
	}
	if state, _ := g.State(); state != GateUnknown {
		t.Fatalf("a cluster without replicas is a failed check: state %s, want unknown", state)
	}
	// A failed check is logged without its error text (database errors can
	// carry request text): the event and the unknown state are what show.
	if !strings.Contains(logs.String(), `"event":"trajectory_dedup_gate_check_failed"`) ||
		strings.Contains(logs.String(), "reported no replicas") {
		t.Fatalf("empty cluster not logged as a failed check without its error text: %s", logs.String())
	}
	for name, prober := range map[string]SchemaProber{"types only": fullSchemaProber(), "definitions only": newDefinitionProber()} {
		t.Run(name, func(t *testing.T) {
			g, logs := newProberGate(t, prober, "fi_cluster")
			g.Check(context.Background())
			if g.Open() {
				t.Fatal("a cluster the prober cannot read must keep the gate closed")
			}
			if state, reason := g.State(); state != GateClosed || reason != "cluster_probe_unsupported" {
				t.Fatalf("state %v reason %q", state, reason)
			}
			if !strings.Contains(logs.String(), `"event":"trajectory_cluster_probe_unsupported"`) {
				t.Fatalf("unsupported cluster probe not logged: %s", logs.String())
			}
		})
	}
}

// TestGateWithoutClusterSkipsReplicaProbe: with no cluster configured the gate
// reads no replica (as the backend without FI_TRAJECTORY_READ_PROBE_CLUSTER).
func TestGateWithoutClusterSkipsReplicaProbe(t *testing.T) {
	p := newClusterDefinitionProber("ch-0", "ch-1")
	p.setReplica("ch-1", func(cols map[string]ColumnDefinition) { delete(cols, "payload_envelope") })
	g, _ := newProberGate(t, p, "")
	g.Check(context.Background())
	if !g.Open() {
		state, reason := g.State()
		t.Fatalf("no cluster configured: the writer's endpoint decides (state %s, %s)", state, reason)
	}
	p.mu.Lock()
	calls := p.clusterCalls
	p.mu.Unlock()
	if calls != 0 {
		t.Fatalf("no cluster configured: %d replica probes, want 0", calls)
	}
}

func TestGateProbeErrorKeepsLastThenCloses(t *testing.T) {
	f := newGateFixture(t, true)
	// Failing before any success: stays unknown (closed).
	f.prober.set(func(p *fakeProber) { p.err = errors.New("clickhouse down") })
	f.check(t)
	if f.gate.Open() {
		t.Fatal("no successful check yet: closed")
	}
	f.prober.set(func(p *fakeProber) { p.err = nil })
	f.check(t)
	if !f.gate.Open() {
		t.Fatal("must open once a check succeeds")
	}
	f.prober.set(func(p *fakeProber) { p.err = errors.New("clickhouse down") })
	f.clock.Advance(DefaultGateInterval)
	f.check(t)
	if !f.gate.Open() {
		t.Fatal("one failed check keeps the last state")
	}
	f.clock.Advance(DefaultGateInterval)
	f.check(t)
	if !f.gate.Open() {
		t.Fatal("failures for up to two intervals keep the last state")
	}
	f.clock.Advance(DefaultGateInterval)
	f.check(t)
	if f.gate.Open() {
		t.Fatal("failures for more than two intervals must close the gate")
	}
	// Redis unreachable counts the same.
	f.prober.set(func(p *fakeProber) { p.err = nil })
	f.check(t)
	if !f.gate.Open() {
		t.Fatal("recovers")
	}
	f.mr.SetError("redis down")
	f.clock.Advance(3 * DefaultGateInterval)
	f.check(t)
	if f.gate.Open() {
		t.Fatal("Redis unreachable for more than two intervals must close the gate")
	}
}

func TestGateRedisKeyDeletedClosesWithinInterval(t *testing.T) {
	f := newGateFixture(t, true)
	f.gate.cfg.Interval = 20 * time.Millisecond
	f.gate.cfg.UnknownInterval = 10 * time.Millisecond
	ctx, cancel := context.WithCancel(context.Background())
	done := make(chan struct{})
	go func() { defer close(done); f.gate.Run(ctx) }()
	defer func() { cancel(); <-done }()
	waitFor := func(want bool) {
		t.Helper()
		deadline := time.Now().Add(5 * time.Second)
		for f.gate.Open() != want {
			if time.Now().After(deadline) {
				t.Fatalf("gate open=%v not reached within the interval", want)
			}
			time.Sleep(5 * time.Millisecond)
		}
	}
	waitFor(true)
	f.mr.Del(DefaultGateKey)
	waitFor(false)
	if _, reason := f.gate.State(); reason != "gate_key_absent" {
		t.Fatalf("reason %q, want gate_key_absent", reason)
	}
	// The key coming back reopens it.
	if err := f.mr.Set(DefaultGateKey, "1"); err != nil {
		t.Fatal(err)
	}
	waitFor(true)
}

func TestGateKeyAbsentSkipsClickHouse(t *testing.T) {
	f := newGateFixture(t, false)
	f.check(t)
	if f.gate.Open() {
		t.Fatal("without the operator key the gate stays closed")
	}
	if n := f.prober.callCount(); n != 0 {
		t.Fatalf("without the key no ClickHouse metadata may be read, got %d calls", n)
	}
	g := NewGate(GateConfig{Prober: fullSchemaProber(), Log: slog.New(slog.NewTextHandler(io.Discard, nil))})
	g.Check(context.Background())
	if g.Open() {
		t.Fatal("no Redis: the gate stays closed")
	}
}

func TestSchemaGateRejectsDistributed(t *testing.T) {
	for _, table := range []string{"spans", ItemsTable} {
		f := newGateFixture(t, true)
		f.prober.set(func(p *fakeProber) { p.topo[table] = TableTopology{Exists: true, Engine: "Distributed"} })
		f.check(t)
		if f.gate.Open() {
			t.Fatalf("a Distributed %s must keep the gate closed", table)
		}
	}
}

// TestGateClosedWhileAReplicaIsInactive: with a trajectory_items replica down
// (or a dead one never dropped from Keeper) the every-replica quorum makes
// each items insert fail, so the gate stays closed until all are active.
func TestGateClosedWhileAReplicaIsInactive(t *testing.T) {
	f := newGateFixture(t, true)
	f.prober.set(func(p *fakeProber) {
		p.topo[ItemsTable] = TableTopology{Exists: true, Engine: "ReplicatedReplacingMergeTree", TotalReplicas: 3, ActiveReplicas: 2}
	})
	f.check(t)
	if f.gate.Open() {
		t.Fatal("an inactive trajectory_items replica must keep the gate closed")
	}
	if state, reason := f.gate.State(); state != GateClosed || reason != "replicas_inactive:"+ItemsTable {
		t.Fatalf("state %v reason %q", state, reason)
	}
	if !strings.Contains(f.logs.String(), `"event":"trajectory_replicas_inactive"`) {
		t.Fatal("inactive replicas not logged")
	}
	f.prober.set(func(p *fakeProber) {
		p.topo[ItemsTable] = TableTopology{Exists: true, Engine: "ReplicatedReplacingMergeTree", TotalReplicas: 3, ActiveReplicas: 3}
	})
	f.check(t)
	if !f.gate.Open() {
		t.Fatal("reopens once every replica is active")
	}
	if got := f.gate.ItemsInsertSettings().Get("insert_quorum"); got != "3" {
		t.Fatalf("insert_quorum %q, want 3", got)
	}
}

func TestGateBreakerAndSchemaErrorHold(t *testing.T) {
	f := newGateFixture(t, true)
	f.check(t)
	f.gate.ReportItemsFailure(errors.New("items insert failed"))
	if f.gate.Open() {
		t.Fatal("an items failure must close the gate")
	}
	if !strings.Contains(f.logs.String(), `"event":"trajectory_breaker_open"`) {
		t.Fatal("breaker not logged")
	}
	f.clock.Advance(DefaultBreakerHold - time.Second)
	if f.gate.Open() {
		t.Fatal("closed for the whole breaker hold")
	}
	f.clock.Advance(2 * time.Second)
	if !f.gate.Open() {
		t.Fatal("reopens after the breaker hold")
	}
	f.gate.ReportSpansSchemaError(errors.New("unknown field"))
	f.check(t) // the probe still sees every column
	if f.gate.Open() {
		t.Fatal("a spans schema error holds the gate closed even when the probe passes")
	}
	f.clock.Advance(DefaultSchemaErrorHold + time.Second)
	if !f.gate.Open() {
		t.Fatal("reopens after the schema error hold")
	}
}

func TestInsertQuorumByTopology(t *testing.T) {
	for _, tc := range []struct {
		topo   TableTopology
		want   string
		wantOK bool
	}{
		{TableTopology{Exists: true, Engine: "ReplacingMergeTree"}, "auto", true},
		{TableTopology{Exists: true, Engine: "ReplicatedReplacingMergeTree", TotalReplicas: 1, ActiveReplicas: 1}, "1", true},
		{TableTopology{Exists: true, Engine: "ReplicatedReplacingMergeTree", TotalReplicas: 2, ActiveReplicas: 2}, "2", true},
		// A replica that is down still counts toward the quorum (a single
		// copy is never acknowledged); the gate itself stays closed while
		// one is inactive (TestGateClosedWhileAReplicaIsInactive).
		{TableTopology{Exists: true, Engine: "ReplicatedReplacingMergeTree", TotalReplicas: 3, ActiveReplicas: 2}, "3", true},
		{TableTopology{Exists: true, Engine: "ReplicatedReplacingMergeTree"}, "", false},
		{TableTopology{Exists: true, Engine: "Distributed"}, "", false},
		{TableTopology{Exists: true, Engine: "Memory"}, "", false},
		{TableTopology{}, "", false},
	} {
		got, ok := tc.topo.InsertQuorum()
		if got != tc.want || ok != tc.wantOK {
			t.Fatalf("%+v: quorum %q ok=%v, want %q ok=%v", tc.topo, got, ok, tc.want, tc.wantOK)
		}
	}
	s := ItemsInsertSettingsFor("2", DefaultItemsInsertTimeout)
	if s.Get("insert_quorum") != "2" || s.Get("insert_quorum_timeout") != "4000" || s.Get("distributed_foreground_insert") != "1" {
		t.Fatalf("settings: %v", s)
	}
	if got := ItemsInsertSettingsFor("auto", time.Second).Get("insert_quorum_timeout"); got != "1000" {
		t.Fatalf("quorum timeout floor: %s", got)
	}
}

func TestFixedGate(t *testing.T) {
	if !FixedGate(true).Open() || FixedGate(false).Open() {
		t.Fatal("FixedGate")
	}
}
