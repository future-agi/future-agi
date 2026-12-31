package streaming

import (
	"strings"
	"testing"
)

func BenchmarkEventReader(b *testing.B) {
	for name, form := range map[string][2]string{
		"Messages": {"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":0,\"delta\":{\"type\":\"text_delta\",\"text\":\"", "\"}}\n\n"},
		"GenAI":    {"data: {\"candidates\":[{\"content\":{\"role\":\"model\",\"parts\":[{\"text\":\"", "\"}]}}]}\n\n"},
	} {
		for size, bytes := range map[string]int{"20B": 20, "1KB": 1 << 10, "100KB": 100 << 10, "1MB": 1 << 20} {
			b.Run(name+"/"+size, func(b *testing.B) {
				event := form[0] + strings.Repeat("a", bytes) + form[1]
				stream := strings.Repeat(event, max(1, 2<<20/len(event)))
				b.SetBytes(int64(len(stream)))
				b.ReportAllocs()
				for b.Loop() {
					events := NewEventReader(strings.NewReader(stream))
					for {
						if _, err := events.Next(); err != nil {
							break
						}
					}
				}
			})
		}
	}
}
