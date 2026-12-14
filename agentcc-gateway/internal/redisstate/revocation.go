package redisstate

import (
	"context"
	"encoding/json"
	"fmt"
	"log/slog"
	"time"

	gatewayadmin "github.com/futureagi/agentcc-gateway/internal/contracts/generated"
	"github.com/redis/go-redis/v9"
)

// Key notices travel between gateway replicas on two channels.
//
// KeyRevocationChannel carries the bare id of a revoked key, as every gateway
// release has published and subscribed to it. A replica applies it
// unversioned.
//
// KeyVersionedChannel carries JSON, one notice per message:
//
//	{"op":"disable","id":"key_...","sync_version":N}
//	{"op":"update","id":"key_...","sync_version":N,"name":...,"owner":...,
//	 "models":[...],"providers":[...],"metadata":{...}}
//
// An update carries the five fields of the update contract
// (gatewayadmin.UpdateKeyRequest) as the notice that reached the publishing
// replica had them: null for a field the notice left out. Releases that
// predate versions do not subscribe to it.
const (
	KeyRevocationChannel = "agentcc:key:revoke"
	KeyVersionedChannel  = "agentcc:key:versioned"
)

// The ops a message on KeyVersionedChannel can carry.
const (
	keyOpDisable = "disable"
	keyOpUpdate  = "update"
)

// keyDisableMessage is a disable on KeyVersionedChannel.
type keyDisableMessage struct {
	Op          string `json:"op"`
	ID          string `json:"id"`
	SyncVersion int64  `json:"sync_version"`
}

// keyUpdateMessage is an update on KeyVersionedChannel, and what every
// message on it is read as. The five fields have no omitempty: an empty list
// and a missing one mean different things to a replica (see
// auth.KeyStore.UpdateVersioned), as in the notice itself.
type keyUpdateMessage struct {
	Op          string            `json:"op"`
	ID          string            `json:"id"`
	SyncVersion int64             `json:"sync_version"`
	Name        *string           `json:"name"`
	Owner       *string           `json:"owner"`
	Models      []string          `json:"models"`
	Providers   []string          `json:"providers"`
	Metadata    map[string]string `json:"metadata"`
}

// KeyDisableMessage returns the JSON a disable of keyID at version takes on
// KeyVersionedChannel.
func KeyDisableMessage(keyID string, version int64) (string, error) {
	b, err := json.Marshal(keyDisableMessage{Op: keyOpDisable, ID: keyID, SyncVersion: version})
	if err != nil {
		return "", fmt.Errorf("encoding key disable message: %w", err)
	}
	return string(b), nil
}

// KeyUpdateMessage returns the JSON an update of keyID at version, with the
// update contract's fields of update, takes on KeyVersionedChannel.
func KeyUpdateMessage(keyID string, version int64, update gatewayadmin.UpdateKeyRequest) (string, error) {
	b, err := json.Marshal(keyUpdateMessage{
		Op:          keyOpUpdate,
		ID:          keyID,
		SyncVersion: version,
		Name:        update.Name,
		Owner:       update.Owner,
		Models:      update.Models,
		Providers:   update.Providers,
		Metadata:    update.Metadata,
	})
	if err != nil {
		return "", fmt.Errorf("encoding key update message: %w", err)
	}
	return string(b), nil
}

// KeyRevocationBroadcaster uses Redis pub/sub to broadcast key notices across
// all gateway replicas. When one replica takes a revoke or an update the
// control plane sent it, every other replica receives it and applies it
// locally, instead of waiting for its next key walk: a revoke whole, an update
// as its five update-contract fields. key_hash, key_prefix and expires_at are
// in no notice; a replica loads them with the next walk row at their version.
type KeyRevocationBroadcaster struct {
	client *Client
}

// NewKeyRevocationBroadcaster creates a new broadcaster backed by the given Redis client.
func NewKeyRevocationBroadcaster(client *Client) *KeyRevocationBroadcaster {
	return &KeyRevocationBroadcaster{client: client}
}

// PublishDisable broadcasts that keyID is revoked at version, the control
// plane's version of the key: as JSON on KeyVersionedChannel when version is 1
// or more, and as the bare id on KeyRevocationChannel always, for replicas
// that predate versions. It tries both and returns the first error, so the
// caller can tell the control plane the notice did not reach the other
// replicas.
func (b *KeyRevocationBroadcaster) PublishDisable(ctx context.Context, keyID string, version int64) error {
	var firstErr error
	if version >= 1 {
		payload, err := KeyDisableMessage(keyID, version)
		if err == nil {
			err = b.publish(ctx, KeyVersionedChannel, payload)
		}
		firstErr = err
	}
	if err := b.publish(ctx, KeyRevocationChannel, keyID); err != nil && firstErr == nil {
		firstErr = err
	}
	if firstErr != nil {
		slog.Warn("failed to publish key revocation",
			"key_id", keyID,
			"sync_version", version,
			"error", firstErr,
		)
	}
	return firstErr
}

// PublishUpdate broadcasts an update of keyID at version, with the update
// contract's fields of update, as JSON on KeyVersionedChannel. Replicas that
// predate versions do not receive it. It returns the error, if any.
func (b *KeyRevocationBroadcaster) PublishUpdate(ctx context.Context, keyID string, version int64, update gatewayadmin.UpdateKeyRequest) error {
	payload, err := KeyUpdateMessage(keyID, version, update)
	if err == nil {
		err = b.publish(ctx, KeyVersionedChannel, payload)
	}
	if err != nil {
		slog.Warn("failed to publish key update",
			"key_id", keyID,
			"sync_version", version,
			"error", err,
		)
	}
	return err
}

