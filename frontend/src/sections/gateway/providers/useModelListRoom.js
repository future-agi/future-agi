import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
} from "react";
import { useMediaQuery, useTheme } from "@mui/material";
import { animate } from "framer-motion";

const MAX_LIST_HEIGHT = 280;
const FOOTER_GAP = 8;
const EASE_IN_OUT = [0.4, 0, 0.2, 1];
const INSTANT_STYLE = { transitionProperty: "none" };
const LISTBOX_PROPS = { style: { maxHeight: 0, ...INSTANT_STYLE } };

const topOf = (element) => element.getBoundingClientRect().top;
const bottomOf = (element) => element.getBoundingClientRect().bottom;

export default function useModelListRoom({ contentRef, fieldRef }) {
  const theme = useTheme();
  const reduceMotion = useMediaQuery("(prefers-reduced-motion: reduce)");
  const spacerRef = useRef(null);
  const popupRef = useRef(null);
  const anchorRef = useRef(null);
  const roomRef = useRef(0);
  const goalRef = useRef(null);
  const animationRef = useRef(null);

  const visibleRoom = useCallback(
    () => bottomOf(contentRef.current) - bottomOf(anchorRef.current),
    [contentRef],
  );

  const naturalRoom = useCallback(
    () =>
      topOf(spacerRef.current) -
      bottomOf(anchorRef.current) +
      parseFloat(getComputedStyle(contentRef.current).paddingBottom || 0),
    [contentRef],
  );

  const fitList = useCallback(() => {
    if (!popupRef.current || !contentRef.current) return;
    const { popper, listbox, frame } = popupRef.current;
    const height = visibleRoom() - FOOTER_GAP - frame;
    listbox.style.maxHeight = `${Math.max(0, Math.min(MAX_LIST_HEIGHT, height))}px`;
    popper.forceUpdate();
  }, [contentRef, visibleRoom]);

  const setRoom = useCallback(
    (room) => {
      const content = contentRef.current;
      if (!content || !spacerRef.current) return;
      roomRef.current = room;
      spacerRef.current.style.height = `${Math.max(0, room - naturalRoom())}px`;
      if (!popupRef.current) return;
      const missing = Math.min(
        room - visibleRoom(),
        topOf(fieldRef.current) - topOf(content),
      );
      if (missing > 0) content.scrollTop += missing;
      fitList();
    },
    [contentRef, fieldRef, fitList, naturalRoom, visibleRoom],
  );

  const settle = useCallback(() => {
    const popup = popupRef.current;
    const spacerHeight = spacerRef.current?.offsetHeight;
    if (!contentRef.current || (!popup && !spacerHeight)) return;
    const goal = popup
      ? Math.min(popup.listbox.scrollHeight, MAX_LIST_HEIGHT) +
        popup.frame +
        FOOTER_GAP
      : 0;
    if (goal === goalRef.current) {
      setRoom(roomRef.current);
      return;
    }
    goalRef.current = goal;
    animationRef.current?.stop();
    if (reduceMotion) {
      setRoom(goal);
      return;
    }
    animationRef.current = animate(
      spacerHeight ? roomRef.current : visibleRoom(),
      popup ? goal : naturalRoom(),
      {
        duration: theme.transitions.duration.standard / 1000,
        ease: EASE_IN_OUT,
        onUpdate: setRoom,
        onComplete: () => setRoom(goal),
      },
    );
  }, [contentRef, naturalRoom, reduceMotion, setRoom, theme, visibleRoom]);

  const popperRef = useCallback(
    (popper) => {
      popupRef.current = null;
      goalRef.current = null;
      if (popper && contentRef.current) {
        const { popper: element, reference } = popper.state.elements;
        const listbox = element.querySelector('[role="listbox"]');
        anchorRef.current = reference;
        popupRef.current = {
          popper,
          listbox,
          frame: element.offsetHeight - listbox.offsetHeight,
        };
        fitList();
      }
      settle();
    },
    [contentRef, fitList, settle],
  );

  useLayoutEffect(settle);

  useEffect(() => {
    window.addEventListener("resize", settle);
    return () => window.removeEventListener("resize", settle);
  }, [settle]);

  useEffect(() => () => animationRef.current?.stop(), []);

  const slotProps = useMemo(
    () => ({ popper: { popperRef, sx: INSTANT_STYLE } }),
    [popperRef],
  );

  return {
    spacerProps: { ref: spacerRef, sx: INSTANT_STYLE, "aria-hidden": true },
    slotProps,
    listboxProps: LISTBOX_PROPS,
    fitList,
  };
}
