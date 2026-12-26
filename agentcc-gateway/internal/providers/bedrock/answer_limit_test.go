package bedrock

import (
	"bytes"
	"encoding/base64"
	"encoding/binary"
	"errors"
	"hash/crc32"
	"io"
	"runtime"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/answer"
)

func TestAMessageWithoutTheStatedBytesTakesNoMemoryForThem(t *testing.T) {
	prelude := func(total, headers uint32) []byte {
		b := binary.BigEndian.AppendUint32(nil, total)
		b = binary.BigEndian.AppendUint32(b, headers)
		return binary.BigEndian.AppendUint32(b, crc32.ChecksumIEEE(b))
	}
	for _, tt := range []struct {
		name           string
		total, headers uint32
		want           error
	}{
		{"payload above the limit", 1 << 31, 0, answer.ErrTooLarge},
		{"headers above the limit", 1 << 31, 1<<31 - 16, answer.ErrTooLarge},
		{"headers longer than the message", 100, 1 << 31, answer.ErrTooLarge},
		{"payload that does not come", maxEventStreamMessage, 0, io.ErrUnexpectedEOF},
		{"headers that do not come", maxEventStreamMessage, maxEventStreamMessage - 16, io.ErrUnexpectedEOF},
	} {
		t.Run(tt.name, func(t *testing.T) {
			var before, after runtime.MemStats
			runtime.ReadMemStats(&before)
			_, err := readEventStreamMessage(io.MultiReader(bytes.NewReader(prelude(tt.total, tt.headers)), strings.NewReader("abc")))
			runtime.ReadMemStats(&after)
			if !errors.Is(err, tt.want) {
				t.Errorf("error %v, want %v", err, tt.want)
			}
			if took := after.TotalAlloc - before.TotalAlloc; took > 1<<20 {
				t.Errorf("took %d bytes", took)
			}
		})
	}
}

func TestAMessageUpToTheLimitIsRead(t *testing.T) {
	payload := []byte(`{"a":"` + strings.Repeat("x", 20<<20) + `"}`)
	msg, err := readEventStreamMessage(bytes.NewReader(buildTestEventStreamFrame("chunk", payload)))
	if err != nil || !bytes.Equal(msg.Payload, payload) || msg.Headers[":event-type"] != "chunk" {
		t.Fatalf("%v", err)
	}
}

// A chunk carries its event as base64, so the entries are counted in what comes out.
func TestAStreamEventOfTooManyEntriesIsNotDecoded(t *testing.T) {
	entries := `{"type":"x","unknown":[` + strings.Repeat("1,", 600_000) + `1]}`
	if _, err := readEventStreamMessage(bytes.NewReader(buildTestEventStreamFrame("contentBlockDelta", []byte(entries)))); !errors.Is(err, answer.ErrTooManyEntries) {
		t.Errorf("as it is: %v", err)
	}
	msg, err := readEventStreamMessage(bytes.NewReader(buildTestEventStreamFrame("chunk", []byte(`{"bytes":"`+base64.StdEncoding.EncodeToString([]byte(entries))+`"}`))))
	if err != nil {
		t.Fatal(err)
	}
	if _, _, err := newBedrockStreamState("m").parseStreamPayload(msg); !errors.Is(err, answer.ErrTooManyEntries) {
		t.Errorf("as base64: %v", err)
	}
}
