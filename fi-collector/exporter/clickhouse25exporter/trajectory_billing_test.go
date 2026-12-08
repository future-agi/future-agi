package clickhouse25exporter

import (
	"context"
	"strings"
	"testing"
	"time"

	"github.com/future-agi/future-agi/fi-collector/pkg/trajectory"
	"go.opentelemetry.io/collector/pdata/pcommon"
	"go.opentelemetry.io/collector/pdata/ptrace"
	"go.opentelemetry.io/collector/pdata/ptrace/ptraceotlp"
)

func billingTurnAttrs(t *testing.T) (in, out string, attrs map[string]string) {
	t.Helper()
	in = messagesJSON(t,
		map[string]any{"role": "system", "content": "Rules " + strings.Repeat("r", 3000)},
		map[string]any{"role": "user", "content": "Question " + strings.Repeat("q", 2000)})
	out = choicesJSON(t, "Answer "+strings.Repeat("a", 500))
	return in, out, map[string]string{"input.value": in, "output.value": out}
}

func convertBilling(t *testing.T, td ptrace.Traces, seen *trajectory.SeenStore, key string) ConvertResult {
	t.Helper()
	res, err := ConvertWithOptions(context.Background(), td, nil, ConvertOptions{
		Trajectory: trajectory.Config{Mode: trajectory.ModeOn}.Normalize(),
		Seen:       seen, Gate: trajectory.FixedGate(true), BillingKey: key,
	})
	if err != nil {
		t.Fatal(err)
	}
	if !res.Usage.DedupApplied {
		t.Fatal("fixture: dedup must apply")
	}
	return res
}

func rawSize(t *testing.T, td ptrace.Traces) int64 {
	t.Helper()
	wire, err := ptraceotlp.NewExportRequestFromTraces(td).MarshalProto()
	if err != nil {
		t.Fatal(err)
	}
	return int64(len(wire))
}

// TestConvertRootSpanCuratedCopyNotCredited: a root span's full input and
// output are also written to the curated traces table, so removing its
// attributes_extra copy saves nothing on net: it earns no credit, and the
// copy raises the floor. The same span with a parent is credited.
func TestConvertRootSpanCuratedCopyNotCredited(t *testing.T) {
	in, out, attrs := billingTurnAttrs(t)
	root := attrsTrace(t, attrs, nil)
	root.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).SetParentSpanID(pcommon.NewSpanIDEmpty())
	res := convertBilling(t, root, nil, "")
	if traces := res.Identities.Traces(); len(traces) != 1 || traces[0].Input != in || traces[0].Output != out {
		t.Fatal("fixture: the root's full input/output must be in the curated traces row")
	}
	u := res.Usage
	if u.OrigExtractedBytes != 0 {
		t.Fatalf("root span credited %d B although its content is stored in traces", u.OrigExtractedBytes)
	}
	if u.PromotedCopyBytes != int64(len(in)+len(out)) || u.CuratedCopyBytes != int64(len(in)+len(out)) {
		t.Fatalf("promoted=%d curated=%d, want %d", u.PromotedCopyBytes, u.CuratedCopyBytes, len(in)+len(out))
	}
	u.RawBytes = rawSize(t, root)
	if u.StoredTotalBytes() != u.RawBytes {
		t.Fatalf("root span billed %d, want raw %d", u.StoredTotalBytes(), u.RawBytes)
	}

	child := convertBilling(t, attrsTrace(t, attrs, nil), nil, "").Usage
	if child.OrigExtractedBytes != int64(len(in)+len(out)) || child.CuratedCopyBytes != 0 {
		t.Fatalf("child span: credit %d curated %d, want %d / 0", child.OrigExtractedBytes, child.CuratedCopyBytes, len(in)+len(out))
	}
}

