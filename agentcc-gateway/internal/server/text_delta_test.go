package server

import (
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/answer"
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

func FuzzTextDelta(f *testing.F) {
	for _, seed := range textDeltaSeeds {
		f.Add(seed)
	}
	f.Fuzz(func(t *testing.T, stream string) { sameAsTheLongWay(t, stream) })
}
