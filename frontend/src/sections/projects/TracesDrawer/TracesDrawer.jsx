import React, { useEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import { Portal } from "@mui/material";
import FocusTrap from "@mui/material/Unstable_TrapFocus";
import SideDrawer from "src/components/side-drawer";
import FalconAISidebar from "src/sections/falcon-ai/FalconAISidebar";
import useFalconStore from "src/sections/falcon-ai/store/useFalconStore";
import SessionScreen from "./SessionScreen";
import { useScreenChoices } from "./screenChoices";
import useBackStep from "./useBackStep";

// The session screen in a drawer beside the page it was opened from. That page
// stays alive: a click on another row of it shows that one in the open screen.

// As wide as three quarters of the window, but words need no more than that;
// where so little of the page would be left that it shows nothing, all of it.
const LEAST = 960;
const MOST = 1400;
const SHARE = 0.72;
const WHOLE_BELOW = 1120;
// How narrow and how wide it can be pulled.
const PULLED_LEAST = 720;
const PULLED_SHARE = 0.95;
const KEY_STEP = 40;
const NARROW = 480;

// So much of what the page behind says is worth leaving in sight.
const READABLE = 480;

/** The usual width. `page`: where the page behind begins, and where in it its
 * words do. Where too little of those would be left, the screen covers the
 * page from its own edge, instead of cutting it somewhere in the middle. */
const usualIn = (room, page) => {
  const usual = Math.max(LEAST, Math.min(MOST, Math.round(room * SHARE)));
  const cuts = page && room - usual - page.words < READABLE;
  return cuts ? Math.max(usual, Math.round(room - page.left)) : usual;
};
const mostIn = (room) => Math.round(room * PULLED_SHARE);

/** What Tab stops at in the screen, in its order: only what one sees. */
const stopsIn = (root) =>
  [
    ...root.querySelectorAll(
      "a[href], button, input, select, textarea, summary, [tabindex]",
    ),
  ].filter(
    (el) =>
      el.tabIndex >= 0 &&
      !el.disabled &&
      (el.checkVisibility?.({ visibilityProperty: true }) ?? true),
  );

function useRoom(taken) {
  const [room, setRoom] = useState(() => window.innerWidth);
  useEffect(() => {
    const look = () => setRoom(window.innerWidth);
    window.addEventListener("resize", look);
    return () => window.removeEventListener("resize", look);
  }, []);
  return room - taken;
}

/** The edge one pulls: with the mouse, with the arrow keys, and back to the
 * usual width with a double click. */
function Grip({ width, onPull, onUsual }) {
  const start = useRef(null);
  return (
    <div
      className="grip"
      role="separator"
      aria-orientation="vertical"
      aria-label="Width of this screen"
      aria-valuenow={Math.round(width)}
      title="Pull to change the width, double click for the usual one"
      tabIndex={0}
      onPointerDown={(event) => {
        event.preventDefault();
        event.currentTarget.setPointerCapture?.(event.pointerId);
        start.current = { x: event.clientX, width };
      }}
      onPointerMove={(event) => {
        if (!start.current) return;
        onPull(start.current.width + start.current.x - event.clientX);
      }}
      onPointerUp={() => {
        start.current = null;
      }}
      onPointerCancel={() => {
        start.current = null;
      }}
      onDoubleClick={onUsual}
      onKeyDown={(event) => {
        const by = { ArrowLeft: KEY_STEP, ArrowRight: -KEY_STEP }[event.key];
        if (!by) return;
        event.preventDefault();
        event.stopPropagation();
        onPull(width + by);
      }}
    />
  );
}
Grip.propTypes = {
  width: PropTypes.number.isRequired,
  onPull: PropTypes.func.isRequired,
  onUsual: PropTypes.func.isRequired,
};

/**
 * The session screen (SessionScreenProps in screenTypes) in its drawer.
 * `width="narrow"`: beside a panel, 480 px. `addressed`: the opener has the
 * session in its own address or in its own step of the history, and closes it
 * itself when somebody goes back. `ariaLabel`: what a screen reader calls it,
 * for an opener that says why it is open (`notice`). `page`: how far from the
 * left the opener's page begins, and its words do, in px (usualIn).
 */
const TracesDrawer = ({
  open,
  onClose,
  rowData,
  width = "wide",
  addressed = false,
  ariaLabel = "Session",
  page = null,
  ...props
}) => {
  // The screen, once it is there: it comes a moment after the drawer.
  const [screen, setScreen] = useState(null);
  // The assistant's panel keeps its place at the right edge of the window.
  const assistant = useFalconStore((state) => state.isSidebarOpen);
  const taken = assistant ? FalconAISidebar.SIDEBAR_WIDTH : 0;
  const room = useRoom(taken);
  const { width: pulled, setWidth } = useScreenChoices();
  const whole = room < WHOLE_BELOW;
  const most = mostIn(room);
  let px = pulled === null ? usualIn(room, page) : Math.min(pulled, most);
  if (width === "narrow") px = Math.min(NARROW, room);
  else if (whole) px = room;
  const pull = (next) =>
    setWidth(Math.round(Math.max(PULLED_LEAST, Math.min(most, next))));
  const isFull = (pulled ?? 0) >= most - 4;

  // Opened, or another row pressed in the page behind: the words take the
  // focus. After the drawer has noted what to give it back to.
  const opening = `${rowData?.session_id}:${rowData?.opened ?? ""}`;
  useEffect(() => {
    if (open) screen?.focusWords();
  }, [open, opening, screen]);

  // An opener that hides the screen for a moment, as while its own data is
  // read again, finds it as it was; one that somebody closed begins anew.
  const memory = useRef({});
  const closed = () => {
    memory.current = {};
    onClose();
  };
  // Back closes the session and leaves the page it was opened from.
  const leaveStep = useBackStep("openSession", open && !addressed, closed);
  const close = () => {
    leaveStep();
    closed();
  };

  const canPull = width === "wide" && !whole;
  // Where nothing of the page is left in sight, as on a phone or with much
  // zoom, Tab goes round in the screen. Beside a page one sees, or beside the
  // assistant, it goes on to that.
  const covers = open && px >= room && !assistant;
  return (
    // A persistent drawer renders in place, not in a portal: inside another
    // drawer it would be hidden with that one.
    <Portal>
      <SideDrawer
        size="lg"
        open={open}
        onClose={close}
        variant="persistent"
        // Closed there is no screen: nothing is asked for or kept.
        SlideProps={{ mountOnEnter: true, unmountOnExit: true }}
        PaperProps={{
          role: "dialog",
          "aria-label": ariaLabel,
          "aria-modal": covers || undefined,
          sx: {
            width: px,
            height: "100vh",
            position: "fixed",
            right: taken,
            overflow: "visible",
            borderRadius: 0,
            ...(whole && { borderLeft: 0 }),
          },
        }}
      >
        <FocusTrap
          open={covers}
          getTabbable={stopsIn}
          // The drawer and the screen look after the focus themselves, and what
          // lies over them, as an open trace or a menu, may take it.
          disableAutoFocus
          disableEnforceFocus
          disableRestoreFocus
        >
          <div tabIndex={-1} style={{ display: "contents" }}>
            <SessionScreen
              {...props}
              ref={setScreen}
              open={open}
              memory={memory.current}
              onClose={close}
              rowData={rowData}
              width={width}
              fullWidth={
                canPull
                  ? {
                      on: isFull,
                      toggle: () => setWidth(isFull ? null : most),
                    }
                  : null
              }
            >
              {canPull && (
                <Grip width={px} onPull={pull} onUsual={() => setWidth(null)} />
              )}
            </SessionScreen>
          </div>
        </FocusTrap>
      </SideDrawer>
    </Portal>
  );
};

TracesDrawer.propTypes = {
  open: PropTypes.bool.isRequired,
  onClose: PropTypes.func.isRequired,
  rowData: PropTypes.object,
  width: PropTypes.oneOf(["wide", "narrow"]),
  addressed: PropTypes.bool,
  ariaLabel: PropTypes.string,
  page: PropTypes.shape({
    left: PropTypes.number.isRequired,
    words: PropTypes.number.isRequired,
  }),
};

export default TracesDrawer;