// publish sends payload on channel.
func (b *KeyRevocationBroadcaster) publish(ctx context.Context, channel, payload string) error {
	err := b.client.Do(func(rdb redis.UniversalClient) error {
		return rdb.Publish(ctx, channel, payload).Err()
	})
	if err != nil {
		return fmt.Errorf("publishing on %s: %w", channel, err)
	}
	return nil
}

// KeyNoticeHandlers are what a subscriber does with the key notices other
// replicas broadcast.
type KeyNoticeHandlers struct {
	// OnDisable is called for a revoked key: with its version from
	// KeyVersionedChannel, and with 0 for a bare id from
	// KeyRevocationChannel.
	OnDisable func(keyID string, version int64)
	// OnUpdate is called for an updated key, with its version and the update
	// contract's fields as the notice carried them.
	OnUpdate func(keyID string, version int64, update gatewayadmin.UpdateKeyRequest)
	// OnSubscribed, if set, is called each time the subscription to both
	// channels is confirmed, the first time and after every reconnect.
	// Messages published while the subscriber was not connected are not
	// delivered, so it is the moment to read the key set again.
	OnSubscribed func()
}

// Receive applies one item a subscription delivers: a *redis.Message is
// applied as a key notice (see Deliver), and the confirmation of the
// subscription to KeyVersionedChannel calls OnSubscribed. The client
// subscribes to both channels with one SUBSCRIBE, the first time and on every
// reconnect, in either order, so that confirmation, whenever it comes, means
// both are subscribed, and there is one per (re)subscribe. Anything else is
// ignored.
func (h KeyNoticeHandlers) Receive(item any) {
	switch m := item.(type) {
	case *redis.Message:
		h.Deliver(m.Channel, m.Payload)
	case *redis.Subscription:
		if m.Kind == "subscribe" && m.Channel == KeyVersionedChannel && h.OnSubscribed != nil {
			h.OnSubscribed()
		}
	}
}

// Deliver applies the message payload, received on channel. A bare id calls
// OnDisable with version 0. A message on KeyVersionedChannel that is not JSON,
// has no id, has an op other than disable or update, or a sync_version below
// 1 is dropped and logged by its channel name only, never its payload.
func (h KeyNoticeHandlers) Deliver(channel, payload string) {
	switch channel {
	case KeyRevocationChannel:
		if payload == "" || h.OnDisable == nil {
			return
		}
		h.OnDisable(payload, 0)
		slog.Debug("key revoked via pub/sub", "key_id", payload)
	case KeyVersionedChannel:
		var m keyUpdateMessage
		if err := json.Unmarshal([]byte(payload), &m); err != nil || m.ID == "" || m.SyncVersion < 1 {
			slog.Warn("key notice dropped: malformed message", "channel", channel)
			return
		}
		switch m.Op {
		case keyOpDisable:
			if h.OnDisable != nil {
				h.OnDisable(m.ID, m.SyncVersion)
			}
		case keyOpUpdate:
			if h.OnUpdate != nil {
				h.OnUpdate(m.ID, m.SyncVersion, gatewayadmin.UpdateKeyRequest{
					Name:      m.Name,
					Owner:     m.Owner,
					Models:    m.Models,
					Providers: m.Providers,
					Metadata:  m.Metadata,
				})
			}
		default:
			slog.Warn("key notice dropped: unknown op", "channel", channel)
			return
		}
		slog.Debug("key notice applied via pub/sub", "op", m.Op, "key_id", m.ID, "sync_version", m.SyncVersion)
	}
}

// Subscribe starts a blocking loop that listens on both key notice channels
// and hands every message to h. Call this in a goroutine. It reconnects on
// connection drops, and h.OnSubscribed is called after every subscribe,
// including the reconnects the Redis client makes on its own. Exits when ctx
// ends.
func (b *KeyRevocationBroadcaster) Subscribe(ctx context.Context, h KeyNoticeHandlers) {
	for {
		if ctx.Err() != nil {
			slog.Info("key notice subscriber ended")
			return
		}
		b.subscribeOnce(ctx, h)
		// subscribeOnce returned — channel closed or error. Wait before reconnecting.
		slog.Warn("key notice subscription lost, reconnecting in 2s")
		select {
		case <-ctx.Done():
			return
		case <-time.After(2 * time.Second):
		}
	}
}

func (b *KeyRevocationBroadcaster) subscribeOnce(ctx context.Context, h KeyNoticeHandlers) {
	rdb := b.client.Redis()
	sub := rdb.Subscribe(ctx, KeyRevocationChannel, KeyVersionedChannel)
	defer sub.Close()

	// With subscriptions, so a reconnect the client makes on its own, which
	// subscribes again, is seen (see KeyNoticeHandlers.Receive).
	ch := sub.ChannelWithSubscriptions()
	slog.Info("key notice subscriber started", "channels", []string{KeyRevocationChannel, KeyVersionedChannel})

	for {
		select {
		case <-ctx.Done():
			return
		case item, ok := <-ch:
			if !ok {
				return // channel closed, caller will reconnect
			}
			h.Receive(item)
		}
	}
}
