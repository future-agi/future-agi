package server

import (
	"encoding/json"
	"fmt"
	"io"
	"strings"
	"testing"
	"testing/iotest"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/anthropicfmt"
	"github.com/futureagi/agentcc-gateway/internal/models"
	"github.com/futureagi/agentcc-gateway/internal/streaming"
)

// eventReading is what the relay of a Messages stream learns from one event.
type eventReading struct {
	keepsAlive, output bool
	chars              int
}

func readEvent(ev streaming.Event) eventReading {
	rc := models.AcquireRequestContext()
	defer rc.Release()
	first := newFirstTokenWatch(rc, anthropicFirstToken)
	first.begin()
	first.event(ev)
	output := responsesStreamOutput{blocks: true}
	output.event(ev)
	return eventReading{keepsAlive: keepsAlive(ev), output: first.recorded, chars: output.chars}
}

// sameAsTheLongWay reads stream event by event. For each text delta that is read in one pass,
// it compares what the relay learns from it with what it learns the long way. It returns how
// many there were.
func sameAsTheLongWay(t *testing.T, stream string) (short int) {
	t.Helper()
	events := streaming.NewEventReader(strings.NewReader(stream))
	for {
		ev, err := events.Next()
		if ev.TextDelta {
			short++
			long := streaming.Event{Raw: ev.Raw, Name: ev.Name}
			if got, want := readEvent(ev), readEvent(long); got != want {
				t.Errorf("read in one pass: %+v, the long way: %+v: %.300q", got, want, ev.Raw)
			}
			if err := answer.Check(long.Data()); err != nil {
				t.Errorf("the long way refuses it with %v: %.300q", err, ev.Raw)
			}
			if anthropicTerminalEvent(long.Name, long.Data()) || long.Name == "error" || anthropicUnnamedErrorFrame(long) {
				t.Errorf("the long way ends the stream: %.300q", ev.Raw)
			}
			if raw := redactAnthropicRelayedEvent(long, "content_block_delta").Raw; string(raw) != string(ev.Raw) {
				t.Errorf("the long way sends %.300q for %.300q", raw, ev.Raw)
			}
		}
		if err != nil {
			return short
		}
	}
}

var textDeltaSeeds = []string{
	messagesText("Hello"),
	messagesText(`a \"b\" \\ \n é 日本 🙂 https://user:s3cr3t-pass@host.example/x?key=1`),
	strings.Replace(messagesText("Hello"), `"}}`, `"}     }`, 1),
	strings.Replace(messagesText("Hello"), `"index":0`, `"index":10`, 1),
	"event: content_block_delta\ndata: {\"type\":\"content_block_delta\",\"index\":1,\"delta\":{\"type\":\"input_json_delta\",\"partial_json\":\"{\\\"a\\\":1}\"}}\n\n",
}

