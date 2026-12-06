package piiscrub

import (
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"

	"go.opentelemetry.io/collector/pdata/ptrace"
)

const benchMessageBytes = 1024 // bytes of gen_ai.input.messages per span

// Alphabetic tags keep even long prose leaves distinct without introducing
// digit candidates. The largest fixture has 256 spans.
func benchTextID(i int) string {
	return string([]byte{'a' + byte(i/26), 'a' + byte(i%26)})
}

// Each messages array has exactly messageBytes bytes. Each conversation has a
// distinct numeric leaf; repeated roles, model names and event text can hit
// the project cache, but the phone recognizer must run on every span.
func benchScrubResource(n, messageBytes int) ptrace.ResourceSpans {
	rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("service.name", "example-service")
	spans := rs.ScopeSpans().AppendEmpty().Spans()
	spans.EnsureCapacity(n)
	const phrase = "Please check the delivery details before replying. "
	filler := strings.Repeat(phrase, messageBytes/len(phrase)+1)
	details := [...]string{
		"call (212) 555-0123 about the request from 192.0.2.44",
		"call +44 20 7946 0958 about std::vector on 2001:db8::7",
		"call 416.555.0123 about test card 4111 1111 1111 1111",
		"call 212-555-0123 ext 9 about job 987654321012345678 at 2025-04-08T12:34:56.123Z",
	}
	for i := 0; i < n; i++ {
		sp := spans.AppendEmpty()
		sp.SetName("chat")
		question := `[{"role":"user","content":"For case ` + strconv.Itoa(i) + ` email user@example.com or ` + details[i%len(details)] + `. `
		reply := `"},{"role":"assistant","content":"Delivery note ` + benchTextID(i) + `. `
		const end = `"}]`
		padding := filler[:messageBytes-len(question)-len(reply)-len(end)]
		// Include both long numeric-bearing questions and short contact
		// details followed by a long, independently scanned prose answer.
		if i%8 == 0 {
			question += padding
		} else {
			reply += padding
		}
		attrs := sp.Attributes()
		attrs.PutStr("gen_ai.input.messages", question+reply+end)
		attrs.PutStr("gen_ai.request.model", "example-model")
		attrs.PutInt("gen_ai.usage.input_tokens", 128)
		attrs.PutStr("span.output", "contact user@example.com")
		ev := sp.Events().AppendEmpty()
		ev.SetName("exception")
		ev.Attributes().PutStr("exception.type", "TemporaryError")
		ev.Attributes().PutStr("exception.message", "contact user@example.com")
		sp.Status().SetCode(ptrace.StatusCodeError)
		sp.Status().SetMessage(`{"detail":"notify user@example.com"}`)
	}
	return rs
}

func BenchmarkScrubResourceSpans(b *testing.B) {
	const n = 100
	fixture := benchScrubResource(n, benchMessageBytes)
	b.ReportAllocs()
	b.SetBytes(n * benchMessageBytes) // message bytes, not wire bytes
	b.ResetTimer()
	for i := 0; i < b.N; i++ {
		b.StopTimer()
		rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
		fixture.CopyTo(rs)
		b.StartTimer()
		if st, err := ScrubResourceSpansWithStats(rs, NewCache()); err != nil || st.Spans != n || st.Unscannable != 0 {
			b.Fatal("resource walk did not finish")
		}
	}
}

// Compare the same cold-cache walk at two body sizes. MB/s counts bytes of
// distinct text actually scanned, not protobuf framing or fixture setup.
func BenchmarkScrubResourceSpans1MiBCleanDistinct(b *testing.B) {
	benchCleanDistinct(b, 1<<20)
}

func BenchmarkScrubResourceSpans16MiBCleanDistinct(b *testing.B) {
	benchCleanDistinct(b, 16<<20)
}

