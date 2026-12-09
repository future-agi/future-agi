import { createContext, createElement, useContext, useState } from "react";
import PropTypes from "prop-types";
import { createStore, useStore } from "zustand";

import { create } from "src/utils/zustand";

/**
 * Voice drawer audio sync store.
 *
 * The audio player captures the wavesurfer-multitrack instance on ready and
 * publishes time updates here. The transcript reads `currentTime` + calls
 * `seekTo` to jump playback. The bridge clears its player on disposal so seeks
 * wait for the next ready player of the same call.
 */
const audioState = (set, get) => ({
  multitrack: null,
  wavesurfers: [],
  currentTime: 0,
  duration: 0,
  isPlaying: false,
  // A seek requested before the audio bridge has mounted (e.g. user
  // clicked ▶ on a checklist step while on the Graph tab). The audio
  // bridge consumes this on first ready so the seek still lands. It belongs
  // to the call it was made on: the bridge drops it when the drawer moves
  // to another call before any player is ready.
  pendingSeek: null,

  setInstance: ({ multitrack, wavesurfers }) => {
    const { pendingSeek } = get();
    set({ multitrack, wavesurfers, pendingSeek: null });
    if (pendingSeek != null && get().multitrack === multitrack) {
      get().seekTo(pendingSeek);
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

  seekTo: (time) => {
    const { multitrack, wavesurfers } = get();
    // If the bridge hasn't mounted yet (e.g. user is on a path tab and
    // the Transcript tab has never been visited), queue the seek.
    if (!multitrack && !(wavesurfers?.length > 0)) {
      set({ pendingSeek: time });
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

  // A ready player never holds a queued seek, so only a store waiting for its
  // next player has one to drop.
  dropPendingSeek: () => {
    if (get().multitrack || get().pendingSeek == null) return;
    set({ pendingSeek: null });
  },

  clearInstance: (multitrack) => {
    if (get().multitrack !== multitrack) return;
    set({
      multitrack: null,
      wavesurfers: [],
      currentTime: 0,
      duration: 0,
      isPlaying: false,
      pendingSeek: null,
    });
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
