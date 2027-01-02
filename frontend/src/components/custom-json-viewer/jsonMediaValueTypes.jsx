import React, { useState } from "react";
import PropTypes from "prop-types";
import * as TexteaJsonViewer from "@textea/json-viewer";
import { Chip, DialogContent } from "@mui/material";
import { ClosableDialog } from "src/components/custom-dialog";
import { InlineAudio } from "src/components/inline-audio/inline-row-audio";
import {
  isAudioValue,
  isImageValue,
  isRemoteMediaUrl,
  sanitizeMediaSrc,
} from "./media-utils";

export const JsonImagePreview = ({ value }) => {
  const safeSrc = sanitizeMediaSrc(value, "image");
  const isRemote = isRemoteMediaUrl(safeSrc);
  const [revealed, setRevealed] = useState(!isRemote);
  const [zoomOpen, setZoomOpen] = useState(false);

  if (!safeSrc) return <span>{value}</span>;

  if (!revealed) {
    return (
      <Chip
        size="small"
        variant="outlined"
        label="Preview image"
        clickable
        onClick={(e) => {
          e.stopPropagation();
          setRevealed(true);
        }}
      />
    );
  }

  return (
    <>
      <img
        width={150}
        src={safeSrc}
        alt="Image preview"
        referrerPolicy="no-referrer"
        style={{ display: "inline-block", cursor: "pointer" }}
        onClick={(e) => {
          e.stopPropagation();
          setZoomOpen(true);
        }}
      />
      <ClosableDialog
        open={zoomOpen}
        onClose={() => setZoomOpen(false)}
        maxWidth={false}
        PaperProps={{ sx: { maxWidth: 960 } }}
      >
        <DialogContent sx={{ bgcolor: "background.paper" }}>
          <img
            src={safeSrc}
            alt="Full image preview"
            referrerPolicy="no-referrer"
            style={{ width: "100%" }}
          />
        </DialogContent>
      </ClosableDialog>
    </>
  );
};

JsonImagePreview.propTypes = {
  value: PropTypes.string,
};

export const JsonAudioPreview = ({ value }) => {
  const safeSrc = sanitizeMediaSrc(value, "audio");
  const [revealed, setRevealed] = useState(false);

  if (!safeSrc) return <span>{value}</span>;

  if (!revealed) {
    return (
      <Chip
        size="small"
        variant="outlined"
        label="Preview audio"
        clickable
        onClick={(e) => {
          e.stopPropagation();
          setRevealed(true);
        }}
      />
    );
  }

  return (
    <span onClick={(e) => e.stopPropagation()}>
      <InlineAudio src={safeSrc} />
    </span>
  );
};

JsonAudioPreview.propTypes = {
  value: PropTypes.string,
};

const defineType = (config) => {
  const fn = Object.keys(TexteaJsonViewer).includes("defineDataType")
    ? TexteaJsonViewer.defineDataType
    : undefined;
  return typeof fn === "function" ? fn(config) : config;
};

export const jsonImageType = defineType({
  is: (value) => isImageValue(value),
  Component: JsonImagePreview,
});

export const jsonAudioType = defineType({
  is: (value) => isAudioValue(value),
  Component: JsonAudioPreview,
});

export const JSON_MEDIA_VALUE_TYPES = [jsonImageType, jsonAudioType];
