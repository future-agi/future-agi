package server

import (
	"context"

	"github.com/future-agi/future-agi/fi-collector/pkg/auth"
)

// ingestReservationSlot carries one request's byte reservation from admission
// to its usage. ingestContext puts it in the request's context, and whatever
// is still in it when the request ends is released, so every refusal after
// admission gives the bytes back. Only the request's goroutine uses it.
type ingestReservationSlot struct {
	held *auth.IngestReservation
}

type ingestReservationSlotKey struct{}

func withIngestReservationSlot(ctx context.Context) (context.Context, *ingestReservationSlot) {
	slot := &ingestReservationSlot{}
	return context.WithValue(ctx, ingestReservationSlotKey{}, slot), slot
}

func ingestReservationSlotFrom(ctx context.Context) *ingestReservationSlot {
	slot, _ := ctx.Value(ingestReservationSlotKey{}).(*ingestReservationSlot)
	return slot
}

func (slot *ingestReservationSlot) release() {
	slot.held.Release()
	slot.held = nil
}

// heldIngestReservation is the request's reservation, or nil.
func heldIngestReservation(ctx context.Context) *auth.IngestReservation {
	if slot := ingestReservationSlotFrom(ctx); slot != nil {
		return slot.held
	}
	return nil
}

// handOffIngestReservation leaves the reservation to the request's usage: the
// end of the request no longer releases it.
func handOffIngestReservation(ctx context.Context) {
	if slot := ingestReservationSlotFrom(ctx); slot != nil {
		slot.held = nil
	}
}

// admitIngestBytes checks the request's bytes against the byte allowance. They
// are also reserved when the server's usage emitter will count them; without
// one (usage events off) nothing would, and the check only reads the counter.
func (s *Server) admitIngestBytes(ctx context.Context, meter IngestBytesMeter, orgID string, payloadBytes int64) auth.CheckResult {
	slot := ingestReservationSlotFrom(ctx)
	reserver, reserves := s.metering.(IngestBytesReserver)
	_, counts := s.usage.(WorkspaceUsageEmitter)
	if slot == nil || !reserves || !counts {
		return meter.CheckIngestBytes(ctx, orgID, payloadBytes)
	}
	check, held := reserver.ReserveIngestBytes(ctx, orgID, payloadBytes)
	slot.held = held
	return check
}
