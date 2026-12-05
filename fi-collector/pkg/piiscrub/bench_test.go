package piiscrub

import (
	"runtime"
	"strconv"
	"strings"
	"testing"
	"time"

	"go.opentelemetry.io/collector/pdata/ptrace"
)

// Each messages array has exactly messageBytes bytes and has a distinct
// content leaf. Roles, model names and some event and status text repeat,
// as they do within one project's batch.
func benchScrubResource(n, messageBytes int) ptrace.ResourceSpans {
	rs := ptrace.NewTraces().ResourceSpans().AppendEmpty()
	rs.Resource().Attributes().PutStr("service.name", "example-service")
	spans := rs.ScopeSpans().AppendEmpty().Spans()
	spans.EnsureCapacity(n)
	const phrase = "sample text "
	filler := strings.Repeat(phrase, messageBytes/len(phrase)+1)
	for i := 0; i < n; i++ {
		sp := spans.AppendEmpty()
		sp.SetName("chat")
		prefix := `[{"role":"user","content":"message ` + strconv.Itoa(i) + ` `
		suffix := `contact user@example.com or call (212) 555-0123"},{"role":"assistant","content":"acknowledged"}]`
		padding := messageBytes - len(prefix) - len(suffix)
		attrs := sp.Attributes()
		attrs.PutStr("gen_ai.input.messages", prefix+filler[:padding]+suffix)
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
	const n, messageBytes = 100, 1024
	fixture := benchScrubResource(n, messageBytes)
	b.ReportAllocs()
	b.SetBytes(n * messageBytes) // content bytes, not wire bytes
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

// Run the same benchmark in the ordinary test suite. This is a single-worker
// regression floor (including on race-instrumented builders), not the service
// capacity: setup and pdata copies are outside the timer and each walk uses a
// fresh cache. A slower implementation fails without a separate -bench job.
func TestScrubThroughputBound(t *testing.T) {
	// Allow scrub 2 s of the 30 s ingest deadline for this 100 × 1 KiB
	// batch, leaving 28 s for the rest of ingest. Use a single-worker
	// floor rather than assuming both CPUs of a race CI runner are free.
	const minBytesPerSecond = 50 << 10
	r := testing.Benchmark(BenchmarkScrubResourceSpans)
	if r.N == 0 || r.Bytes <= 0 || r.NsPerOp() <= 0 {
		t.Fatal("scrub throughput benchmark produced no measurement")
	}
	perBatch := time.Duration(r.NsPerOp())
	budget := time.Second * time.Duration(r.Bytes) / minBytesPerSecond
	t.Logf("scrub: %d content bytes/batch, %s/batch, %d allocated bytes/batch", r.Bytes, perBatch, r.AllocedBytesPerOp())
	if perBatch > budget {
		t.Errorf("scrub took %s/batch; budget %s/batch (%d KiB/s minimum)", perBatch, budget, minBytesPerSecond>>10)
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
	spans := rs.ScopeSpans().At(0).Spans()
	for i := 0; i < spans.Len(); i++ {
		msg, ok := spans.At(i).Attributes().Get("gen_ai.input.messages")
		if !ok || !strings.Contains(msg.Str(), "<EMAIL_ADDRESS>") || !strings.Contains(msg.Str(), "<PHONE_NUMBER>") {
			t.Fatal("message content did not contain both redaction tokens")
		}
	}
	if after.HeapAlloc > before.HeapAlloc+heapBudget {
		t.Errorf("heap grew by %d bytes (budget %d)", after.HeapAlloc-before.HeapAlloc, heapBudget)
	}
	if used := after.TotalAlloc - before.TotalAlloc; used > allocationBudget {
		t.Errorf("allocated %d bytes (budget %d)", used, allocationBudget)
	}
}