// TestConvertItemRowMetadataCounted: every New item is billed its content
// plus its row metadata.
func TestConvertItemRowMetadataCounted(t *testing.T) {
	_, _, attrs := billingTurnAttrs(t)
	res := convertBilling(t, attrsTrace(t, attrs, nil), trajectory.NewSeenStore(nil, 100, time.Hour, time.Hour), "k")
	items := res.Trajectory.Items()
	if len(items) < 3 {
		t.Fatalf("fixture: %d items", len(items))
	}
	var content, meta int64
	for _, it := range items {
		content += int64(len(it.Content))
		meta += trajectory.ItemRowMetaBytes(it)
	}
	u := res.Usage
	if u.NewItems != len(items) || u.NewItemBytes != content || u.ItemMetaBytes != meta {
		t.Fatalf("new=%d bytes=%d meta=%d, want %d/%d/%d", u.NewItems, u.NewItemBytes, u.ItemMetaBytes, len(items), content, meta)
	}
	if u.BilledItemBytes() != content+meta {
		t.Fatalf("billed items %d, want %d", u.BilledItemBytes(), content+meta)
	}
}

// TestConvertRepollSameKeyBillsSelfReused: items committed by the same
// billing key (an identical re-poll) are billed as if new, so the re-poll
// bills what the first poll did; another key gets them as credit.
func TestConvertRepollSameKeyBillsSelfReused(t *testing.T) {
	_, _, attrs := billingTurnAttrs(t)
	seen := trajectory.NewSeenStore(nil, 100, time.Hour, time.Hour)
	td := attrsTrace(t, attrs, nil)
	raw := rawSize(t, td)
	first := convertBilling(t, td, seen, "trace-a")
	seen.MarkCommittedAt(context.Background(), first.Trajectory.Items(), time.Time{})
	repoll := convertBilling(t, attrsTrace(t, attrs, nil), seen, "trace-a")
	other := convertBilling(t, attrsTrace(t, attrs, nil), seen, "trace-b")
	f, r, o := first.Usage, repoll.Usage, other.Usage
	f.RawBytes, r.RawBytes, o.RawBytes = raw, raw, raw
	if r.SelfReusedItems != f.NewItems || r.NewItems != 0 || r.SelfReusedBytes != f.NewItemBytes || r.ItemMetaBytes != f.ItemMetaBytes {
		t.Fatalf("re-poll classes %+v, want every item reuse_self", r)
	}
	if r.StoredTotalBytes() != f.StoredTotalBytes() {
		t.Fatalf("re-poll billed %d, first poll %d", r.StoredTotalBytes(), f.StoredTotalBytes())
	}
	if o.SelfReusedItems != 0 || o.StoredTotalBytes() >= f.StoredTotalBytes() {
		t.Fatalf("another key must be credited: %+v billed %d vs %d", o, o.StoredTotalBytes(), f.StoredTotalBytes())
	}
	if len(repoll.Trajectory.Items()) != 0 {
		t.Fatal("a re-poll must not write its items again")
	}
}

// TestRefreshItemsNotBilledAsNew: an item last stored two generations ago is
// written again as a fresh copy (Refresh) and credited, not billed as New;
// the bill stays within raw.
func TestRefreshItemsNotBilledAsNew(t *testing.T) {
	_, _, attrs := billingTurnAttrs(t)
	now := time.Date(2026, 11, 28, 12, 0, 0, 0, time.UTC)
	clock := func() time.Time { return now }
	seen := trajectory.NewSeenStoreWithOptions(nil, trajectory.SeenOptions{LRUSize: 100, MaxReuseAge: 2 * time.Hour, Now: clock})
	first := convertBilling(t, attrsTrace(t, attrs, nil), seen, "trace-a")
	seen.MarkCommittedAt(context.Background(), first.Trajectory.Items(), now)
	now = now.Add(2 * time.Hour) // two 1h generations later
	td := attrsTrace(t, attrs, nil)
	res := convertBilling(t, td, seen, "trace-b")
	u := res.Usage
	u.RawBytes = rawSize(t, td)
	if u.RefreshItems != first.Usage.NewItems || u.NewItems != 0 || u.NewItemBytes != 0 || u.ItemMetaBytes != 0 {
		t.Fatalf("refresh classes %+v, want every item refreshed and none new", u)
	}
	if got := len(res.Trajectory.Items()); got != u.RefreshItems {
		t.Fatalf("refresh writes %d items, want %d fresh copies", got, u.RefreshItems)
	}
	for _, it := range res.Trajectory.Items() {
		if !it.Commit.Refresh {
			t.Fatal("a refreshed item must be committed with the refresh mark")
		}
	}
	if s := u.StoredTotalBytes(); s > u.RawBytes || s < 1 {
		t.Fatalf("billed %d outside [1, raw %d]", s, u.RawBytes)
	}
}

