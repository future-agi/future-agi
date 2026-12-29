package server

import (
	"bytes"
	"testing"
)

func TestReadBoundedErrorBodyFlagsReadCapTruncation(t *testing.T) {
	exact := bytes.Repeat([]byte("a"), 1024*1024)
	body, truncated := readBoundedErrorBody(bytes.NewReader(exact), 1024*1024)
	if truncated {
		t.Fatal("exact 1MiB body should not be flagged as truncated")
	}
	if len(body) != 1024*1024 {
		t.Fatalf("got len=%d want %d", len(body), 1024*1024)
	}

	over := bytes.Repeat([]byte("b"), 1024*1024+1)
	body, truncated = readBoundedErrorBody(bytes.NewReader(over), 1024*1024)
	if !truncated {
		t.Fatal("1MiB+1 body must be flagged as truncated at the read cap")
	}
	if len(body) != 1024*1024 {
		t.Fatalf("got len=%d want %d", len(body), 1024*1024)
	}
}
