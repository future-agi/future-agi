package trajectory

import (
	"math/rand"
	"strconv"
	"strings"
	"testing"
	"time"
)

// TestUsageReportBoundsProperty checks, over 200k seeded random reports, the
// properties the bill must have whatever the inputs:
//   - never above raw, and exactly raw when dedup did not apply;
//   - never below the floor: the kept pointer overhead, the billed item
//     content and row metadata, and the curated root copy (capped at raw);
//   - never credits more than the removed attribute copies
//     (stored >= raw - OrigExtractedBytes): every other raw byte stays billed;
//   - the credit is exactly OrigExtracted - (kept + billed items) whenever
//     that is inside those bounds (an independent recomputation).
func TestUsageReportBoundsProperty(t *testing.T) {
	rng := rand.New(rand.NewSource(20261128))
	for i := 0; i < 200_000; i++ {
		raw := rng.Int63n(1 << 20)
		r := UsageReport{
			RawBytes:              raw,
			OrigExtractedBytes:    rng.Int63n(raw + 1),
			KeptSpanOverheadBytes: rng.Int63n(4096),
			NewItemBytes:          rng.Int63n(raw/2 + 1),
			SelfReusedBytes:       rng.Int63n(raw/4 + 1),
			ItemMetaBytes:         rng.Int63n(2048),
			CuratedCopyBytes:      rng.Int63n(raw/2 + 1),
			ReusedItemBytes:       rng.Int63n(raw + 1),
			RefreshItemBytes:      rng.Int63n(raw + 1),
			DedupApplied:          rng.Intn(5) != 0,
		}
		stored := r.StoredTotalBytes()
		if raw > 0 && (stored > raw || stored < 1) {
			t.Fatalf("%+v: stored %d outside [1, raw]", r, stored)
		}
		if !r.DedupApplied && stored != raw {
			t.Fatalf("%+v: no dedup must bill raw, got %d", r, stored)
		}
		floor := min(raw, max(1, r.KeptSpanOverheadBytes+r.NewItemBytes+r.SelfReusedBytes+r.ItemMetaBytes+r.CuratedCopyBytes))
		if raw > 0 && stored < floor {
			t.Fatalf("%+v: stored %d below floor %d", r, stored, floor)
		}
		if stored < raw-r.OrigExtractedBytes {
			t.Fatalf("%+v: credited %d, more than the %d removed bytes", r, raw-stored, r.OrigExtractedBytes)
		}
		if r.DedupApplied && raw > 0 {
			want := r.OrigExtractedBytes - (r.KeptSpanOverheadBytes + r.NewItemBytes + r.SelfReusedBytes + r.ItemMetaBytes)
			if want > 0 && want <= raw-floor && raw-stored != want {
				t.Fatalf("%+v: credit %d, want %d", r, raw-stored, want)
			}
		}
		// Credited classes never change the bill.
		credited := r
		credited.ReusedItemBytes, credited.RefreshItemBytes = 0, 0
		if credited.StoredTotalBytes() != stored {
			t.Fatalf("%+v: reuse/refresh bytes changed the bill", r)
		}
	}
}

// TestSelfReusedAndMetadataBilledLikeNew: a re-poll's ReuseSelf content and
// every billed item's row metadata are billed exactly like New content.
func TestSelfReusedAndMetadataBilledLikeNew(t *testing.T) {
	base := UsageReport{RawBytes: 50_000, OrigExtractedBytes: 40_000, KeptSpanOverheadBytes: 1_000, DedupApplied: true}
	asNew := base
	asNew.NewItemBytes = 6_000
	asSelf := base
	asSelf.SelfReusedBytes = 6_000
	if asNew.StoredTotalBytes() != asSelf.StoredTotalBytes() {
		t.Fatalf("new %d vs reuse_self %d", asNew.StoredTotalBytes(), asSelf.StoredTotalBytes())
	}
	withMeta := asNew
	withMeta.ItemMetaBytes = 300
	if withMeta.StoredTotalBytes() != asNew.StoredTotalBytes()+300 {
		t.Fatalf("row metadata not billed: %d vs %d", withMeta.StoredTotalBytes(), asNew.StoredTotalBytes())
	}
	if want := int64(50_000 - (40_000 - 1_000 - 6_000)); asNew.StoredTotalBytes() != want {
		t.Fatalf("billed %d, want %d", asNew.StoredTotalBytes(), want)
	}
}