// TestConvertMapSideCreditCappedAtOTLPSize: a map-valued input.value is
// stored as its JSON encoding, which can be longer than the attribute's OTLP
// encoding (escaped quotes here). The credit is never more than what raw
// carried for it.
func TestConvertMapSideCreditCappedAtOTLPSize(t *testing.T) {
	quoted := strings.Repeat(`say "hi" `, 300)
	input := map[string]any{"model": "gpt-4o", "messages": []any{
		map[string]any{"role": "system", "content": quoted},
		map[string]any{"role": "user", "content": "Question " + strings.Repeat("q", 400)},
	}}
	td := attrsTrace(t, nil, map[string]map[string]any{"input.value": input})
	v, ok := td.ResourceSpans().At(0).ScopeSpans().At(0).Spans().At(0).Attributes().Get("input.value")
	if !ok {
		t.Fatal("fixture: no input.value")
	}
	proto := attrProtoBytes("input.value", v)
	res, dev := convertOnAndOff(t, td)
	devIn, _ := dev["input"].(string)
	if res.Rows[0]["payload_encoding"] != trajectory.EncodingItemsV1 {
		t.Fatal("fixture: the map-valued input must be extracted")
	}
	if proto >= int64(len(devIn)) {
		t.Fatalf("fixture: OTLP size %d must be below the JSON column %d", proto, len(devIn))
	}
	if res.Usage.OrigExtractedBytes != proto {
		t.Fatalf("credit %d, want the attribute's OTLP size %d (JSON column %d)", res.Usage.OrigExtractedBytes, proto, len(devIn))
	}
}

// TestConvertReportsProjectIDs: the report lists the request's projects, so
// usage rows can be checked against the canary list.
func TestConvertReportsProjectIDs(t *testing.T) {
	_, _, attrs := billingTurnAttrs(t)
	res := convertBilling(t, attrsTrace(t, attrs, nil), nil, "")
	if got := res.Usage.ProjectIDs; len(got) != 1 || got[0] != attrsTestPID {
		t.Fatalf("project ids %v", got)
	}
}

// TestCanaryOnlyCreditsCanaryProjects: with canary mode, a request of a
// project outside the canary list is not deduplicated, so it carries no
// credit and is billed on dev's path.
func TestCanaryOnlyCreditsCanaryProjects(t *testing.T) {
	_, _, attrs := billingTurnAttrs(t)
	cfg := trajectory.Config{Mode: trajectory.ModeCanary, CanaryProjectList: []string{"22222222-2222-4222-8222-222222222222"}}.Normalize()
	res, err := ConvertWithOptions(context.Background(), attrsTrace(t, attrs, nil), nil, ConvertOptions{Trajectory: cfg, Gate: trajectory.FixedGate(true)})
	if err != nil {
		t.Fatal(err)
	}
	if res.Usage.DedupApplied || res.Usage.OrigExtractedBytes != 0 || res.Trajectory != nil {
		t.Fatalf("non-canary project deduplicated: %+v", res.Usage)
	}
}
