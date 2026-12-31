package server

import (
	"bytes"
	"compress/flate"
	"errors"
	"io"
	"sync"
	"sync/atomic"
)

// heldMemory counts what the full blocks of all held streams take together.
type heldMemory struct {
	packOver int64 // while they take more, a block that gets full is packed; 0 packs none
	taken    atomic.Int64
}

func (m *heldMemory) short() bool { return m.packOver > 0 && m.taken.Load() > m.packOver }

// heldBlockSize is how many bytes of a stream a full block has.
const heldBlockSize = 64 << 10

type heldBlock struct {
	data   []byte
	packed bool
}

// heldBuffer keeps what a held stream holds, or the text that the checks read of it, in
// blocks. The events of a stream are much alike, so a deflated block is small. That costs
// processor time, so a block is packed only when memory is short.
type heldBuffer struct {
	all    *heldMemory
	size   int // of what was written, before any of it was packed
	blocks []heldBlock
	last   []byte // what came after them; it is not counted
}

// Len is the number of bytes written, whatever they take.
func (b *heldBuffer) Len() int { return b.size }

func (b *heldBuffer) Write(p []byte) (int, error) {
	hold(b, p)
	return len(p), nil
}

func hold[T []byte | string](b *heldBuffer, p T) {
	b.size += len(p)
	for rest := p; len(rest) > 0; {
		n := min(len(rest), heldBlockSize-len(b.last))
		b.grow(len(b.last) + n)
		b.last, rest = append(b.last, rest[:n]...), rest[n:]
		if len(b.last) == heldBlockSize {
			b.endBlock()
		}
	}
}

// grow makes room for size bytes in last. The first block grows from small, as many
// streams are short.
func (b *heldBuffer) grow(size int) {
	if size <= cap(b.last) {
		return
	}
	room := heldBlockSize
	if len(b.blocks) == 0 {
		room = min(max(size, 2*cap(b.last)), heldBlockSize)
	}
	b.last = append(make([]byte, 0, room), b.last...)
}

func (b *heldBuffer) endBlock() {
	block := heldBlock{data: b.last}
	if b.all.short() {
		block = heldBlock{data: pack(b.last), packed: true}
		b.last = b.last[:0]
	} else {
		b.last = nil
	}
	b.all.taken.Add(int64(len(block.data)))
	b.blocks = append(b.blocks, block)
}

// writeTo writes to w what was written, until a write fails. It lets go of each
// block before it writes it, so that a client that reads slowly holds less and less.
func (b *heldBuffer) writeTo(w io.Writer) error {
	return b.read(func(i int, text []byte) error {
		if i < len(b.blocks) {
			b.all.taken.Add(-int64(len(b.blocks[i].data)))
			b.blocks[i] = heldBlock{}
		}
		_, err := w.Write(text)
		return err
	})
}

// holds says whether text is what was written. It lets go of nothing.
func (b *heldBuffer) holds(text string) bool {
	if b.size != len(text) {
		return false
	}
	return b.read(func(_ int, part []byte) error {
		if string(part) != text[:len(part)] {
			return errors.New("another text")
		}
		text = text[len(part):]
		return nil
	}) == nil && text == ""
}

// read gives use the text of each block and then what came after them, until use fails.
// The text is there only until use returns.
func (b *heldBuffer) read(use func(i int, text []byte) error) error {
	var (
		packed bytes.Reader
		unpack io.ReadCloser
		room   []byte
	)
	for i, block := range b.blocks {
		text := block.data
		if block.packed {
			if unpack == nil {
				unpack, room = flate.NewReader(&packed), make([]byte, heldBlockSize)
			}
			packed.Reset(block.data)
			if err := unpack.(flate.Resetter).Reset(&packed, nil); err != nil {
				return err
			}
			if _, err := io.ReadFull(unpack, room); err != nil {
				return err
			}
			packed.Reset(nil)
			text = room
		}
		if err := use(i, text); err != nil {
			return err
		}
	}
	if len(b.last) == 0 {
		return nil
	}
	return use(len(b.blocks), b.last)
}

// drop lets go of everything that is still held. It can run again.
func (b *heldBuffer) drop() {
	for _, block := range b.blocks {
		b.all.taken.Add(-int64(len(block.data)))
	}
	*b = heldBuffer{all: b.all}
}

// packer packs one block at a time. It takes much more than a block, so the streams
// share a few (packers).
type packer struct {
	out     bytes.Buffer
	deflate *flate.Writer
}

var packers = sync.Pool{New: func() any {
	p := new(packer)
	p.deflate, _ = flate.NewWriter(&p.out, flate.BestSpeed) // fails only for a level that does not exist
	return p
}}

func pack(block []byte) []byte {
	p := packers.Get().(*packer)
	defer packers.Put(p)
	p.out.Reset()
	p.deflate.Reset(&p.out)
	_, _ = p.deflate.Write(block) // fails only when p.out does, and a bytes.Buffer takes everything
	_ = p.deflate.Close()
	return bytes.Clone(p.out.Bytes())
}
