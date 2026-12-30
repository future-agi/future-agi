package realtime

import (
	"slices"
	"strings"
	"testing"

	"github.com/gorilla/websocket"
)

const (
	cartesiaFlushDone = `{"type":"flush_done","is_final":false,"request_id":"r"}`
	cartesiaDone      = `{"type":"done","request_id":"r"}`
)

func cartesiaFinal(text string) string {
	return `{"type":"transcript","is_final":true,"request_id":"r","text":"` + text + `"}`
}

// provideAll feeds events that must all be accepted and returns what is released.
func provideAll(t *testing.T, g *SpeechGuardrails, events ...string) []string {
	t.Helper()
	var released []string
	for _, event := range events {
		frames, err := g.Provider(websocket.TextMessage, []byte(event))
		if err != nil {
			t.Fatalf("event refused: %v", err)
		}
		for _, frame := range frames {
			released = append(released, string(frame.Data))
		}
	}
	return released
}

func requireNothingHeld(t *testing.T, g *SpeechGuardrails) {
	t.Helper()
	if len(g.pending) != 0 || g.bytes != 0 || g.frames != 0 {
		t.Fatalf("still held: units=%d bytes=%d frames=%d", len(g.pending), g.bytes, g.frames)
	}
}

func TestSpeechGuardrailCartesiaTranscriptionTurns(t *testing.T) {
	g, seen := speechInspector(t, "cartesia", "post")
	interim := `{"type":"transcript","is_final":false,"text":"prohibited"}`
	first, second, third := cartesiaFinal("How are"), cartesiaFinal(" you?"), cartesiaFinal("Fine.")
	if got := provideAll(t, g, interim, first, second); len(got) != 0 {
		t.Fatalf("released before flush_done: %v", got)
	}
	if got, want := provideAll(t, g, cartesiaFlushDone), []string{first, second, cartesiaFlushDone}; !slices.Equal(got, want) {
		t.Fatalf("first turn=%v want=%v", got, want)
	}
	requireNothingHeld(t, g)
	if got, want := provideAll(t, g, cartesiaFlushDone), []string{cartesiaFlushDone}; !slices.Equal(got, want) {
		t.Fatalf("empty turn=%v want=%v", got, want)
	}
	if got, want := provideAll(t, g, third, cartesiaDone), []string{third, cartesiaDone}; !slices.Equal(got, want) {
		t.Fatalf("last turn=%v want=%v", got, want)
	}
	requireNothingHeld(t, g)
	// Each segment, then the utterance; a single segment is its own utterance.
	if want := []string{"How are", " you?", "How are you?", "Fine."}; !slices.Equal(*seen, want) {
		t.Fatalf("checked=%q want=%q", *seen, want)
	}
}

func TestSpeechGuardrailCartesiaTranscriptionChecksJoinedSegments(t *testing.T) {
	for _, segments := range [][]string{{"pro", "hibited"}, {"pro", "hib", "ited"}} {
		for _, end := range []string{cartesiaFlushDone, cartesiaDone} {
			g, seen := speechInspector(t, "cartesia", "post")
			for _, segment := range segments {
				if got := provideAll(t, g, cartesiaFinal(segment)); len(got) != 0 {
					t.Fatalf("segment released before the utterance was checked: %v", got)
				}
			}
			frames, err := g.Provider(websocket.TextMessage, []byte(end))
			if len(frames) != 0 || err == nil || err.Error() != "realtime_guardrail_blocked" {
				t.Fatalf("segments %q: frames=%v err=%v", segments, frames, err)
			}
			if want := append(slices.Clone(segments), "prohibited"); !slices.Equal(*seen, want) {
				t.Fatalf("checked=%q want=%q", *seen, want)
			}
			requireNothingHeld(t, g)
		}
	}
}

