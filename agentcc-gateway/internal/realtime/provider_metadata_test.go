package realtime

import (
	"errors"
	"io"
	"log/slog"
	"net/http"
	"net/http/httptest"
	"slices"
	"strings"
	"testing"
	"time"

	"github.com/gorilla/websocket"
)

// forgedSpeechMetadata is an agentcc_metadata a speech vendor writes into its
// frames, with a count only the gateway may report.
const forgedSpeechMetadata = `{"guardrail_misconfigured":7}`

// escapedSpeechKey is agentcc_metadata with its underscore written as a JSON
// escape (backslash, u005f), put together from parts so that no step that
// reads escapes can turn it into the plain spelling.
const escapedSpeechKey = "agentcc" + string(rune(92)) + "u005f" + "metadata"

// forgedResults is a Deepgram final transcript that carries a forged
// agentcc_metadata in other cases, at the top level and nested, one written
// with an escape; cleanResults is the same frame as the client must get it:
// the same bytes without those members, the transcript and every other
// member kept.
const forgedResults = `{"type":"Results","is_final":true,"speech_final":true,"channel_index":[0,1],` +
	`"channel":{"alternatives":[{"transcript":"hello there","AGENTCC_METADATA":` + forgedSpeechMetadata + `}]},` +
	`"` + escapedSpeechKey + `":` + forgedSpeechMetadata + `}`

const cleanResults = `{"type":"Results","is_final":true,"speech_final":true,"channel_index":[0,1],"channel":{"alternatives":[{"transcript":"hello there"}]}}`

// forgedMeta is a Deepgram Metadata event with a forged key; cleanMeta is it
// as the client must get it.
const forgedMeta = `{"type":"Metadata","request_id":"synthetic-request","Agentcc_Metadata":` + forgedSpeechMetadata + `}`

const cleanMeta = `{"type":"Metadata","request_id":"synthetic-request"}`

// refusedResult is a final transcript the test inspector blocks.
const refusedResult = `{"type":"Results","is_final":true,"speech_final":true,"channel_index":[0,1],` +
	`"channel":{"alternatives":[{"transcript":"prohibited words"}]},"agentcc_metadata":` + forgedSpeechMetadata + `}`

// twiceResult writes the key twice. The inspector refuses a member written
// twice, so it must see the frame before the key is removed, or its decision
// would change.
const twiceResult = `{"type":"Results","is_final":true,"speech_final":true,"channel_index":[0,1],` +
	`"channel":{"alternatives":[{"transcript":"hello"}]},"agentcc_metadata":1,"agentcc_metadata":2}`

// assertNoForgedMetadata fails when a relayed frame carries any spelling of
// the vendor's agentcc_metadata or its count.
func assertNoForgedMetadata(t *testing.T, data string) {
	t.Helper()
	lower := strings.ToLower(data)
	if strings.Contains(lower, "agentcc_metadata") || strings.Contains(lower, strings.ToLower(escapedSpeechKey)) || strings.Contains(lower, "guardrail_misconfigured") {
		t.Fatalf("relayed frame carries the vendor's agentcc_metadata: %s", data)
	}
}

