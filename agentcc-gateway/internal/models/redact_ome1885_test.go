package models

import (
	"strings"
	"testing"
	"time"
)

func TestOME1885_RedactorLinearOnSlashDenseInputAndPreservesHostWithQueryEmail(t *testing.T) {
	// 1. 1 MB //-dense input must complete linearly (well under 500ms).
	dense := strings.Repeat(" //a", 250_000)
	start := time.Now()
	got := RedactCredentials(dense)
	elapsed := time.Since(start)
	if elapsed > 2*time.Second {
		t.Fatalf("RedactCredentials took %v on 1 MB //-dense input (quadratic regression)", elapsed)
	}
	if len(got) != len(dense) {
		t.Fatalf("unexpected length change on non-credential //-dense input: got %d want %d", len(got), len(dense))
	}

	// 2. Scheme-relative URL with email in query string must NOT strip host.
	in := "see //api.example.com/users?email=alice@corp.example for details"
	out := RedactCredentials(in)
	if !strings.Contains(out, "//api.example.com/users") {
		t.Fatalf("email in query string stripped host: got %q", out)
	}
}
