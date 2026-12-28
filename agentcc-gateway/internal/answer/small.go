package answer

import (
	"net/http"

	"github.com/futureagi/agentcc-gateway/internal/room"
)

const (
	// smallAnswer is the largest text that takes its memory from the room for small answers.
	smallAnswer = 256 << 10

	// smallUnknown is the same for a text of unknown length over HTTP/1.1, on a bounded
	// connection (Near). Where the buffer can grow, no such text is small: the kernel lets
	// the connection hold more of a text that waits, once more has been read from it, and no
	// room counts that.
	smallUnknown = 128 << 10

	// smallAnswerWork is the most that the work on one such answer gets there. A text with
	// many small values needs more, and gets it from the room for all.
	smallAnswerWork = 8 * smallAnswer
)

// KeepSmall gives small answers small bytes of their own, for their texts and for the work
// on them, so that they do not wait behind the large ones of the same caller. A text that
// proves to be large leaves this room at once. What has arrived of it moves to a room of
// begun bytes until it gets its place among the large ones. Nobody waits for these two
// rooms: what finds no place there goes on as before. So an answer can hold a part of them
// while it waits for the other memory. One caller leaves a quarter of each for the others.
// Call it before the first answer.
func (m *Memory) KeepSmall(small, begun int64) {
	m.small, m.begun = room.New(small, small/4), room.New(begun, begun/4)
}

// lengthOf is the length of the text of resp, or less than 0 when it is not known.
func lengthOf(resp *http.Response) int64 {
	if resp.Uncompressed {
		return -1
	}
	return resp.ContentLength
}

// mostSmall is the largest text of resp that is a small answer, for a text of this length.
// SmallText is what every answer may read before it waits.
func mostSmall(resp *http.Response, length int64) int64 {
	switch {
	case length >= 0 || resp.ProtoMajor == 2:
		return smallAnswer
	case isBounded(resp):
		return smallUnknown
	}
	return SmallText
}

// start is what an answer holds before it is known to be large. The zero value holds
// nothing and gets nothing.
type start struct {
	memory *Memory
	caller string
	most   int64       // the largest text that is small
	small  bool        // it has not left the room for small answers; once it has, it stays out
	share  *room.Share // in that room, or in the one for begun texts after it has left
}

func (h *holder) newStart(most int64) start {
	return start{memory: h.memory, caller: h.caller, most: most, small: h.memory != nil && h.memory.small != nil}
}

func (s *start) held() int64 {
	if s.share == nil {
		return 0
	}
	return s.share.Held()
}

// grow makes the start hold n bytes as a small answer, and reports whether they fit.
func (s *start) grow(n int64) bool {
	if !s.small {
		return false
	}
	if s.share == nil {
		s.share = s.memory.small.Share(s.caller)
	}
	return s.share.Grow(n)
}

// leave ends the time as a small answer. What the start holds moves to the room for begun
// texts, or stays where it is when that is full, until close.
func (s *start) leave() {
	if !s.small {
		return
	}
	s.small = false
	if n := s.held(); n > 0 {
		if begun := s.memory.begun.Share(s.caller); begun.Grow(n) {
			s.share.Close()
			s.share = begun
		}
	}
}

// work makes the start hold n bytes for the work on its text, and hands its share over.
// It is nil when they do not fit.
func (s *start) work(n int64) *room.Share {
	if n > smallAnswerWork || !s.grow(n) {
		return nil
	}
	share := s.share
	s.share = nil
	return share
}

// close gives back what the start holds.
func (s *start) close() {
	if s.share != nil {
		s.share.Close()
		s.share = nil
	}
}
