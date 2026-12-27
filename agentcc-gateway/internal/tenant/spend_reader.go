package tenant

import (
	"context"
	"errors"
	"fmt"
	"log/slog"
	"maps"
	"net/http"
	"slices"
	"time"

	"github.com/futureagi/agentcc-gateway/internal/budget"
)

// SpendReader reads the spend that the control plane recorded in the current
// budget period: that of every org, as SyncSpendFromControlPlane does, or of one.
//
// The requests of a period can be too many for one answer: the control plane does
// not add them up within SpendSummaryPageTimeout, or the answer is over
// SpendSummaryMaxBytes. The period is then read in pieces, each with a time limit
// of its own, and their spend is added up: total by month, a month or a week by
// day, a day by hour, and in shorter ones where such a piece is too long as well.
// The pieces that were read are kept for the next Read, so a period of any length
// is read in the end, also when a read is cut off.
//
// One goroutine at a time may use a SpendReader.
type SpendReader struct {
	query spendQuery
	slots chan struct{} // NewSpendReader
	start time.Time     // of the period that the fields below are about
	// inPieces is set once the period was too long for one answer, and tooLong
	// has the parts of it that are read in shorter pieces than the others.
	inPieces bool
	tooLong  []stretch
	// kept is the spend of the requests that started before until.
	kept  *SpendSummary
	until time.Time
}

// stretch is a part of the period, [start, end), where a piece of a size was too
// long. took is how long the shorter ones took.
type stretch struct {
	size       pieceSize
	start, end time.Time
	took       time.Duration
}

func (s stretch) has(t time.Time) bool { return !t.Before(s.start) && t.Before(s.end) }

// NewSpendReader reads the spend of every org, or with orgID of that one. slots
// bounds the reads that run at once, nil does not: a caller of Read holds one of
// them, and between two pieces it goes to another that waits.
func NewSpendReader(baseURL, adminToken, period, orgID string, slots chan struct{}) *SpendReader {
	return &SpendReader{slots: slots,
		query: spendQuery{baseURL: baseURL, adminToken: adminToken, period: budget.CanonicalPeriod(period), orgID: orgID}}
}

// pieceSize is how long a piece is, the longest first.
type pieceSize int

const (
	aMonth pieceSize = iota
	aDay
	anHour
)

// firstSpend is before the first gateway that recorded spend. The total starts at
// the beginning of time: what is older than firstSpend is one piece.
var firstSpend = time.Date(2024, 1, 1, 0, 0, 0, 0, time.UTC)

// end is when a piece that starts at t ends.
func (s pieceSize) end(t time.Time) time.Time {
	switch {
	case t.Before(firstSpend):
		return firstSpend
	case s == aMonth:
		return time.Date(t.Year(), t.Month()+1, 1, 0, 0, 0, 0, time.UTC)
	case s == aDay:
		return time.Date(t.Year(), t.Month(), t.Day()+1, 0, 0, 0, 0, time.UTC)
	default:
		return t.Add(time.Hour)
	}
}

// size is how long the piece that starts at since is.
func (r *SpendReader) size(since time.Time) pieceSize {
	size := aDay
	switch r.query.period {
	case "total":
		size = aMonth
	case "daily":
		size = anHour
	}
	for size < anHour && slices.ContainsFunc(r.tooLong, func(s stretch) bool { return s.size == size && s.has(since) }) {
		size++
	}
	return size
}

// passed notes that the piece from since to until was read, and how long that
// took. When the pieces of a stretch together took longer than one piece may, the
// next ones are as short. Else the longer one was too long for a moment only, as
// while the control plane was slow.
func (r *SpendReader) passed(since, until time.Time, took time.Duration) {
	for i := range r.tooLong {
		s := &r.tooLong[i]
		if !s.has(since) {
			continue
		}
		s.took += took
		if !until.Before(s.end) {
			if s.took >= SpendSummaryPageTimeout {
				s.end = s.size.end(until)
			}
			s.took = 0
		}
	}
}

// Read reads the period. An error says that it is not read yet: the next Read
// goes on from the last piece that is kept. recorded is asked for the time before
// which every request is recorded; what started later is read anew each time, as
// a request that is not recorded yet would else be missed. A summary may be of the
// period that has just ended, as its PeriodStart says.
func (r *SpendReader) Read(ctx context.Context, recorded func(context.Context) time.Time) (*SpendSummary, error) {
	if start := budget.PeriodStart(r.query.period, time.Now().UTC()); !start.Equal(r.start) {
		r.start, r.until, r.kept, r.inPieces, r.tooLong = start, start, nil, false, nil
	}
	var tooLong error
	if !r.inPieces {
		summary, err := r.request(ctx, time.Time{}, time.Time{})
		if !isTooLong(ctx, err) {
			return summary, err
		}
		slog.Info("spend sync: the period is too long for one answer; reading it in pieces", r.attrs()...)
		tooLong, r.inPieces = err, true
	}
	summary, err := r.readPieces(ctx, recorded(ctx).UTC().Truncate(time.Hour))
	if refusedQuery(err) || errors.Is(err, errPieceIgnored) {
		slog.Warn("spend sync: the control plane cannot answer for a part of a period; update it, as this period is too long for one answer", r.attrs()...)
		r.inPieces = false
		if tooLong != nil {
			return nil, tooLong
		}
		return r.Read(ctx, recorded) // the whole period may fit one answer by now
	}
	if errors.Is(err, ErrSpendOfAnotherPeriod) && !budget.PeriodStart(r.query.period, time.Now().UTC()).Equal(r.start) {
		return r.Read(ctx, recorded) // the period has ended: read the new one
	}
	return summary, err
}

