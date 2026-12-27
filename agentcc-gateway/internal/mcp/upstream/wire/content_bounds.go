package wire

import (
	"context"
	"encoding/json"
	"errors"
	"io"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/answer"
	"github.com/futureagi/agentcc-gateway/internal/mcp/contentbounds"
	"github.com/futureagi/agentcc-gateway/internal/mcp/contentpolicy"
	"github.com/futureagi/agentcc-gateway/internal/models"
)

// arriving is the body of an answer. It takes its part of the memory for answers while it
// is read, and the time limit of the call rests while it waits for that.
type arriving struct {
	ctx    context.Context
	body   io.Reader
	events *answer.Events
	err    error // that ended the body after such a wait
}

// arrivingBody is body, which has length bytes, or less than 0 when that is not known.
func arrivingBody(ctx context.Context, body io.Reader, events bool, length int64) *arriving {
	pause := func() func() { return models.StreamPaused(ctx) }
	return &arriving{ctx: ctx, body: body, events: answer.NewAnswerEvents(ctx, events, length, pause)}
}

func (a *arriving) Read(p []byte) (int, error) {
	n, err := 0, a.events.Next(a.ctx)
	if err == nil {
		n, err = a.body.Read(p)
		over, ends := a.ctx.Deadline() // of the whole call, with the waits
		if !errors.Is(err, context.DeadlineExceeded) || ends && !time.Now().Before(over) {
			err = a.events.Failed(err)
		}
		noRoom := a.events.Arrived(a.ctx, p[:n])
		if noRoom == nil && err == io.EOF {
			noRoom = a.events.Whole(a.ctx)
		}
		if noRoom != nil {
			n, err = 0, noRoom // nothing works on what has no memory
		}
	}
	if answer.HasWaited(err) {
		a.err = err
	}
	return n, err
}

// cause is why the reader of a failed with err: the scanner hides what a body fails with.
func (a *arriving) cause(err error) error {
	if err != nil && a.err != nil {
		return a.err
	}
	return err
}

// Keep the transport's existing errors.Is(ErrTooLarge) contract for byte
// overflow, while structural refusals expose only fixed contentbounds codes.
func contentError(err error) error {
	var refusal *contentbounds.Error
	if errors.As(err, &refusal) && refusal.Code() == contentbounds.CodeReadBytes {
		return ErrTooLarge
	}
	return err
}

// readContent waits for its turn when it has the whole text.
func readContent(ctx context.Context, r io.Reader, max int64) ([]byte, error) {
	raw, err := contentpolicy.ReadObject(r, max)
	if err != nil {
		return nil, contentError(err)
	}
	answer.InTurn(ctx, len(raw), func() { err = contentpolicy.ScannedEnvelope(raw, max) })
	if err != nil {
		return nil, contentError(err)
	}
	return raw, nil
}

func checkContent(raw []byte, max int64) error {
	return contentError(contentpolicy.Envelope(raw, max))
}

// AllBounded is used by real client discovery. All remains the legacy paging
// helper for callers with its prefix-return contract; discovery must never
// cache an apparently complete prefix after a cycle, overflow or fetch error.
func AllBounded(ctx context.Context, fetch Fetch, inherited int64) (Listing, error) {
	limits := contentpolicy.Limits(inherited)
	items, err := contentbounds.NewAccumulator(limits)
	if err != nil {
		return Listing{}, err
	}
	cursors, err := contentbounds.NewAccumulator(contentpolicy.CursorLimits(inherited))
	if err != nil {
		return Listing{}, err
	}
	var list Listing
	cursor := ""
	for {
		if err := ctx.Err(); err != nil {
			return Listing{}, err
		}
		page, next, err := fetch(ctx, cursor)
		if err != nil {
			return Listing{}, err
		}
		list.Pages++
		for _, raw := range page {
			if err := contentpolicy.AddItem(items, raw, limits); err != nil {
				return Listing{}, err
			}
		}
		// Cursor checks precede staging/publication and the next fetch. The
		// aggregate is local to this refresh and discarded on any failure.
		if next != "" {
			if list.Pages >= MaxPages {
				return Listing{}, contentpolicy.ErrPages
			}
			if err := cursors.ObserveCursor(next); err != nil {
				return Listing{}, err
			}
		}
		for _, raw := range page {
			list.Items = append(list.Items, append(json.RawMessage(nil), raw...))
		}
		if next == "" {
			return list, nil
		}
		cursor = next
	}
}
