package cache

import (
	"encoding/json"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/cache"
)

func BenchmarkBuildCacheKey(b *testing.B) {
	for _, size := range []struct {
		name  string
		bytes int
	}{{"small", 200}, {"1MB", 1 << 20}} {
		for _, extra := range []bool{false, true} {
			req := makeReq("gpt-4o", strings.Repeat("Summarise the report. ", size.bytes/22))
			temperature := 0.2
			req.Temperature = &temperature
			name := size.name
			if extra {
				req.Extra = map[string]json.RawMessage{"reasoning_effort": json.RawMessage(`"low"`), "top_k": json.RawMessage(`40`)}
				name += "/extra"
			}
			b.Run(name+"/exact", func(b *testing.B) {
				b.ReportAllocs()
				for b.Loop() {
					BuildCacheKey(cache.NoOrgScope, "default", req)
				}
			})
			b.Run(name+"/text", func(b *testing.B) {
				b.ReportAllocs()
				for b.Loop() {
					semanticPartition(cache.NoOrgScope, "default", req)
				}
			})
		}
	}
}
