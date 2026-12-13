// HO D1 / D2 · a Row view field's ⋯ menu: `Translate to…` (the languages the
// translate read offers for this field on this row; absent when none) and
// `Comment on this field` (Activity › Comments with the composer on it).
// `autoOpen` (the grid's `Translate cell…` deep link) opens Translate to…
// once, or says why there is nothing to translate. The translation is
// handed to the parent (`onTranslated`), which shows it under the card.
// Where the deployment does not offer translation, `Translate to…` stays,
// turned off, with the shared line under the label; nothing is read or sent,
// and the deep link says the shared line.
import React, { useEffect, useId, useRef, useState } from "react";
import PropTypes from "prop-types";
import {
  IconButton,
  ListItemIcon,
  ListItemText,
  ListSubheader,
  Menu,
  MenuItem,
} from "@mui/material";
import { useSearchParams } from "react-router-dom";
import Iconify from "src/components/iconify";
import { notify } from "src/sections/common/ux/toast";
import {
  collabError,
  useTranslate,
  useTranslateInfo,
} from "src/api/develop/row-collab";
import {
  fieldCommentDeepLink,
  fieldTargets,
  noTargetText,
  withoutTranslateParam,
} from "src/sections/common/Collab/fieldCollabModel";
import { notOfferedLine } from "src/sections/common/Collab/notOffered";