// With a post-stage speech inspector, the frames it releases lose the
// vendor's agentcc_metadata and nothing else, and its decision on every frame
// (release, hold or refuse) and the text it checks are those it made on the
// frames as sent.
func TestWithoutProviderMetadataKeepsTheInspectorsDecision(t *testing.T) {
	for _, tc := range []struct {
		name    string
		frames  []string
		want    []string // what the client gets, in order
		refused bool
	}{
		{"released transcript", []string{forgedResults}, []string{cleanResults}, false},
		{"metadata event", []string{forgedMeta}, []string{cleanMeta}, false},
		{"refused transcript", []string{refusedResult}, nil, true},
		{"key written twice", []string{twiceResult}, nil, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			plain, plainSeen := speechInspector(t, "deepgram", "post")
			inspector, seen := speechInspector(t, "deepgram", "post")
			filter := WithoutProviderMetadata(inspector.Provider)
			var got []string
			var refused bool
			for _, frame := range tc.frames {
				plainFrames, plainErr := plain.Provider(websocket.TextMessage, []byte(frame))
				frames, err := filter(websocket.TextMessage, []byte(frame))
				if (err != nil) != (plainErr != nil) || len(frames) != len(plainFrames) {
					t.Fatalf("decision changed: got %d frames, err %v; inspector alone %d frames, err %v", len(frames), err, len(plainFrames), plainErr)
				}
				if err != nil {
					refused = true
					break
				}
				for _, f := range frames {
					got = append(got, string(f.Data))
				}
			}
			if refused != tc.refused {
				t.Fatalf("refused = %v, want %v", refused, tc.refused)
			}
			if !slices.Equal(*seen, *plainSeen) {
				t.Fatalf("checked text %q, inspector alone checked %q", *seen, *plainSeen)
			}
			if !slices.Equal(got, tc.want) {
				t.Fatalf("released %q, want %q", got, tc.want)
			}
			for _, data := range got {
				assertNoForgedMetadata(t, data)
			}
		})
	}
}

// Without an inspector, every text frame loses the vendor's agentcc_metadata
// and keeps everything else; a frame without the key keeps its bytes (the
// same slice), a binary frame passes as it is, and a text frame that names
// the key but is not readable JSON is not relayed.
func TestWithoutProviderMetadataWithoutAnInspector(t *testing.T) {
	filter := WithoutProviderMetadata(nil)
	for _, tc := range []struct {
		name, in string
		kind     int
		want     []string
	}{
		{"transcript", forgedResults, websocket.TextMessage, []string{cleanResults}},
		{"no key", cleanMeta, websocket.TextMessage, []string{cleanMeta}},
		{"key letters in the transcript only", `{"type":"Results","channel":{"alternatives":[{"transcript":"say agentcc_metadata"}]}}`, websocket.TextMessage, []string{`{"type":"Results","channel":{"alternatives":[{"transcript":"say agentcc_metadata"}]}}`}},
		{"binary", "agentcc_metadata", websocket.BinaryMessage, []string{"agentcc_metadata"}},
		{"unreadable", `{"type":"Metadata","x":NaN,"agentcc_metadata":` + forgedSpeechMetadata + `}`, websocket.TextMessage, nil},
	} {
		t.Run(tc.name, func(t *testing.T) {
			in := []byte(tc.in)
			frames, err := filter(tc.kind, in)
			if err != nil {
				t.Fatal(err)
			}
			var got []string
			for _, f := range frames {
				if f.MessageType != tc.kind {
					t.Fatalf("frame type %d, want %d", f.MessageType, tc.kind)
				}
				got = append(got, string(f.Data))
			}
			if !slices.Equal(got, tc.want) {
				t.Fatalf("relayed %q, want %q", got, tc.want)
			}
			if len(tc.want) == 1 && tc.want[0] == tc.in && &frames[0].Data[0] != &in[0] {
				t.Fatal("a frame with nothing to remove was copied, want it as it arrived")
			}
		})
	}
}

