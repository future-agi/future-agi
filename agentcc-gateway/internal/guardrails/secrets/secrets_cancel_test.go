package secrets

import (
	"context"
	"errors"
	"testing"
)

func TestCheck_CanceledContextFailsClosed(t *testing.T) {
	for _, tc := range []struct {
		name string
		cfg  map[string]interface{}
	}{
		{
			name: "block",
			cfg:  map[string]interface{}{"types": []interface{}{"aws_access_key"}},
		},
		{
			name: "redact",
			cfg:  map[string]interface{}{"types": []interface{}{"aws_access_key"}, "remediation": "redact"},
		},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g := New(tc.cfg)
			ctx, cancel := context.WithCancel(context.Background())
			cancel()

			r := g.Check(ctx, makeInput("completely clean hello world"))
			if r.Pass {
				t.Fatal("canceled context must not pass silently")
			}
			if !errors.Is(r.Err, context.Canceled) {
				t.Fatalf("err = %v, want context.Canceled", r.Err)
			}
			if r.Score != 1.0 {
				t.Errorf("score = %v, want 1.0", r.Score)
			}
		})
	}
}