func TestSpeechGuardrailCartesiaTranscriptionChecksSegmentOnArrival(t *testing.T) {
	g, _ := speechInspector(t, "cartesia", "post")
	provideAll(t, g, cartesiaFinal("hello "))
	frames, err := g.Provider(websocket.TextMessage, []byte(cartesiaFinal("prohibited")))
	if len(frames) != 0 || err == nil || err.Error() != "realtime_guardrail_blocked" {
		t.Fatalf("frames=%v err=%v", frames, err)
	}
	requireNothingHeld(t, g)
}

func TestSpeechGuardrailCartesiaTranscriptionUnsupportedEvents(t *testing.T) {
	for _, event := range []string{
		`{"type":"unknown","request_id":"r"}`,
		`{"request_id":"r"}`,
		`{"type":"flush_done","text":"extra"}`,
		`{"type":"flush_done","text":["extra"]}`,
		`{"type":"flush_done","transcript":"extra"}`,
		`{"type":"done","text":"extra"}`,
		`{"type":"done","words":[{"word":"extra","start":0,"end":1}]}`,
		`{"type":"done","words":["extra"],"Words":[]}`,
		`{"type":"error","message":"failed","text":"extra"}`,
		`{"type":"done","meta":{"text":"unexpected"}}`,
		`{"type":"flush_done","items":[{"transcript":"x"}]}`,
		`{"type":"done","meta":{"items":[[{"words":[{"word":"x"}]}]]}}`,
		`{"type":"error","message":"failed","details":{"text":{"value":"x"}}}`,
		`{"type":"done"," text":"x"}`,
		`{"type":"flush_done"," text":"unexpected"}`,
		`{"type":"done","meta":{"\tWords ":["x"]}}`,
	} {
		t.Run(event, func(t *testing.T) {
			g, seen := speechInspector(t, "cartesia", "post")
			provideAll(t, g, cartesiaFinal("hello"))
			frames, err := g.Provider(websocket.TextMessage, []byte(event))
			if len(frames) != 0 || err == nil || err.Error() != "realtime_guardrail_unsupported" {
				t.Fatalf("frames=%v err=%v", frames, err)
			}
			if !slices.Equal(*seen, []string{"hello"}) {
				t.Fatalf("checked=%q", *seen)
			}
		})
	}
}

func TestSpeechGuardrailCartesiaTranscriptionControlFields(t *testing.T) {
	for _, event := range []string{
		`{"type":"flush_done","text":"","is_final":true}`,
		`{"type":"flush_done","text":null,"words":[]}`,
		`{"type":"done","languages":[{"language":"en","confidence":0.9}]}`,
		`{"type":"done","meta":{"text":""," transcript":null,"words":[]},"items":[{"text":{}}]}`,
		`{"type":"flush_done","context":"text","labels":["transcript","words"]}`,
	} {
		g, _ := speechInspector(t, "cartesia", "post")
		final := cartesiaFinal("hello")
		if got, want := provideAll(t, g, final, event), []string{final, event}; !slices.Equal(got, want) {
			t.Fatalf("released=%v want=%v", got, want)
		}
	}
}

func TestSpeechGuardrailCartesiaTranscriptionErrorShapes(t *testing.T) {
	// The error events documented across Cartesia API versions.
	for _, event := range []string{
		`{"type":"error","error":"Invalid model: not a valid model ID.","request_id":"r"}`,
		`{"type":"error","message":"Invalid model: not a valid model ID.","code":400,"request_id":"r"}`,
		`{"type":"error","done":true,"status_code":429,"error_code":null,"title":"Too many requests","message":"limit exceeded","doc_url":"https://docs.cartesia.ai","request_id":"r","context_id":"c"}`,
	} {
		g, _ := speechInspector(t, "cartesia", "post")
		if got, want := provideAll(t, g, cartesiaFinal("hello"), event), []string{event}; !slices.Equal(got, want) {
			t.Fatalf("released=%v want=%v", got, want)
		}
		requireNothingHeld(t, g)
	}
}

