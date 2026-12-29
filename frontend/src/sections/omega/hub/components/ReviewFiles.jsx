import React, { useEffect, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";

import { useReviewFile, useReviewPicture } from "../api/queries";
import { findingsByFile, marksFor } from "../lib/report";

import FileTree from "./FileTree";
import FileViewer, { isPicture } from "./FileViewer";

// A local address for a picture's bytes, given back when they change or the
// page closes. Null until there is one for these bytes.
function useLocalUrl(blob) {
  const [made, setMade] = useState(null);
  useEffect(() => {
    if (!blob) return undefined;
    const url = URL.createObjectURL(blob);
    setMade({ blob, url });
    return () => URL.revokeObjectURL(url);
  }, [blob]);
  return blob && made?.blob === blob ? made.url : null;
}

// The submission's files for a reviewer (SPEC §5.2): the tree with per-file
// findings, and a viewer that shows the chosen file whole: a picture as a
// picture, anything else as plain text with each finding's line marked. The
// page may choose the file (a flag's place opens its file here); otherwise
// the first file with a finding opens.
export default function ReviewFiles({ submission, selected, onSelect }) {
  const byFile = findingsByFile(submission.report);
  const files = submission.files || [];
  const first =
    Object.keys(byFile)[0] ||
    files.find((f) => /\.(m?[jt]s|tsx)$/.test(f.path))?.path ||
    files[0]?.path;
  const [own, setOwn] = useState(first);
  const path = selected || own;
  const choose = (next) => {
    setOwn(next);
    onSelect?.(next);
  };
  const image = isPicture(path);
  const file = useReviewFile(submission.id, image ? null : path);
  const picture = useReviewPicture(submission.id, image ? path : null);
  const imageUrl = useLocalUrl(picture.data);
  const shown = image ? picture : file;
  const opening = Boolean(picture.data) && !imageUrl;
  return (
    <Box
      data-testid="hub-review-files"
      sx={{
        display: "grid",
        gap: 2,
        gridTemplateColumns: { xs: "1fr", lg: "240px minmax(0, 1fr)" },
        alignItems: "start",
      }}
    >
      <FileTree
        files={files}
        selected={path}
        onSelect={choose}
        findingsByFile={byFile}
      />
      <FileViewer
        path={path}
        text={file.data}
        imageUrl={imageUrl}
        isLoading={shown.isLoading || opening}
        error={shown.error}
        marks={marksFor(path, { report: submission.report })}
      />
    </Box>
  );
}

ReviewFiles.propTypes = {
  submission: PropTypes.object.isRequired,
  selected: PropTypes.string,
  onSelect: PropTypes.func,
};
