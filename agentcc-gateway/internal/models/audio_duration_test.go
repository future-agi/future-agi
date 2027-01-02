package models

import (
	"encoding/binary"
	"testing"
)

func TestNewTranscriptionResponseExtractsAudioSeconds(t *testing.T) {
	tests := []struct {
		name        string
		body        string
		contentType string
		wantText    string
		wantSeconds float64
	}{
		{
			name:        "usage seconds preferred over duration",
			body:        `{"text":"hello","duration":10.5,"usage":{"type":"duration","seconds":12.25}}`,
			contentType: "application/json",
			wantText:    "hello",
			wantSeconds: 12.25,
		},
		{
			name:        "verbose_json duration extracted when usage absent",
			body:        `{"text":"translated","duration":45.5}`,
			contentType: "application/json; charset=utf-8",
			wantText:    "translated",
			wantSeconds: 45.5,
		},
		{
			name:        "plain json without duration leaves AudioSeconds zero",
			body:        `{"text":"plain"}`,
			contentType: "application/json",
			wantText:    "plain",
			wantSeconds: 0,
		},
		{
			name:        "negative or zero duration ignored",
			body:        `{"text":"bad","duration":-5,"usage":{"seconds":0}}`,
			contentType: "application/json",
			wantText:    "bad",
			wantSeconds: 0,
		},
		{
			name:        "plain text response leaves AudioSeconds zero",
			body:        "raw transcript",
			contentType: "text/plain",
			wantText:    "raw transcript",
			wantSeconds: 0,
		},
	}

	for _, tc := range tests {
		t.Run(tc.name, func(t *testing.T) {
			resp, err := NewTranscriptionResponse([]byte(tc.body), tc.contentType)
			if err != nil {
				t.Fatalf("NewTranscriptionResponse() error = %v", err)
			}
			if resp.Text != tc.wantText {
				t.Errorf("Text = %q, want %q", resp.Text, tc.wantText)
			}
			if resp.AudioSeconds != tc.wantSeconds {
				t.Errorf("AudioSeconds = %v, want %v", resp.AudioSeconds, tc.wantSeconds)
			}
			if string(resp.Body) != tc.body {
				t.Errorf("Body = %q, want %q", string(resp.Body), tc.body)
			}
		})
	}
}

func TestWAVDurationSecondsRejectsSpoofedTrailingDataAndNonPCM(t *testing.T) {
	// Valid 10s 16kHz 16-bit mono PCM WAV = 320,000 data bytes.
	buildWAV := func(audioFormat uint16, dataSize uint32, trailing []byte) []byte {
		buf := make([]byte, 44+dataSize)
		copy(buf[0:4], "RIFF")
		copy(buf[8:12], "WAVE")
		copy(buf[12:16], "fmt ")
		binary.LittleEndian.PutUint32(buf[16:20], 16)
		binary.LittleEndian.PutUint16(buf[20:22], audioFormat)
		binary.LittleEndian.PutUint16(buf[22:24], 1)     // mono
		binary.LittleEndian.PutUint32(buf[24:28], 16000) // 16kHz
		binary.LittleEndian.PutUint32(buf[28:32], 32000) // byteRate
		binary.LittleEndian.PutUint16(buf[32:34], 2)     // blockAlign
		binary.LittleEndian.PutUint16(buf[34:36], 16)    // bitsPerSample
		copy(buf[36:40], "data")
		binary.LittleEndian.PutUint32(buf[40:44], dataSize)
		buf = append(buf, trailing...)
		binary.LittleEndian.PutUint32(buf[4:8], uint32(len(buf)-8))
		return buf
	}

	// Valid PCM (1) and IEEE float (3) still work.
	if secs, ok := WAVDurationSeconds(buildWAV(1, 32000, nil)); !ok || secs < 0.99 || secs > 1.01 {
		t.Fatalf("valid PCM WAV: secs=%v ok=%v, want ~1.0 true", secs, ok)
	}
	floatWAV := buildWAV(3, 64000, nil)
	binary.LittleEndian.PutUint16(floatWAV[32:34], 4)
	binary.LittleEndian.PutUint16(floatWAV[34:36], 32)
	if secs, ok := WAVDurationSeconds(floatWAV); !ok || secs < 0.99 || secs > 1.01 {
		t.Fatalf("valid IEEE float WAV: secs=%v ok=%v, want ~1.0 true", secs, ok)
	}

	// P1-9a: Spoofed trailing 2-byte "data" chunk MUST be rejected (not overwrite dataSize to 2 bytes!).
	trailing := make([]byte, 10)
	copy(trailing[0:4], "data")
	binary.LittleEndian.PutUint32(trailing[4:8], 2)
	spoofed := buildWAV(1, 320000, trailing)
	if secs, ok := WAVDurationSeconds(spoofed); ok {
		t.Fatalf("P1-9: spoofed trailing 2-byte data chunk must return ok=false, got secs=%v ok=true", secs)
	}

	// P1-9b: Non-PCM/non-IEEE-float format codes (e.g. ADPCM=2, MP3=85) MUST be rejected.
	for _, fmtCode := range []uint16{2, 6, 7, 85, 0xFFFE} {
		if secs, ok := WAVDurationSeconds(buildWAV(fmtCode, 32000, nil)); ok {
			t.Fatalf("P1-9: non-PCM format %d must return ok=false, got secs=%v ok=true", fmtCode, secs)
		}
	}
}
