package models

import (
	"fmt"
	"os"
	"runtime"
	"strings"
	"testing"
	"time"
)

// costMessage builds a message of about size bytes, with the credentials
// redactSecretEchoes is given for it, in one of these shapes:
//
//   - "chain": the echo of a credential recorded after chained rewrites, its
//     short parts chained seven deep on each side of the credential the
//     marker stands for, recorded outermost first, repeated to size;
//   - "prefixes": credentials of one repeated byte that are prefixes of each
//     other, and short parts of the same byte on both sides of the marker,
//     in a message of that byte alone;
//   - "plain": an ordinary log text holding one echo;
//   - "leftward": one echo at the very end, and a one-byte part before the
//     marker that chains from it back to the start of the message;
//   - "periodic": eight long credentials of one two-byte pattern, each
//     about half the message, which is that pattern repeated;
//   - "fan-left" and "fan-right": one echo at one end of a message of one
//     repeated byte, and parts of one to five of that byte on both sides of
//     the marker, so every read makes several new starts or ends.
func costMessage(shape string, size int) (string, []string) {
	switch shape {
	case "chain":
		const e0 = "SYNTHCOST01"
		before := []string{"Ka", "Kb", "Kc", "Kd", "Ke", "Kf", "Kg"}
		after := []string{"Ya", "Yb", "Yc", "Yd", "Ye", "Yf", "Yg"}
		echo := e0
		secrets := []string{e0}
		for k := range before {
			echo = before[k] + echo + after[k]
		}
		for k := len(before) - 1; k >= 0; k-- {
			secrets = append(secrets, before[k]+redacted+after[k])
		}
		unit := "saw " + echo + " end\n"
		return strings.Repeat(unit, size/len(unit)+1)[:size], secrets
	case "prefixes":
		var secrets []string
		for k := range 6 {
			secrets = append(secrets, strings.Repeat("a", minEchoLen+k))
		}
		secrets = append(secrets, "a"+redacted+"aa", "aa"+redacted+"a")
		return strings.Repeat("a", size), secrets
	case "plain":
		const pw = "SYNTHCOSTPW1"
		line := "GET https://api.invalid/v1/models?page=2 200 ok in 12ms from 10.0.0.1\n"
		msg := "fetch https://u:" + pw + "@db.invalid/ failed; lookup " + pw + ": no such host\n"
		return msg + strings.Repeat(line, size/len(line)+1)[:size-len(msg)], []string{pw}
	case "leftward":
		const e0 = "SYNTHCOST02"
		return strings.Repeat("a", size-len(e0)) + e0, []string{e0, "a" + redacted}
	case "periodic":
		msg := strings.Repeat("ab", size/2+1)[:size]
		var secrets []string
		for k := range maxEchoSecrets {
			secrets = append(secrets, msg[:size/2-2*k])
		}
		return msg, secrets
	case "fan-left", "fan-right":
		const e0 = "SYNTHCOST03"
		secrets := []string{e0}
		for k := 1; k <= 5; k++ {
			part := strings.Repeat("x", k)
			secrets = append(secrets, part+redacted+part)
		}
		if shape == "fan-right" {
			return e0 + strings.Repeat("x", size-len(e0)), secrets
		}
		return strings.Repeat("x", size-len(e0)) + e0, secrets
	}
	panic(shape)
}

var costShapes = []string{"chain", "prefixes", "plain", "leftward", "periodic", "fan-left", "fan-right"}

// BenchmarkRedactSecretEchoes reports the time per message and the bytes
// allocated per input byte for each shape at 1, 4 and 16 MB.
func BenchmarkRedactSecretEchoes(b *testing.B) {
	for _, shape := range costShapes {
		for _, mb := range []int{1, 4, 16} {
			msg, secrets := costMessage(shape, mb<<20)
			b.Run(fmt.Sprintf("%s/%dMB", shape, mb), func(b *testing.B) {
				var before, after runtime.MemStats
				runtime.ReadMemStats(&before)
				for range b.N {
					redactSecretEchoes(msg, secrets)
				}
				runtime.ReadMemStats(&after)
				b.ReportMetric(float64(after.TotalAlloc-before.TotalAlloc)/float64(b.N)/float64(len(msg)), "alloc-B/in-B")
			})
		}
	}
}

