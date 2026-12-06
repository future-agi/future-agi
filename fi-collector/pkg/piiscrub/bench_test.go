package piiscrub

import (
	"bytes"
	"compress/gzip"
	"encoding/base64"
	"encoding/binary"
	"io"
	"regexp"
	"runtime"
	"slices"
	"strconv"
	"strings"
	"testing"
	"time"

	"github.com/nyaruka/phonenumbers"
	"github.com/nyaruka/phonenumbers/gen"
	"go.opentelemetry.io/collector/pdata/ptrace"
	"google.golang.org/protobuf/proto"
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

// phoneLibrary holds what the phone library's package initialisers build and
// keep for the process lifetime.
type phoneLibrary struct {
	regions       map[int][]string // calling code to region codes
	supported     map[string]bool
	metadata      map[string]*phonenumbers.PhoneMetadata
	nonGeographic map[int]*phonenumbers.PhoneMetadata
	shortNumbers  map[string]*phonenumbers.PhoneMetadata
	patterns      []*regexp.Regexp
}

// phoneLibraryInit repeats the work of the phone library's package
// initialisers on fresh copies. Go runs a package's initialisers once per
// process, before main, and cannot run them again, so a scan never observes
// this cost and the benchmark repeats each step instead:
//
//   - gen.RegionData: base64, gzip, then the binary map from calling code to
//     region codes, and the set of supported regions built from it;
//   - gen.NumberData: base64, gzip, the protobuf collection, indexed by region
//     and by non-geographic calling code;
//   - gen.ShortNumberData: the same for short numbers, indexed by region;
//   - the library's package-level regular expressions, compiled again from
//     their source.
//
// Every process that links the scrubber pays this, whichever phone matcher
// it selects: the library is linked for the parity matcher. Not included are
// the gen package's carrier and geocoding map literals, whose strings are
// static data that is decoded only when a carrier or place is looked up, and
// the protobuf descriptor registration.
func phoneLibraryInit(tb testing.TB) *phoneLibrary {
	decode := func(name, data string) []byte {
		raw, err := base64.StdEncoding.DecodeString(data)
		if err != nil {
			tb.Fatalf("cannot decode %s", name)
		}
		zr, err := gzip.NewReader(bytes.NewReader(raw))
		if err != nil {
			tb.Fatalf("cannot open %s", name)
		}
		out, err := io.ReadAll(zr)
		if err != nil {
			tb.Fatalf("cannot inflate %s", name)
		}
		return out
	}
	collection := func(name, data string) *phonenumbers.PhoneMetadataCollection {
		coll := new(phonenumbers.PhoneMetadataCollection)
		if err := proto.Unmarshal(decode(name, data), coll); err != nil || len(coll.GetMetadata()) == 0 {
			tb.Fatalf("cannot parse %s", name)
		}
		return coll
	}
	lib := &phoneLibrary{
		regions:       phoneRegionMap(tb, decode("region data", gen.RegionData)),
		supported:     make(map[string]bool, 320),
		metadata:      make(map[string]*phonenumbers.PhoneMetadata, 320),
		nonGeographic: make(map[int]*phonenumbers.PhoneMetadata, 16),
		shortNumbers:  make(map[string]*phonenumbers.PhoneMetadata, 320),
	}
	for _, codes := range lib.regions {
		for _, code := range codes {
			lib.supported[code] = true
		}
	}
	for _, md := range collection("number metadata", gen.NumberData).GetMetadata() {
		if md.GetId() == phonenumbers.REGION_CODE_FOR_NON_GEO_ENTITY {
			lib.nonGeographic[int(md.GetCountryCode())] = md
		} else {
			lib.metadata[md.GetId()] = md
		}
	}
	for _, md := range collection("short number metadata", gen.ShortNumberData).GetMetadata() {
		if md.GetId() != phonenumbers.REGION_CODE_FOR_NON_GEO_ENTITY {
			lib.shortNumbers[md.GetId()] = md
		}
	}
	for _, re := range []*regexp.Regexp{
		phonenumbers.UNIQUE_INTERNATIONAL_PREFIX,
		phonenumbers.PLUS_CHARS_PATTERN,
		phonenumbers.SEPARATOR_PATTERN,
		phonenumbers.NOT_SEPARATOR_PATTERN,
		phonenumbers.CAPTURING_DIGIT_PATTERN,
		phonenumbers.VALID_START_CHAR_PATTERN,
		phonenumbers.SECOND_NUMBER_START_PATTERN,
		phonenumbers.UNWANTED_END_CHAR_PATTERN,
		phonenumbers.VALID_ALPHA_PHONE_PATTERN,
		phonenumbers.EXTN_PATTERN,
		phonenumbers.VALID_PHONE_NUMBER_PATTERN,
		phonenumbers.NON_DIGITS_PATTERN,
		phonenumbers.DIGITS_PATTERN,
		phonenumbers.FIRST_GROUP_PATTERN,
		phonenumbers.NP_PATTERN,
		phonenumbers.FG_PATTERN,
		phonenumbers.CC_PATTERN,
		phonenumbers.FIRST_GROUP_ONLY_PREFIX_PATTERN,
		phonenumbers.RFC3966_GLOBAL_NUMBER_DIGITS_PATTERN,
		phonenumbers.RFC3966_DOMAINNAME_PATTERN,
	} {
		lib.patterns = append(lib.patterns, regexp.MustCompile(re.String()))
	}
	if len(lib.regions) == 0 || len(lib.metadata) == 0 || len(lib.shortNumbers) == 0 {
		tb.Fatal("phone library data is incomplete")
	}
	return lib
}

// phoneRegionMap reads the library's binary map from calling code to region
// codes, as its loadIntStringArrayMap does: the interned names, then for each
// key its difference from the previous key and the indexes of its names.
func phoneRegionMap(tb testing.TB, raw []byte) map[int][]string {
	r := bytes.NewReader(raw)
	var size uint32
	if err := binary.Read(r, binary.LittleEndian, &size); err != nil {
		tb.Fatal("cannot read the region names")
	}
	block := make([]byte, size)
	if _, err := io.ReadFull(r, block); err != nil {
		tb.Fatal("cannot read the region names")
	}
	names := strings.Split(string(block), "\n")
	var count uint32
	if err := binary.Read(r, binary.LittleEndian, &count); err != nil {
		tb.Fatal("cannot read the region map size")
	}
	out := make(map[int][]string, count)
	key := 0
	for range count {
		diff, err := binary.ReadUvarint(r)
		if err != nil {
			tb.Fatal("cannot read a calling code")
		}
		key += int(diff)
		var n uint8
		if err := binary.Read(r, binary.LittleEndian, &n); err != nil {
			tb.Fatal("cannot read a region count")
		}
		codes := make([]string, n)
		for i := range codes {
			var index uint16
			if err := binary.Read(r, binary.LittleEndian, &index); err != nil || int(index) >= len(names) {
				tb.Fatal("cannot read a region name")
			}
			codes[i] = names[index]
		}
		out[key] = codes
	}
	return out
}

// The benchmark's copy must be what the library loaded, or it measures
// something else.
func TestPhoneLibraryInitMatchesLibrary(t *testing.T) {
	lib := phoneLibraryInit(t)
	for code, regions := range lib.regions {
		if !slices.Equal(regions, phonenumbers.GetRegionCodesForCountryCode(code)) {
			t.Fatalf("calling code %d maps to different regions", code)
		}
	}
	if !slices.Equal(lib.regions[1][:1], []string{"US"}) || len(lib.regions[49]) != 1 || lib.regions[49][0] != "DE" {
		t.Fatal("the region map was misread")
	}
	coll, err := phonenumbers.MetadataCollection()
	if err != nil || len(coll.GetMetadata()) != len(lib.metadata)+len(lib.nonGeographic) {
		t.Fatal("the number metadata differs from the library's")
	}
	short, err := phonenumbers.ShortNumberMetadataCollection()
	if err != nil || len(short.GetMetadata()) < len(lib.shortNumbers) {
		t.Fatal("the short-number metadata differs from the library's")
	}
}

// BenchmarkPhoneMetadataLoad is the phone library's start-up cost: the work
// of its package initialisers (phoneLibraryInit), which every process that
// links the scrubber pays once, before it serves a request. Metadata patterns
// that the library compiles lazily on first parse, per region, are not
// included.
func BenchmarkPhoneMetadataLoad(b *testing.B) {
	b.ReportAllocs()
	for b.Loop() {
		phoneLibraryInit(b)
	}
}

// BenchmarkPhoneMetadataHeap reports the heap that one copy of those
// structures keeps live; the library keeps its copy for the process lifetime.
func BenchmarkPhoneMetadataHeap(b *testing.B) {
	b.ReportAllocs()
	var retained uint64
	for i := 0; i < b.N; i++ {
		b.StopTimer()
		runtime.GC()
		var before, after runtime.MemStats
		runtime.ReadMemStats(&before)
		b.StartTimer()
		lib := phoneLibraryInit(b)
		b.StopTimer()
		runtime.GC()
		runtime.ReadMemStats(&after)
		runtime.KeepAlive(lib)
		if after.HeapAlloc > before.HeapAlloc {
			retained = after.HeapAlloc - before.HeapAlloc
		}
		b.StartTimer()
	}
	b.ReportMetric(float64(retained), "retained-B")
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
