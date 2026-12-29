package trajectory

import (
	"context"
	"strings"
	"testing"
	"time"
)

func TestSeenKeyAndExtractSpanRequireCanonicalUUID(t *testing.T) {
	const (
		upper = "11111111-1111-4111-8111-1111111111AA"
		lower = "11111111-1111-4111-8111-1111111111aa"
	)

	invalid := []string{
		"",
		"not-a-uuid",
		"11111111111141118111111111111111",
		lower + ":injected",
		"{" + lower + "}",
		"11111111-1111-4111-8111-11111111111g",
	}

	payload := `[{"role":"user","content":"hello world"}]`
	for _, bad := range invalid {
		if got := SeenKey(bad, "ep1", "sess-1", 42); got != "" {
			t.Errorf("SeenKey(%q) = %q, want empty", bad, got)
		}
		if ext := ExtractSpan(bad, "sess-1", "trace-1", payload, "", DefaultPreviewMaxBytes); ext.Applied {
			t.Errorf("ExtractSpan(%q) applied=true, want false", bad)
		}
	}

	if got, want := SeenKey(upper, "ep1", "sess-1", 42), SeenKey(lower, "ep1", "sess-1", 42); got != want || !strings.Contains(got, lower) {
		t.Fatalf("SeenKey uppercase normalization: got=%q want=%q", got, want)
	}

	ext := ExtractSpan(" "+upper+" ", "sess-1", "trace-1", payload, "", DefaultPreviewMaxBytes)
	if !ext.Applied || len(ext.Items) == 0 {
		t.Fatalf("ExtractSpan(%q) did not apply", upper)
	}
	for _, it := range ext.Items {
		if it.ProjectID != lower {
			t.Errorf("item ProjectID = %q, want canonical %q", it.ProjectID, lower)
		}
	}

	store := NewSeenStore(nil, 100, time.Hour, 24*time.Hour)
	ctx := context.Background()
	badItem := Item{ProjectID: "p1:injected", ScopeID: "sess-1", ItemHash: strings.Repeat("a", 32), Content: "x"}
	store.Commit(ctx, []Item{badItem}, SeenStamp{Committer: SeenCommitterToken("k1")})
	res := store.Check(ctx, []Item{badItem}, SeenCommitterToken("k2"))
	if len(res.Decisions) != 1 || res.Decisions[0].Class != SeenNew || !res.Decisions[0].Write {
		t.Fatalf("non-UUID item was cached/reused: %+v", res.Decisions)
	}

	upperItem := Item{ProjectID: upper, ScopeID: "sess-1", ItemHash: strings.Repeat("b", 32), Content: "y"}
	lowerItem := Item{ProjectID: lower, ScopeID: "sess-1", ItemHash: strings.Repeat("b", 32), Content: "y"}
	store.Commit(ctx, []Item{upperItem}, SeenStamp{Committer: SeenCommitterToken("k1")})
	res = store.Check(ctx, []Item{lowerItem}, SeenCommitterToken("k2"))
	if len(res.Decisions) != 1 || res.Decisions[0].Class != SeenReuseOther {
		t.Fatalf("canonicalized UUID did not match across case: %+v", res.Decisions)
	}
	if n := store.InvalidateProject("not-a-uuid"); n != 0 {
		t.Fatalf("InvalidateProject(invalid) = %d, want 0", n)
	}
	if n := store.InvalidateProject(upper); n != 1 {
		t.Fatalf("InvalidateProject(upper) = %d, want 1", n)
	}

	req := CheckWithinRequest([]Item{badItem, badItem, upperItem, lowerItem}, "tok")
	if req.Count(SeenNew) != 3 || req.Count(SeenDuplicate) != 1 {
		t.Fatalf("CheckWithinRequest classes: new=%d dup=%d, want 3/1", req.Count(SeenNew), req.Count(SeenDuplicate))
	}
}