// maxEchoAllocPerByte bounds the bytes redactSecretEchoes allocates per
// byte of its input (the marks, the read flags, the anchors waiting to be
// read and the output), and so the peak memory it holds.
const maxEchoAllocPerByte = 16

// Redacting echoes allocates at most maxEchoAllocPerByte bytes per input
// byte in every shape, and the output grows by at most a third.
func TestRedactSecretEchoesMemoryIsLinearInTheInput(t *testing.T) {
	for _, shape := range costShapes {
		msg, secrets := costMessage(shape, 1<<20)
		var before, after runtime.MemStats
		runtime.GC()
		runtime.ReadMemStats(&before)
		got := redactSecretEchoes(msg, secrets)
		runtime.ReadMemStats(&after)
		if alloc := after.TotalAlloc - before.TotalAlloc; alloc > uint64(maxEchoAllocPerByte*len(msg)) {
			t.Errorf("%s: allocated %d bytes for a %d-byte input", shape, alloc, len(msg))
		}
		if len(got)*minEchoLen > len(msg)*len(redacted) {
			t.Errorf("%s: output grew more than %d/%d", shape, len(redacted), minEchoLen)
		}
		if strings.Contains(got, "SYNTH") {
			t.Errorf("%s: LEAK", shape)
		}
	}
}

// maxEchoTimeRatio16To4 is how much longer redactSecretEchoes should take
// at most on a 16 MB message than on a 4 MB message of the same shape; the
// time test warns above it. A linear cost takes four times as long; a
// quadratic one would take sixteen.
const maxEchoTimeRatio16To4 = 5

// linearTimeShapes are the six adversarial shapes whose time the time test
// logs: the touching chain, the prefixes, leftward and the two fan shapes
// that stress the short-part closure, and periodic, whose long credentials
// match at every other byte. "plain" is left out here: it takes a few
// milliseconds, so its time ratio measures scheduler noise. The work-count
// gate, which does not time, checks all of costShapes, "plain" included.
var linearTimeShapes = []string{"chain", "prefixes", "leftward", "periodic", "fan-left", "fan-right"}

// timeEcho runs redactSecretEchoes once on msg, after a full garbage
// collection so the run does not pay for earlier runs' garbage, and returns
// its time and output.
func timeEcho(msg string, secrets []string) (time.Duration, string) {
	runtime.GC()
	start := time.Now()
	out := redactSecretEchoes(msg, secrets)
	return time.Since(start), out
}