export default function FieldCollabMenu({
  datasetId,
  rowId,
  columnId,
  name,
  rowLabel,
  autoOpen = false,
  onTranslated,
  canComment = true,
  canTranslate = true,
}) {
  const [, setSearchParams] = useSearchParams();
  const btn = useRef(null);
  const [anchor, setAnchor] = useState(null);
  const [level, setLevel] = useState("root");
  const offId = useId();
  // Translate applies to this field but this deployment does not offer it.
  const translateOff = canTranslate
    ? notOfferedLine("dataset.collab.translate")
    : null;
  // integration review: a row not in the latest version is not asked about.
  const info = useTranslateInfo(
    datasetId,
    rowId,
    canTranslate && !translateOff ? {} : { enabled: false },
  );
  const translate = useTranslate(datasetId);
  const targets =
    canTranslate && !translateOff ? fieldTargets(info.data, name) : [];
  const metadataPending = info.isLoading || info.isPaused;
  const metadataUnavailable =
    canTranslate && !translateOff && (metadataPending || info.isError);

  // Keep the deep link until a successful read, including across a retry.
  const handled = useRef(false);
  useEffect(() => {
    if (!autoOpen || handled.current || !canTranslate) return;
    if (translateOff) {
      handled.current = true;
      setSearchParams((p) => withoutTranslateParam(p), { replace: true });
      notify(translateOff, { variant: "info" });
      return;
    }
    if (metadataUnavailable) {
      btn.current?.scrollIntoView?.({ block: "center" });
      setLevel("targets");
      setAnchor(btn.current);
      return;
    }
    if (!info.data) return;
    handled.current = true;
    setSearchParams((p) => withoutTranslateParam(p), { replace: true });
    if (targets.length) {
      btn.current?.scrollIntoView?.({ block: "center" });
      setLevel("targets");
      setAnchor(btn.current);
    } else {
      setAnchor(null);
      setLevel("root");
      notify(noTargetText(info.data, name, rowLabel), { variant: "info" });
    }
  }, [autoOpen, canTranslate, info.data, metadataUnavailable, translateOff]); // eslint-disable-line react-hooks/exhaustive-deps

  const close = () => {
    setAnchor(null);
    setLevel("root");
  };
  const pick = async (t) => {
    close();
    try {
      const res = await translate.mutateAsync({
        row_id: rowId,
        column_ids: [columnId],
        target: t.code,
      });
      onTranslated(res);
    } catch (e) {
      notify(collabError(e, `Couldn't translate ${name}.`), {
        variant: "error",
      });
    }
  };

  // integration review: nothing to offer (no translation, no comment, e.g. a
  // field read as of an older version): no ⋯ at all, never an empty menu.
  // The deep link above still says why there is nothing to translate.
  if (!targets.length && !canComment && !translateOff && !metadataUnavailable)
    return null;

  // This query suppresses global notifications: both menu levels own its state.
  const metadataItems = metadataUnavailable
    ? [
        info.isError ? (
          <ListSubheader key="error" role="alert" sx={{ whiteSpace: "normal" }}>
            Couldn&apos;t load translation options.
          </ListSubheader>
        ) : null,
        info.isFetching || info.isPaused ? (
          <ListSubheader key="loading" role="status">
            {info.isPaused
              ? "Translation options are waiting for a connection."
              : "Loading translation options…"}
          </ListSubheader>
        ) : null,
        info.isError ? (
          <MenuItem
            key="retry"
            disabled={info.isFetching || info.isPaused}
            onClick={() => info.refetch()}
          >
            Retry translation options
          </MenuItem>
        ) : null,
      ]
    : [];

  return (
    <>
      <IconButton
        ref={btn}
        size="small"
        aria-label={`More actions for ${name}`}
        data-testid={`field-more-${name}`}
        onClick={(e) => setAnchor(e.currentTarget)}
        sx={{ p: 0.5, color: "text.secondary" }}
      >
        <Iconify icon="solar:menu-dots-bold" width={16} />
      </IconButton>
      <Menu
        anchorEl={anchor}
        open={Boolean(anchor)}
        onClose={close}
        MenuListProps={{ dense: true, "data-testid": "field-more-menu" }}
      >
        {level === "targets"
          ? [
              <ListSubheader
                key="h"
                sx={{ typography: "s3", lineHeight: "28px" }}
              >
                {`Translate ${name} to`}
              </ListSubheader>,
              ...metadataItems,
              ...(!metadataUnavailable ? targets : []).map((t) => (
                <MenuItem
                  key={t.code}
                  data-testid={`field-translate-to-${t.code}`}
                  disabled={translate.isPending}
                  onClick={() => pick(t)}
                >
                  {t.name}
                </MenuItem>
              )),
              !metadataUnavailable && !targets.length ? (
                <ListSubheader key="empty" role="status">
                  {noTargetText(info.data, name, rowLabel)}
                </ListSubheader>
              ) : null,
            ]
          : [
              translateOff ? (
                <MenuItem
                  key="translate"
                  data-testid="field-translate"
                  disabled
                  aria-label="Translate to…"
                  aria-describedby={offId}
                  sx={{
                    alignItems: "flex-start",
                    whiteSpace: "normal",
                    maxWidth: 280,
                    "&.Mui-disabled": { opacity: 1 },
                  }}
                >
                  <ListItemIcon sx={{ mt: 0.25, opacity: 0.6 }}>
                    <Iconify icon="solar:translation-linear" width={16} />
                  </ListItemIcon>
                  <ListItemText
                    sx={{ my: 0 }}
                    primary="Translate to…"
                    secondary={translateOff}
                    primaryTypographyProps={{ color: "text.secondary" }}
                    secondaryTypographyProps={{
                      id: offId,
                      typography: "s3",
                      color: "text.secondary",
                    }}
                  />
                </MenuItem>
              ) : !metadataUnavailable && targets.length ? (
                <MenuItem
                  key="translate"
                  data-testid="field-translate"
                  disabled={translate.isPending}
                  onClick={() => setLevel("targets")}
                >
                  <ListItemIcon>
                    <Iconify icon="solar:translation-linear" width={16} />
                  </ListItemIcon>
                  Translate to…
                </MenuItem>
              ) : null,
              ...metadataItems,
              // integration: no comment on a field read as of an older version.
              canComment ? (
                <MenuItem
                  key="comment"
                  data-testid="field-comment"
                  onClick={() => {
                    close();
                    setSearchParams((p) =>
                      fieldCommentDeepLink(p, rowId, columnId),
                    );
                  }}
                >
                  <ListItemIcon>
                    <Iconify icon="solar:chat-round-line-linear" width={16} />
                  </ListItemIcon>
                  Comment on this field
                </MenuItem>
              ) : null,
            ]}
      </Menu>
    </>
  );
}

FieldCollabMenu.propTypes = {
  datasetId: PropTypes.string.isRequired,
  rowId: PropTypes.string.isRequired,
  columnId: PropTypes.string.isRequired,
  name: PropTypes.string.isRequired,
  rowLabel: PropTypes.string,
  autoOpen: PropTypes.bool,
  onTranslated: PropTypes.func.isRequired,
  canComment: PropTypes.bool,
  canTranslate: PropTypes.bool,
};
