package bedrock

import (
	"bytes"
	"context"
	"encoding/base64"
	"encoding/binary"
	"encoding/json"
	"hash/crc32"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/futureagi/agentcc-gateway/internal/models"
)

func encodeChunkEventFrame(payload []byte) []byte {
	var hdr bytes.Buffer
	writeStrHeader := func(name, val string) {
		hdr.WriteByte(byte(len(name)))
		hdr.WriteString(name)
		hdr.WriteByte(7) // string header type
		_ = binary.Write(&hdr, binary.BigEndian, uint16(len(val)))
		hdr.WriteString(val)
	}
	writeStrHeader(":message-type", "event")
	writeStrHeader(":event-type", "chunk")

	headersBytes := hdr.Bytes()
	totalLen := uint32(8 + 4 + len(headersBytes) + len(payload) + 4)

	var frame bytes.Buffer
	_ = binary.Write(&frame, binary.BigEndian, totalLen)
	_ = binary.Write(&frame, binary.BigEndian, uint32(len(headersBytes)))
	preludeCRC := crc32.ChecksumIEEE(frame.Bytes())
	_ = binary.Write(&frame, binary.BigEndian, preludeCRC)
	frame.Write(headersBytes)
	frame.Write(payload)
	msgCRC := crc32.ChecksumIEEE(frame.Bytes())
	_ = binary.Write(&frame, binary.BigEndian, msgCRC)
	return frame.Bytes()
}

func wrapChunkBytes(inner string) []byte {
	b, _ := json.Marshal(map[string]string{
		"bytes": base64.StdEncoding.EncodeToString([]byte(inner)),
	})
	return encodeChunkEventFrame(b)
}

func TestBedrockMalformedChunkTerminatesStreamWithError(t *testing.T) {
	const secretMarker = "SYNTH_BEDROCK_PAYLOAD_SECRET_991"

	cases := []struct {
		name     string
		badFrame []byte
	}{
		{
			name:     "invalid_chunk_envelope_json",
			badFrame: encodeChunkEventFrame([]byte(`{"bytes": not-json ` + secretMarker)),
		},
		{
			name:     "invalid_inner_event_json",
			badFrame: wrapChunkBytes(`{"type":"content_block_delta", broken ` + secretMarker),
		},
		{
			name:     "empty_chunk_bytes",
			badFrame: encodeChunkEventFrame([]byte(`{"bytes":""}`)),
		},
	}

	for _, tc := range cases {
		t.Run(tc.name, func(t *testing.T) {
			var body bytes.Buffer
			body.Write(wrapChunkBytes(`{"type":"message_start","message":{"id":"msg_1","model":"anthropic.claude","usage":{"input_tokens":10,"output_tokens":1}}}`))
			body.Write(tc.badFrame)
			body.Write(wrapChunkBytes(`{"type":"message_stop"}`))

			server := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
				w.Header().Set("Content-Type", "application/vnd.amazon.eventstream")
				w.WriteHeader(http.StatusOK)
				_, _ = w.Write(body.Bytes())
			}))
			defer server.Close()

			p := newTestProvider(t, server.URL)
			defer p.Close()

			req := &models.ChatCompletionRequest{
				Model: "anthropic.claude-3-5-sonnet-20241022-v2:0",
				Messages: []models.Message{
					{Role: "user", Content: json.RawMessage(`"hello"`)},
				},
				Stream: true,
			}

			chunks, errs := p.StreamChatCompletion(context.Background(), req)
			for range chunks {
			}

			var streamErr error
			for err := range errs {
				if err != nil {
					streamErr = err
				}
			}
			if streamErr == nil {
				t.Fatalf("expected terminal stream error for %s, got nil", tc.name)
			}
			if strings.Contains(streamErr.Error(), secretMarker) {
				t.Errorf("error message echoed raw payload marker: %q", streamErr.Error())
			}
		})
	}
}