// Redacting echoes takes time linear in the input in every adversarial
// shape: 16 MB should take at most maxEchoTimeRatio16To4 times as long as
// 4 MB. This test does not gate: it logs each shape's times and ratio, with
// a WARN line above the limit, and never fails. A wall-clock ratio can be
// pushed past the limit by the machine alone, so linearity is gated by
// TestRedactSecretEchoesWorkIsLinearInTheInput, which counts the work
// instead, and which also checks each shape's 4 MB and 16 MB outputs
// against redactSecretEchoes and for the fixtures' SYNTH credentials.
//
// Each shape's 4 MB and 16 MB messages are built first, from fixed text, so
// the inputs do not depend on GOMAXPROCS or the machine. One 4 MB run warms
// up the code and the heap. Then the two sizes are timed in turn, three
// times each, and the best of the three is compared, so one slow run (a
// page fault, another package's tests) does not skew the logged ratio.
//
// It is skipped under -short, because it takes about 20 seconds.
//
// It is skipped under -race. The detector makes each run up to 20 times
// slower, and a full -race suite runs other packages beside it, so a
// wall-clock ratio there measures the detector and the load, not the growth
// of the cost. The functional tests of this package, including the memory
// and LEAK checks above, still run under -race.
//
// It runs serially: it does not call t.Parallel, so the testing package runs
// it on its own, before any test that does call t.Parallel is released, and
// no other test of this package runs beside it while it is timed.
func TestRedactSecretEchoesTimeIsLinearInTheInput(t *testing.T) {
	if testing.Short() {
		t.Skip("times 4 MB and 16 MB messages; skipped under -short")
	}
	if raceEnabled {
		t.Skip("wall-clock ratio is not meaningful under the race detector; functional tests still run")
	}
	for _, shape := range linearTimeShapes {
		small, smallSecrets := costMessage(shape, 4<<20)
		msg, secrets := costMessage(shape, 16<<20)
		timeEcho(small, smallSecrets)
		best4, best16 := time.Duration(1<<63-1), time.Duration(1<<63-1)
		var got string
		for range 3 {
			d4, _ := timeEcho(small, smallSecrets)
			d16, out := timeEcho(msg, secrets)
			best4, best16, got = min(best4, d4), min(best16, d16), out
		}
		ratio := float64(best16) / float64(best4)
		t.Logf("%s: 4MB %.1f ms, 16MB %.1f ms, 16/4 %.2f", shape,
			float64(best4.Microseconds())/1000, float64(best16.Microseconds())/1000, ratio)
		if ratio > maxEchoTimeRatio16To4 {
			t.Logf("WARN %s: 16MB took %v, %.2fx the %v of 4MB (limit %dx); not a failure, the work count gates linearity",
				shape, best16, ratio, best4, maxEchoTimeRatio16To4)
		}
		if strings.Contains(got, "SYNTH") {
			t.Logf("%s: LEAK in the 16MB output; TestRedactSecretEchoesWorkIsLinearInTheInput fails on it", shape)
		}
	}
}

// replaceEachEcho is the earlier way of removing echoes: one replacement
// pass per credential and its front, with no marking. It is the reference
// the time budget below is measured against, on the same machine.
func replaceEachEcho(s string, secrets []string) string {
	for _, secret := range secrets {
		front := secret
		if i := strings.IndexAny(secret, "#?/"); i >= 0 {
			front = secret[:i]
		}
		for _, piece := range []string{secret, front} {
			if len(piece) >= minEchoLen && !strings.Contains(redacted, piece) {
				s = strings.ReplaceAll(s, piece, redacted)
			}
		}
	}
	return s
}

// With REDACT_ECHO_TIME_BUDGET=1 set, the time to redact echoes is checked
// on this machine (the best of three runs each) and the raw times are
// logged. It is not part of the default run: wall-clock times are only
// compared on a quiet machine.
//
//   - A 16 MB message of chained short parts, and a plain one, are redacted
//     within three times the reference's time on the same message.
//   - In every shape, 16 MB takes at most six times as long as 4 MB (four
//     times is linear; a quadratic cost would take sixteen).
func TestRedactSecretEchoesTimeBudget(t *testing.T) {
	if os.Getenv("REDACT_ECHO_TIME_BUDGET") != "1" {
		t.Skip("set REDACT_ECHO_TIME_BUDGET=1 to compare wall-clock times")
	}
	best := func(f func()) time.Duration {
		d := time.Duration(1<<63 - 1)
		for range 3 {
			start := time.Now()
			f()
			d = min(d, time.Since(start))
		}
		return d
	}
	for _, shape := range costShapes {
		small, smallSecrets := costMessage(shape, 4<<20)
		msg, secrets := costMessage(shape, 16<<20)
		ref := best(func() { replaceEachEcho(msg, secrets) })
		got4 := best(func() { redactSecretEchoes(small, smallSecrets) })
		got := best(func() { redactSecretEchoes(msg, secrets) })
		t.Logf("%s: 4MB %v, 16MB %v, reference at 16MB %v", shape, got4, got, ref)
		if (shape == "chain" || shape == "plain") && got > 3*ref {
			t.Errorf("%s/16MB: %v is more than 3x the reference %v", shape, got, ref)
		}
		if got > 6*got4 {
			t.Errorf("%s: 16MB took %v, more than 6x the %v of 4MB", shape, got, got4)
		}
	}
}
