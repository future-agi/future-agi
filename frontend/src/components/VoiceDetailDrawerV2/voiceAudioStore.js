import { createContext, createElement, useContext, useState } from "react";
import PropTypes from "prop-types";
import { createStore, useStore } from "zustand";

import { create } from "src/utils/zustand";

/**
 * Voice drawer audio sync store.
 *
 * The audio player captures the wavesurfer-multitrack instance on ready and
 * publishes time updates here. The transcript reads `currentTime` + calls
 * `seekTo` to jump playback. The audio bridge hands each ready player in with
 * `setInstance` and takes it back with `clearInstance` when that player is torn
 * down, so a seek made in between waits for the next one.
 */
const audioState = (set, get) => ({
  multitrack: null,
  wavesurfers: [],
  currentTime: 0,
  duration: 0,
  isPlaying: false,
  // The call the audio bridge is showing, or null while none is mounted.
  callId: null,
  // A seek requested while no player is ready (e.g. user clicked ▶ on a
  // checklist step while on the Graph tab), as { time, callId }. It belongs
  // to the call on screen when it was made, or, if none was, to the first
  // call the bridge shows; the next ready player of that call takes it.
  pendingSeek: null,

  setInstance: ({ multitrack, wavesurfers }) => {
    const { pendingSeek } = get();
    // The player goes in and the queued seek comes off in one update, so the
    // seek is applied once, to this player.
    set({ multitrack, wavesurfers, pendingSeek: null });
    if (pendingSeek) get().seekTo(pendingSeek.time);
  },

  // Only the stored player is cleared: one released after another has taken
  // its place leaves the newer one alone.
  clearInstance: (multitrack) => {
    if (!multitrack || get().multitrack !== multitrack) return;
    set({
      multitrack: null,
      wavesurfers: [],
      currentTime: 0,
      duration: 0,
      isPlaying: false,
    });
  },

  // Called by the audio bridge with the call it shows, and with null when it
  // unmounts. A seek queued while no bridge was mounted names no call yet; the
  // first call shown takes it. A seek queued for another call is dropped, so
  // it never lands on this call's recording.
  setCallId: (callId) => {
    const { pendingSeek } = get();
    if (callId == null || !pendingSeek) {
      set({ callId });
    } else if (pendingSeek.callId == null) {
      set({ callId, pendingSeek: { ...pendingSeek, callId } });
    } else if (pendingSeek.callId !== callId) {
      set({ callId, pendingSeek: null });
    } else {
      set({ callId });
    }
  },

  setCurrentTime: (time) => {
    const prev = get().currentTime;
    // 30ms tolerance — tighter than 50ms so highlight transitions feel
    // responsive at ~33fps; looser than 16ms to avoid re-render churn.
    if (Math.abs((prev || 0) - (time || 0)) < 0.03) return;
    set({ currentTime: time });
  },

  setDuration: (duration) => set({ duration }),

  setIsPlaying: (playing) => set({ isPlaying: playing }),

  // Drop any seek queued while a recording was still loading (e.g. when the
  // voice drawer closes so reopening the same call does not jump unexpectedly).
  clearPendingSeek: () => set({ pendingSeek: null }),

  seekTo: (time) => {
    const { multitrack, wavesurfers } = get();
    // If no player is ready yet (e.g. user is on a path tab and the
    // Transcript tab has never been visited, or the recording is still
    // loading), queue the seek for the call on screen.
    if (!multitrack && !(wavesurfers?.length > 0)) {
      set({ pendingSeek: { time, callId: get().callId } });
      return;
    }
    let seeked = false;
    // Try multitrack.setTime(seconds) first — the public API.
    if (multitrack?.setTime) {
      try {
        multitrack.setTime(time);
        seeked = true;
      } catch {
        /* fall through */
      }
    }
    // Try multitrack.seekTo(0..1 progress) as secondary.
    if (!seeked && multitrack?.seekTo) {
      try {
        const duration = get().duration;
        if (duration > 0) {
          multitrack.seekTo(Math.max(0, Math.min(1, time / duration)));
          seeked = true;
        }
      } catch {
        /* fall through */
      }
    }
    // Last resort: set time on each sub-wavesurfer individually.
    if (!seeked) {
      (wavesurfers || []).forEach((ws) => {
        try {
          ws?.setTime?.(time);
        } catch {
          /* ignore */
        }
      });
    }
    set({ currentTime: time });
  },
});

// The one player every voice drawer shares.
const sharedStore = create(audioState);
const ScopeContext = createContext(null);

/**
 * A player of its own for what it wraps, so several calls can play side by
 * side (the compare drawer's columns). Outside a scope, the shared one.
 */
export function VoiceAudioScope({ children }) {
  const [store] = useState(() => createStore(audioState));
  return createElement(ScopeContext.Provider, { value: store }, children);
}
VoiceAudioScope.propTypes = { children: PropTypes.node };

export default function useVoiceAudioStore(selector) {
  const scoped = useContext(ScopeContext);
  return useStore(scoped ?? sharedStore, selector);
}
