package contentmod

import (
	"context"
	"errors"
	"testing"
)

func TestCheck_CanceledContextFailsClosed(t *testing.T) {
	g := New(map[string]interface{}{"categories": []interface{}{"toxicity"}})
	ctx, cancel := context.WithCancel(context.Background())
	cancel()

	r := g.Check(ctx, makeInput("completely harmless hello world"))
	if r.Pass {
		t.Fatal("canceled context must not pass silently")
	}
	if !errors.Is(r.Err, context.Canceled) {
		t.Fatalf("err = %v, want context.Canceled", r.Err)
	}
	if r.Score != 1.0 {
		t.Errorf("score = %v, want 1.0", r.Score)
	}
}