// readPieces reads what is not kept yet, and keeps what started before settled.
// Its pieces are all of the period that began at r.start.
func (r *SpendReader) readPieces(ctx context.Context, settled time.Time) (*SpendSummary, error) {
	var rest *SpendSummary
	for since := r.until; ; {
		size := r.size(since)
		until := size.end(since)
		if since.Before(settled) && until.After(settled) {
			until = settled
		}
		// The last piece has no end, like the whole period.
		last := until.After(time.Now())
		if last {
			until = time.Time{}
		}
		began := time.Now()
		piece, err := r.request(ctx, since, until)
		switch {
		case isTooLong(ctx, err) && size < anHour:
			r.tooLong = append(r.tooLong, stretch{size: size, start: since, end: size.end(since)})
			continue
		case err != nil:
			slog.Info("spend sync: a part of the period is not read yet; the next try goes on from there", r.attrs("read_until", r.until.Format(time.RFC3339))...)
			return nil, err
		case !piece.startsAt(r.start):
			return nil, ErrSpendOfAnotherPeriod
		case last:
			return addSpend(addSpend(piece, rest), r.kept), nil
		case until.After(settled):
			rest = addSpend(rest, piece)
		default:
			r.kept, r.until = addSpend(r.kept, piece), until
		}
		r.passed(since, until, time.Since(began))
		since = until
		if r.slots != nil {
			<-r.slots
			r.slots <- struct{}{} // not later than ctx: the others have one like it
		}
	}
}

// request reads the requests that started in [since, until), where the start of
// the period and a zero time are no bound.
func (r *SpendReader) request(ctx context.Context, since, until time.Time) (*SpendSummary, error) {
	q := r.query
	q.until = until
	if since.After(r.start) {
		q.since = since
	}
	began := time.Now()
	summary, err := q.read(ctx)
	var status *SpendSyncStatusError
	if errors.As(err, &status) && status.StatusCode >= http.StatusInternalServerError && time.Since(began) >= SpendSummaryPageTimeout/3 {
		err = fmt.Errorf("%w: %w", errSlowFailure, err)
	}
	return summary, err
}

// errSlowFailure is a 5xx that came after the control plane had worked at the
// request for long, as when its database or a proxy in front of it has a limit
// of its own that is shorter than SpendSummaryPageTimeout.
var errSlowFailure = errors.New("failed after a long time")

func (r *SpendReader) attrs(more ...any) []any {
	attrs := []any{"period", r.query.period}
	if r.query.orgID != "" {
		attrs = append(attrs, "org_id", r.query.orgID)
	}
	return append(attrs, more...)
}

// isTooLong reports whether a request failed because it asked for too much: it ran
// out of its own time, not ctx's, or of one that the control plane has, or its
// answer was too large.
func isTooLong(ctx context.Context, err error) bool {
	if err == nil || ctx.Err() != nil || errors.Is(err, ErrOrgSpendUnsupported) {
		return false
	}
	var timeout interface{ Timeout() bool }
	var status *SpendSyncStatusError
	return errors.Is(err, ErrSpendSummaryTooLarge) || errors.Is(err, context.DeadlineExceeded) || errors.Is(err, errSlowFailure) ||
		errors.As(err, &timeout) && timeout.Timeout() ||
		errors.As(err, &status) && status.StatusCode == http.StatusGatewayTimeout
}

// addSpend adds the spend of more to s and returns s. Either may be nil.
func addSpend(s, more *SpendSummary) *SpendSummary {
	switch {
	case more == nil:
		return s
	case s == nil:
		s = &SpendSummary{Period: more.Period, PeriodStart: more.PeriodStart}
	}
	if s.Orgs == nil {
		s.Orgs = map[string]OrgSpendSummary{}
	}
	for orgID, add := range more.Orgs {
		org := s.Orgs[orgID]
		org.TotalSpend += add.TotalSpend
		for _, m := range []struct {
			to   *map[string]float64
			from map[string]float64
		}{{&org.PerKey, add.PerKey}, {&org.PerUser, add.PerUser}, {&org.PerModel, add.PerModel}, {&org.PerTeam, add.PerTeam}, {&org.PerTag, add.PerTag}} {
			if *m.to == nil {
				*m.to = maps.Clone(m.from)
				continue
			}
			for name, spend := range m.from {
				(*m.to)[name] += spend
			}
		}
		s.Orgs[orgID] = org
	}
	return s
}