func benchCleanDistinct(b *testing.B, wireBytes int) {
	const leafBytes = 64 << 10 // below the per-leaf scan limit
	const phrase = "ordinary prose "
	prose := strings.Repeat(phrase, leafBytes/len(phrase)+1)[:leafBytes]
	td := ptrace.NewTraces()
	rs := td.ResourceSpans().AppendEmpty()
	spans := rs.ScopeSpans().AppendEmpty().Spans()
	n := wireBytes / leafBytes
	spans.EnsureCapacity(n)
	for i := 0; i < n; i++ {
		spans.AppendEmpty().Attributes().PutStr("span.input", benchTextID(i)+prose[2:])
	}
	// Start with wireBytes of text, then trim the framing overhead from the
	// last leaf. Its protobuf length fields stay in the same varint bucket.
	m := &ptrace.ProtoMarshaler{}
	framing := m.TracesSize(td) - wireBytes
	if framing <= 0 || framing >= leafBytes-2 {
		b.Fatal("unexpected protobuf overhead in clean fixture")
	}
	last, _ := spans.At(n - 1).Attributes().Get("span.input")
	last.SetStr(last.Str()[:leafBytes-framing])
	if m.TracesSize(td) != wireBytes {
		b.Fatal("clean fixture does not have the requested protobuf body size")
	}

	// No reserve and no shared pool are left for the benchmark's cache. With
	// zero units, even one candidate (including a rejected one) would mask a
	// leaf; TestScanTextCleanLeavesNeedNoFindingBudget checks that. Clean
	// text can be reused in-place, but never its cache or request.
	drained := requestWithNoAllowance()
	b.ReportAllocs()
	b.SetBytes(int64(wireBytes - framing))
	for b.Loop() {
		req := drained
		cache := NewCacheWithBudget(&req)
		st, err := ScrubResourceSpansWithStats(rs, cache)
		if err != nil || st.Spans != n || st.Unscannable != 0 || len(cache.results) != n {
			b.Fatal("distinct clean leaves were not all scanned without finding budget")
		}
	}
}

// This ordinary test guards the numeric workload even when CI runs no -bench
// jobs. It is a regression floor, not a claim of production capacity.
func TestScrubThroughputBound(t *testing.T) {
	// At the 100,000 spans/s target, 100 spans take 1 ms. Keep the 160 ms
	// regression ceiling for a normal build (640,000 message bytes/s).
	const maxBatchTime = 160 * time.Millisecond
	n := 100
	if raceEnabled {
		// The parallel race suite checks a smaller batch against the same
		// deadline. It still covers all numeric cases and both padding layouts.
		n = 25
	}
	minBytesPerSecond := int64(n*benchMessageBytes) * int64(time.Second) / int64(maxBatchTime)
	fixture := benchScrubResource(n, benchMessageBytes)
	// Take the best of three complete cold-cache walks so a single slow
	// scheduler slice or GC doesn't fail the suite. Don't time setup/checks.
	var best time.Duration
	for range 3 {
		rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
		fixture.CopyTo(rs)
		start := time.Now()
		st, err := ScrubResourceSpansWithStats(rs, NewCache())
		elapsed := time.Since(start)
		if err != nil || st.Spans != n || st.Unscannable != 0 {
			t.Fatal("throughput batch was not fully scanned")
		}
		checkBenchRedactions(t, rs)
		if best == 0 || elapsed < best {
			best = elapsed
		}
	}
	if best > maxBatchTime {
		t.Errorf("best scrub time for %d spans: %s; budget %s (%d B/s minimum)", n, best, maxBatchTime, minBytesPerSecond)
	}
}

func checkBenchRedactions(t *testing.T, rs ptrace.ResourceSpans) {
	t.Helper()
	spans := rs.ScopeSpans().At(0).Spans()
	for i := 0; i < spans.Len(); i++ {
		msg, ok := spans.At(i).Attributes().Get("gen_ai.input.messages")
		if !ok || !strings.Contains(msg.Str(), "<EMAIL_ADDRESS>") || !strings.Contains(msg.Str(), "<PHONE_NUMBER>") {
			t.Fatal("message content did not contain both redaction tokens")
		}
	}
}

func TestScrubMemoryBound(t *testing.T) {
	// Exactly 4 MiB of message arrays, plus the surrounding pdata. Start
	// after batch construction and keep both the result and its cache live
	// through the measurement. HeapAlloc bounds end-of-walk growth, not
	// peak usage; also bound cumulative allocations so that intervening GCs
	// cannot hide large temporary copies. These generous regression bounds
	// include regexp scratch space and process-wide allocator noise.
	const n, messageBytes = 64, 64 << 10
	const heapBudget, allocationBudget = 128 << 20, 256 << 20
	rs, cache := benchScrubResource(n, messageBytes), NewCache()
	runtime.GC()
	var before, after runtime.MemStats
	runtime.ReadMemStats(&before)
	st, err := ScrubResourceSpansWithStats(rs, cache)
	runtime.ReadMemStats(&after)
	runtime.KeepAlive(cache)
	if err != nil || st.Spans != n || st.Unscannable != 0 {
		t.Fatal("large batch was not fully scanned")
	}
	checkBenchRedactions(t, rs)
	if after.HeapAlloc > before.HeapAlloc+heapBudget {
		t.Errorf("heap grew by %d bytes (budget %d)", after.HeapAlloc-before.HeapAlloc, heapBudget)
	}
	if used := after.TotalAlloc - before.TotalAlloc; used > allocationBudget {
		t.Errorf("allocated %d bytes (budget %d)", used, allocationBudget)
	}
}
