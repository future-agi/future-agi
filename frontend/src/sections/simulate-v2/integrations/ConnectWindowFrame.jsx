import PropTypes from "prop-types";
import { useEffect } from "react";
import { Dialog, IconButton } from "@mui/material";

import Iconify from "src/components/iconify";

import GithubInstallWindow from "./windows/GithubInstallWindow";
import SlackAuthorizeWindow from "./windows/SlackAuthorizeWindow";
import {
  CONNECT_PATHS,
  ConnectWindowContext,
  setInPageReply,
} from "./connectWindow";

const PAGES = {
  [CONNECT_PATHS.github]: GithubInstallWindow,
  [CONNECT_PATHS.slack]: SlackAuthorizeWindow,
};

// The provider's page in a window over Future AGI, in place of a browser popup.
export default function ConnectWindowFrame({ win }) {
  const { url, deliver, dismiss } = win;
  useEffect(() => {
    if (!url) return undefined;
    setInPageReply(deliver);
    return () => setInPageReply(null);
  }, [url, deliver]);
  if (!url) return null;
  const [path, query = ""] = url.split("?");
  const Page = PAGES[path];
  if (!Page) return null;
  return (
    <Dialog
      open
      onClose={dismiss}
      maxWidth={false}
      PaperProps={{
        sx: {
          width: "min(720px, 94vw)",
          height: "min(780px, 90vh)",
          m: 0,
          overflow: "auto",
          position: "relative",
        },
      }}
    >
      <IconButton
        size="small"
        aria-label="Close window"
        onClick={dismiss}
        sx={{ position: "absolute", top: 4, right: 6, zIndex: 1 }}
      >
        <Iconify icon="mingcute:close-line" width={16} />
      </IconButton>
      <ConnectWindowContext.Provider value={{ search: query }}>
        <Page />
      </ConnectWindowContext.Provider>
    </Dialog>
  );
}

ConnectWindowFrame.propTypes = {
  win: PropTypes.shape({
    url: PropTypes.string,
    deliver: PropTypes.func.isRequired,
    dismiss: PropTypes.func.isRequired,
  }).isRequired,
};