// Each text delta that is read in one pass gives the relay what the long way gives it, also
// when something is put into the event, taken out of it or put twice, at any place.
func TestATextDeltaIsReadAsTheLongWayReadsIt(t *testing.T) {
	pieces := []string{`"`, `\`, `\u0041`, `{`, `}`, `[`, `,`, `:`, ` `, "\n", "\r", "\t", "0", "-", "\x00", "\xff", "é",
		`"text":"x",`, `,"text":"x"`, `"type":"message_stop",`, `"type":"error",`, `,"error":{"message":"x"}`, "\ndata: x", "\nid: x", ": x\n",
		"https://user:s3cr3t-pass@host.example/"}
	short, all := 0, 0
	try := func(stream string) {
		all++
		short += min(1, sameAsTheLongWay(t, stream))
	}
	for _, seed := range textDeltaSeeds {
		try(seed)
		for i := range len(seed) {
			try(seed[:i] + "\n\n")
			try(seed[:i] + seed[i+1:])
			try(seed[:i] + seed[i:i+1] + seed[i:])
			for _, piece := range pieces {
				try(seed[:i] + piece + seed[i:])
			}
		}
	}
	if short < all/20 || short > all/2 {
		t.Errorf("%d of %d events were read in one pass", short, all)
	}
}

// The same for events around the limits of a line.
func TestALargeTextDeltaIsReadAsTheLongWayReadsIt(t *testing.T) {
	for _, limit := range []int{maxResponsesDeltaLineBytes, maxSSELineBytes} {
		for size := limit - 200; size < limit+20; size += 5 {
			if sameAsTheLongWay(t, messagesText(strings.Repeat("a", size))) != 1 {
				t.Errorf("a text of %d bytes was not read in one pass", size)
			}
		}
	}
}

// A cut can leave a large event without its end. Its text was never sent and is not counted,
// so the count keeps nothing of it while the relay ends the stream.
func TestTheCountKeepsNothingOfAnEventWithoutItsEnd(t *testing.T) {
	whole := messagesText("Hello")
	for _, cut := range []string{
		strings.TrimRight(messagesText(strings.Repeat("a", 200_000)), "\n"),
		messagesText(strings.Repeat("a", 200_000))[:100_000],
		strings.TrimSuffix(whole, "\n") + "data: " + strings.Repeat("a", 100_000),
	} {
		output := responsesStreamOutput{blocks: true}
		events := streaming.NewEventReader(strings.NewReader(whole + cut))
		for {
			ev, err := events.Next()
			ev.TextDelta = false // as an event of any other form
			output.event(ev)
			if err != nil {
				break
			}
		}
		want := len("Hello")
		if strings.HasPrefix(cut, strings.TrimSuffix(whole, "\n")) {
			want *= 2 // its first line is whole
		}
		if output.chars != want || cap(output.line) > 4*len(whole) {
			t.Errorf("%.60q: counted %d, want %d, and keeps %d bytes", cut, output.chars, want, cap(output.line))
		}
	}
}

// The relay of a Messages stream gets only the start of a large event that a cut has left. What
// it then knows of the usage is what it knows from all that has arrived.
func TestTheUsageOfACutEventIsThatOfItsWholeBytes(t *testing.T) {
	text := strings.Repeat("word ", 50_000)
	for name, event := range map[string]string{
		"text":                messagesText(text),
		"usage at the start":  `data: {"type":"message_start","message":{"model":"m","usage":{"input_tokens":77,"output_tokens":3},"content":"` + text + `"}}` + "\n\n",
		"usage at the end":    `data: {"type":"message_delta","delta":{"text":"` + text + `"},"usage":{"input_tokens":77,"output_tokens":99}}` + "\n\n",
		"usage in the middle": `data: {"type":"message_delta","a":"` + text + `","usage":{"input_tokens":77,"output_tokens":99},"b":"` + text + `"}` + "\n\n",
	} {
		for cut := 1; cut < len(event); cut = min(cut+3989, max(cut+1, len(event)-40)) {
			usage := func(short bool) string {
				events := streaming.NewEventReader(io.MultiReader(strings.NewReader(event[:cut]), iotest.ErrReader(io.ErrUnexpectedEOF)))
				if short {
					events.CutShort()
				}
				ev, _ := events.Next()
				var scanner anthropicfmt.StreamUsageScanner
				scanner.Write([]byte("data: {\"type\":\"message_start\",\"message\":{\"usage\":{\"input_tokens\":5,\"output_tokens\":1}}}\n\n"))
				scanner.Write(ev.Raw)
				in, out, ok := scanner.Usage()
				evidence, _ := json.Marshal(scanner.UsageEvidence())
				return fmt.Sprint(in, out, ok, scanner.Finished(), scanner.Model(), scanner.ServiceTier(), string(evidence), keepsAlive(ev))
			}
			if whole, short := usage(false), usage(true); whole != short {
				t.Fatalf("%s, cut at %d: %s from the start, %s from all of it", name, cut, short, whole)
			}
		}
	}
}

func FuzzTextDelta(f *testing.F) {
	for _, seed := range textDeltaSeeds {
		f.Add(seed)
	}
	f.Fuzz(func(t *testing.T, stream string) { sameAsTheLongWay(t, stream) })
}
