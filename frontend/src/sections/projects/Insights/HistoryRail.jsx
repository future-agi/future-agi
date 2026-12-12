import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import { Drawer, useMediaQuery } from "@mui/material";
import { useInsightsHub } from "src/sections/insights-hub/hubContext";

function readPreference(key) {
  try {
    const saved = globalThis.localStorage?.getItem(key);
    return saved == null ? null : saved === "1";
  } catch {
    return null;
  }
}

// History stays visible on laptop screens. A small screen gets a temporary
// drawer so opening history never squeezes a form or chart off the page.
// Opening that drawer shouldn't change the saved desktop preference.
export default function HistoryRail({
  component: Rail,
  storageKey,
  label,
  onExitDetail,
  onOpen,
  onNew,
  onRecreate,
  ...props
}) {
  const { inHub } = useInsightsHub();
  const fits = useMediaQuery(`(min-width:${inHub ? 1200 : 1440}px)`, {
    noSsr: true,
  });
  const narrow = useMediaQuery("(max-width:959px)", { noSsr: true });
  const overlay = inHub && narrow && !fits;
  const [saved, setSaved] = useState(() => readPreference(storageKey));
  const [drawerOpen, setDrawerOpen] = useState(false);
  const collapsed = Boolean(onExitDetail) || (saved ?? !fits);

  useEffect(() => {
    if (!overlay) setDrawerOpen(false);
  }, [overlay]);

  const toggle = () => {
    // The category explorer gets the width until Show reports is pressed.
    onExitDetail?.();
    if (overlay) {
      setDrawerOpen(true);
      return;
    }
    try {
      globalThis.localStorage?.setItem(storageKey, collapsed ? "0" : "1");
    } catch {
      // The choice lasts until the page reloads.
    }
    setSaved(!collapsed);
  };

  const close = () => setDrawerOpen(false);
  const choose =
    (action) =>
    (...args) => {
      close();
      action(...args);
    };

  return (
    <>
      <Rail
        {...props}
        collapsed={overlay || collapsed}
        onToggle={toggle}
        onOpen={onOpen}
        onNew={onNew}
        onRecreate={onRecreate}
      />
      {overlay && (
        <Drawer
          open={drawerOpen}
          onClose={close}
          PaperProps={{
            role: "dialog",
            "aria-label": label,
            sx: {
              maxWidth: "100vw",
              "& > nav": { height: "100%", maxWidth: "100vw" },
            },
          }}
        >
          <Rail
            {...props}
            collapsed={false}
            onToggle={close}
            onOpen={choose(onOpen)}
            onNew={choose(onNew)}
            onRecreate={onRecreate && choose(onRecreate)}
          />
        </Drawer>
      )}
    </>
  );
}

HistoryRail.propTypes = {
  component: PropTypes.elementType.isRequired,
  storageKey: PropTypes.string.isRequired,
  label: PropTypes.string.isRequired,
  onExitDetail: PropTypes.func,
  onOpen: PropTypes.func.isRequired,
  onNew: PropTypes.func.isRequired,
  onRecreate: PropTypes.func,
};