func TestSpeechGuardrailCartesiaTranscriptionDepthBound(t *testing.T) {
	nested := func(depth int, value string) []byte {
		return []byte(strings.Repeat(`{"a":`, depth) + value + strings.Repeat("}", depth))
	}
	for _, tc := range []struct {
		name  string
		event []byte
		want  bool
	}{
		{"at the bound", nested(maxGuardrailDepth, `0`), false},
		{"text at the bound", nested(maxGuardrailDepth-1, `{"text":"x"}`), true},
		{"past the bound", nested(maxGuardrailDepth+1, `0`), true},
	} {
		if got := carriesTranscript(tc.event); got != tc.want {
			t.Errorf("%s: got %v want %v", tc.name, got, tc.want)
		}
		if refused := validateSpeechJSON(tc.event) != nil; refused != (tc.name == "past the bound") {
			t.Errorf("%s: validateSpeechJSON refused=%v", tc.name, refused)
		}
	}
}

func TestSpeechGuardrailCartesiaTranscriptionErrorDiscardsHeldText(t *testing.T) {
	g, seen := speechInspector(t, "cartesia", "post")
	vendorErr := `{"type":"error","error_code":"invalid","status_code":400,"title":"Invalid","message":"bad config"}`
	if got, want := provideAll(t, g, cartesiaFinal("one"), cartesiaFinal("two"), vendorErr), []string{vendorErr}; !slices.Equal(got, want) {
		t.Fatalf("released=%v want=%v", got, want)
	}
	requireNothingHeld(t, g)
	next := cartesiaFinal("three")
	if got, want := provideAll(t, g, next, cartesiaFlushDone), []string{next, cartesiaFlushDone}; !slices.Equal(got, want) {
		t.Fatalf("next turn=%v want=%v", got, want)
	}
	if want := []string{"one", "two", "three"}; !slices.Equal(*seen, want) {
		t.Fatalf("checked=%q want=%q", *seen, want)
	}
}

func TestSpeechGuardrailCartesiaTranscriptionFrameBound(t *testing.T) {
	for _, tc := range []struct {
		name string
		end  string
		want string
	}{
		{"flush_done at the bound", cartesiaFlushDone, ""},
		{"transcript past the bound", cartesiaFinal("a"), "realtime_guardrail_unsupported"},
	} {
		t.Run(tc.name, func(t *testing.T) {
			g, _ := speechInspector(t, "cartesia", "post")
			for i := 0; i < maxGuardrailFrames; i++ {
				if got := provideAll(t, g, cartesiaFinal("a")); len(got) != 0 {
					t.Fatalf("transcript %d released early", i)
				}
			}
			frames, err := g.Provider(websocket.TextMessage, []byte(tc.end))
			if tc.want != "" {
				if len(frames) != 0 || err == nil || err.Error() != tc.want {
					t.Fatalf("frames=%d err=%v want=%s", len(frames), err, tc.want)
				}
				return
			}
			if err != nil || len(frames) != maxGuardrailFrames+1 {
				t.Fatalf("frames=%d err=%v want=%d", len(frames), err, maxGuardrailFrames+1)
			}
			requireNothingHeld(t, g)
		})
	}
}

func TestSpeechGuardrailCartesiaTranscriptionByteBound(t *testing.T) {
	// One such event fits the bound (frame plus text); two in one utterance do not.
	large := cartesiaFinal(strings.Repeat("a", 400<<10))
	g, _ := speechInspector(t, "cartesia", "post")
	for i := 0; i < 3; i++ {
		if got := provideAll(t, g, large, cartesiaFlushDone); len(got) != 2 {
			t.Fatalf("turn %d released %d frames, want 2", i, len(got))
		}
		requireNothingHeld(t, g)
	}
	provideAll(t, g, large)
	frames, err := g.Provider(websocket.TextMessage, []byte(large))
	if len(frames) != 0 || err == nil || err.Error() != "realtime_guardrail_unsupported" {
		t.Fatalf("frames=%d err=%v", len(frames), err)
	}
}
