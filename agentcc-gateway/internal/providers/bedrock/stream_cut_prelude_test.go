package bedrock

import (
	"bytes"
	"errors"
	"io"
	"testing"
)

// A stream can only end between two messages. One that ends within the first 8
// bytes of a message was cut.
func TestReadEventStreamMessage_CutPrelude(t *testing.T) {
	frame := buildTestEventStreamFrame("chunk", []byte(`{}`))
	for n := 1; n < 8; n++ {
		if msg, err := readEventStreamMessage(bytes.NewReader(frame[:n])); msg != nil || !errors.Is(err, io.ErrUnexpectedEOF) {
			t.Errorf("after %d bytes: message %v, error %v, want %v", n, msg, err, io.ErrUnexpectedEOF)
		}
	}

	r := bytes.NewReader(frame)
	if msg, err := readEventStreamMessage(r); msg == nil || err != nil {
		t.Fatalf("whole message: %v, error %v", msg, err)
	}
	if msg, err := readEventStreamMessage(r); msg != nil || err != nil {
		t.Errorf("end after a whole message: %v, error %v, want neither", msg, err)
	}
}