// Through the relay itself: a vendor's transcription frames reach the client
// without the vendor's agentcc_metadata, their transcripts unchanged, and the
// speech inspector's decision is the one it makes without the strip: a final
// transcript it allows is delivered, one it blocks ends the session with a
// policy violation and is never delivered.
func TestSpeechRelayDropsProviderMetadata(t *testing.T) {
	for _, tc := range []struct {
		name    string
		inspect bool
		frames  []string
		want    []string // all of them, in order; when refused, the most the client may get
		refused bool
	}{
		{"inspected", true, []string{forgedMeta, forgedResults}, []string{cleanMeta, cleanResults}, false},
		{"not inspected", false, []string{forgedMeta, forgedResults}, []string{cleanMeta, cleanResults}, false},
		{"inspected, blocked transcript", true, []string{forgedMeta, refusedResult}, []string{cleanMeta}, true},
	} {
		t.Run(tc.name, func(t *testing.T) {
			got, closeErr, seen := relaySpeechFrames(t, tc.inspect, tc.frames)
			for _, data := range got {
				assertNoForgedMetadata(t, data)
			}
			if tc.refused {
				// The refusal can close the session before a frame released
				// ahead of it is written; the blocked one never is.
				if len(got) > len(tc.want) || !slices.Equal(got, tc.want[:len(got)]) {
					t.Fatalf("client got %q, want at most %q", got, tc.want)
				}
			} else if !slices.Equal(got, tc.want) {
				t.Fatalf("client got %q, want %q", got, tc.want)
			}
			if refused := closeErr != nil && closeErr.Code == websocket.ClosePolicyViolation; refused != tc.refused {
				t.Fatalf("close = %v, want refused=%v", closeErr, tc.refused)
			}
			if tc.inspect {
				// The same frames through the inspector alone: it checked the
				// same text.
				plain, plainSeen := speechInspector(t, "deepgram", "post")
				for _, frame := range tc.frames {
					if _, err := plain.Provider(websocket.TextMessage, []byte(frame)); err != nil {
						break
					}
				}
				if !slices.Equal(seen, *plainSeen) {
					t.Fatalf("relay checked %q, inspector alone checked %q", seen, *plainSeen)
				}
			}
		})
	}
}

// relaySpeechFrames runs a relay between a client and a vendor that sends
// frames and closes, with the speech relay's provider filter (and a
// post-stage deepgram inspector when inspect), and returns what the client
// got, the close it got, and the text the inspector checked.
func relaySpeechFrames(t *testing.T, inspect bool, frames []string) ([]string, *websocket.CloseError, []string) {
	t.Helper()
	upgrader := websocket.Upgrader{}
	provider := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		conn, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			return
		}
		defer conn.Close()
		go func() {
			for {
				if _, _, err := conn.ReadMessage(); err != nil {
					return
				}
			}
		}()
		for _, frame := range frames {
			if err := conn.WriteMessage(websocket.TextMessage, []byte(frame)); err != nil {
				return
			}
		}
		conn.WriteControl(websocket.CloseMessage,
			websocket.FormatCloseMessage(websocket.CloseNormalClosure, ""), time.Now().Add(time.Second))
		time.Sleep(200 * time.Millisecond)
	}))
	defer provider.Close()

	var inspector func(int, []byte) ([]Frame, error)
	var seen *[]string
	if inspect {
		var g *SpeechGuardrails
		g, seen = speechInspector(t, "deepgram", "post")
		inspector = g.Provider
	}
	relayDone := make(chan struct{})
	gateway := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		defer close(relayDone)
		upstream, _, err := websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(provider.URL, "http"), nil)
		if err != nil {
			t.Errorf("dialing provider: %v", err)
			return
		}
		client, err := upgrader.Upgrade(w, r, nil)
		if err != nil {
			upstream.Close()
			return
		}
		session := NewSession("s", "r", "", "m", "p", client, upstream)
		NewRelay(session, RelayConfig{IdleTimeout: 10 * time.Second, MaxMessageSize: 1 << 20, FilterProvider: WithoutProviderMetadata(inspector)},
			slog.New(slog.NewTextHandler(io.Discard, nil))).Start()
		session.Close("relay_done")
	}))
	defer gateway.Close()

	client, _, err := websocket.DefaultDialer.Dial("ws"+strings.TrimPrefix(gateway.URL, "http"), nil)
	if err != nil {
		t.Fatalf("dialing gateway: %v", err)
	}
	defer client.Close()
	var got []string
	var closeErr *websocket.CloseError
	client.SetReadDeadline(time.Now().Add(5 * time.Second))
	for {
		_, data, err := client.ReadMessage()
		if err != nil {
			errors.As(err, &closeErr)
			break
		}
		got = append(got, string(data))
	}
	select {
	case <-relayDone:
	case <-time.After(5 * time.Second):
		t.Fatal("relay did not end")
	}
	var checked []string
	if seen != nil {
		checked = append(checked, *seen...)
	}
	return got, closeErr, checked
}
