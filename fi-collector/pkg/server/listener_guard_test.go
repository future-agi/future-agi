package server

import (
	"errors"
	"testing"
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
	c := &frameGuardConn{
		preface: len(http2ClientPreface),
		streams: map[uint32]int64{},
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
		t.Fatalf("expected errRapidReset after >%d RST_STREAM frames, got %v", maxConnRSTFrames, gotErr)
	}
}

func TestFrameGuardConnCapsSmallDataFramesAcrossManyStreams(t *testing.T) {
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
		if err := c.observe(makeHTTP2Frame(http2FrameData, 0, sid, 1)); err != nil {
			gotErr = err
			break
		}
	}
	if !errors.Is(gotErr, errSmallFrames) {
		t.Fatalf("expected errSmallFrames after >%d small DATA frames across streams, got %v", maxConnSmallFrames, gotErr)
	}
}