// TestCuratedCopyRaisesFloor: the curated root copy is never credited away.
func TestCuratedCopyRaisesFloor(t *testing.T) {
	r := UsageReport{RawBytes: 10_000, OrigExtractedBytes: 9_900, KeptSpanOverheadBytes: 100, DedupApplied: true}
	if got := r.StoredTotalBytes(); got != 200 {
		t.Fatalf("without a curated copy billed %d, want 200", got)
	}
	r.CuratedCopyBytes = 3_000
	if got := r.StoredTotalBytes(); got != 3_100 {
		t.Fatalf("with a 3,000 B curated copy billed %d, want the floor 3,100", got)
	}
}

// TestWithoutCreditBillsRaw: a fallback or unknown-mode report bills raw.
func TestWithoutCreditBillsRaw(t *testing.T) {
	r := UsageReport{RawBytes: 9_000, OrigExtractedBytes: 8_000, KeptSpanOverheadBytes: 100, NewItemBytes: 10, ProjectIDs: []string{"p"}, DedupApplied: true}
	w := r.WithoutCredit()
	if w.StoredTotalBytes() != 9_000 || w.DedupSavedBytes() != 0 || len(w.ProjectIDs) != 1 {
		t.Fatalf("WithoutCredit = %+v", w)
	}
}

// TestItemRowMetaBytes pins the billed row metadata of one item:
// len(scope_id) + 32 (hash) + len(item_type) + len(role) + 24 (project UUID
// and persisted_at).
func TestItemRowMetaBytes(t *testing.T) {
	it := Item{ProjectID: "p", ScopeID: strings.Repeat("s", 40), ItemHash: strings.Repeat("h", 32), ItemType: "message", Role: "user", Content: "x"}
	if got, want := ItemRowMetaBytes(it), int64(40+32+7+4+24); got != want {
		t.Fatalf("ItemRowMetaBytes = %d, want %d", got, want)
	}
}

// TestBilledClaimKeysCoverMaxReuseAge: a claim made at t is read back for at
// least SeenMaxReuseAge, and its key expires after that.
func TestBilledClaimKeysCoverMaxReuseAge(t *testing.T) {
	t0 := time.Date(2026, 11, 28, 23, 59, 0, 0, time.UTC)
	w0, _, exp := BilledClaimKeys(t0)
	if !exp.After(t0.Add(SeenMaxReuseAge)) {
		t.Fatalf("claim key expires %s, before t0 + max reuse age", exp)
	}
	for _, d := range []time.Duration{0, time.Hour, 24 * time.Hour, SeenMaxReuseAge - time.Minute} {
		w, reads, _ := BilledClaimKeys(t0.Add(d))
		found := w == w0
		for _, k := range reads {
			found = found || k == w0
		}
		if !found {
			t.Fatalf("a claim made at t0 is not read at t0+%s (write %s, reads %v)", d, w, reads)
		}
	}
	g, _ := strconv.ParseInt(strings.TrimPrefix(w0, billedKeyPrefix), 10, 64)
	if g != t0.Unix()/86400 {
		t.Fatalf("claim generation %d", g)
	}
}

// TestCheckWithinRequestDuplicates: without a seen store, a repeat within the
// request is a credited duplicate, and CommitItems carries the committer.
func TestCheckWithinRequestDuplicates(t *testing.T) {
	a := Item{ProjectID: "p", ScopeID: "s", ItemHash: strings.Repeat("a", 32), Content: "A"}
	b := Item{ProjectID: "p", ScopeID: "s", ItemHash: strings.Repeat("b", 32), Content: "B"}
	c := CheckWithinRequest([]Item{a, b, a}, "tok")
	if c.Count(SeenNew) != 2 || c.Count(SeenDuplicate) != 1 {
		t.Fatalf("classes new=%d dup=%d", c.Count(SeenNew), c.Count(SeenDuplicate))
	}
	items := c.CommitItems()
	if len(items) != 2 || items[0].Commit.Committer != "tok" {
		t.Fatalf("commit items %+v", items)
	}
}
