package server

import (
	"errors"
	"testing"
	"time"
)

func makeHTTP2Frame(typ, flags byte, streamID uint32, payloadLen int) []byte {
	frame := make([]byte, http2FrameHeader+payloadLen)
	frame[0] = byte(payloadLen >> 16)
	frame[1] = byte(payloadLen >> 8)
	frame[2] = byte(payloadLen)
	frame[3] = typ
	frame[4] = flags
	frame[5] = byte(streamID >> 24)
	frame[6] = byte(streamID >> 16)
	frame[7] = byte(streamID >> 8)
	frame[8] = byte(streamID)
	return frame
}

func TestFrameGuardConnCapsRapidResetFrames(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	c := &frameGuardConn{
		preface: len(http2ClientPreface),
		streams: map[uint32]int64{},
		now:     func() time.Time { return now },
	}
	if err := c.observe([]byte(http2ClientPreface)); err != nil {
		t.Fatalf("preface failed: %v", err)
	}
	var gotErr error
	for i := 1; i <= maxConnRSTFrames+5; i++ {
		sid := uint32(2*i - 1)
		if err := c.observe(makeHTTP2Frame(http2FrameRST, 0, sid, 4)); err != nil {
			gotErr = err
			break
		}
	}
	if !errors.Is(gotErr, errRapidReset) {
		t.Fatalf("expected errRapidReset after >%d rapid RST_STREAM frames, got %v", maxConnRSTFrames, gotErr)
	}
}

func TestFrameGuardConnAllowsSpacedDeadlineCancels(t *testing.T) {
	now := time.Unix(1_700_000_000, 0)
	c := &frameGuardConn{
		preface: len(http2ClientPreface),
		streams: map[uint32]int64{},
		now:     func() time.Time { return now },
	}
	if err := c.observe([]byte(http2ClientPreface)); err != nil {
		t.Fatalf("preface failed: %v", err)
	}
	// Simulate a 30-minute connection under intermittent overload: 1,000 deadline
	// cancels spaced across 1,500 seconds (below rstRefillPerSec), including
	// small DATA frames sent before cancellation.
	for i := 1; i <= 1000; i++ {
		sid := uint32(2*i - 1)
		if err := c.observe(makeHTTP2Frame(http2FrameData, 0, sid, 64)); err != nil {
			t.Fatalf("call %d DATA failed: %v", i, err)
		}
		if err := c.observe(makeHTTP2Frame(http2FrameRST, 0, sid, 4)); err != nil {
			t.Fatalf("call %d spaced RST_STREAM failed: %v", i, err)
		}
		now = now.Add(1500 * time.Millisecond)
	}
	if c.openSmallFrames != 0 {
		t.Fatalf("openSmallFrames = %d after all canceled streams ended, want 0", c.openSmallFrames)
	}
}

func TestFrameGuardConnCapsUnendedSmallDataFramesAcrossManyStreams(t *testing.T) {
	c := &frameGuardConn{
		preface: len(http2ClientPreface),
		streams: map[uint32]int64{},
	}
	if err := c.observe([]byte(http2ClientPreface)); err != nil {
		t.Fatalf("preface failed: %v", err)
	}
	var gotErr error
	for i := 1; i <= maxConnSmallFrames+5; i++ {
		sid := uint32(2*i - 1)
		// Never send END_STREAM so streams stay open and force eviction.
		if err := c.observe(makeHTTP2Frame(http2FrameData, 0, sid, 1)); err != nil {
			gotErr = err
			break
		}
	}
	if !errors.Is(gotErr, errSmallFrames) {
		t.Fatalf("expected errSmallFrames after >%d unended small DATA frames across streams, got %v", maxConnSmallFrames, gotErr)
	}
}

func TestFrameGuardConnAllowsThousandsOfNormalSmallCalls(t *testing.T) {
	c := &frameGuardConn{
		preface: len(http2ClientPreface),
		streams: map[uint32]int64{},
	}
	if err := c.observe([]byte(http2ClientPreface)); err != nil {
		t.Fatalf("preface failed: %v", err)
	}
	// Simulate a long-lived exporter making 4,000 normal small RPCs on one
	// connection, half-closing via either DATA(END_STREAM) or HEADERS(END_STREAM).
	for i := 1; i <= 4000; i++ {
		sid := uint32(2*i - 1)
		if err := c.observe(makeHTTP2Frame(http2FrameData, 0, sid, 128)); err != nil {
			t.Fatalf("normal call %d small DATA failed: %v", i, err)
		}
		if i%2 == 0 {
			if err := c.observe(makeHTTP2Frame(http2FrameData, http2FlagEndStream, sid, 0)); err != nil {
				t.Fatalf("normal call %d DATA END_STREAM failed: %v", i, err)
			}
		} else {
			if err := c.observe(makeHTTP2Frame(http2FrameHeaders, http2FlagEndStream, sid, 8)); err != nil {
				t.Fatalf("normal call %d HEADERS END_STREAM failed: %v", i, err)
			}
		}
	}
	if c.openSmallFrames != 0 {
		t.Fatalf("openSmallFrames = %d after 4,000 completed calls, want 0", c.openSmallFrames)
	}
	if len(c.streams) != 0 || len(c.streamSmall) != 0 {
		t.Fatalf("leaked stream state after 4,000 completed calls: streams=%d streamSmall=%d", len(c.streams), len(c.streamSmall))
	}
}
