import React, { useEffect, useLayoutEffect, useRef, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Typography from "@mui/material/Typography";

import SandboxIcon from "../components/SandboxIcon";
import { CODE_FONT } from "../lib/codeCells";

const END_PX = 24;

/**
 * Printed text of a cell. Wide lines scroll, so columns stay in line. With
 * `follow` the newest line stays in sight, unless somebody has scrolled up.
 */
export const CodeText = React.memo(function CodeText({
  children,
  testId,
  color = "text.primary",
  follow = false,
  sx,
}) {
  const box = useRef(null);
  const atEnd = useRef(true);
  useLayoutEffect(() => {
    if (follow && atEnd.current)
      box.current.scrollTop = box.current.scrollHeight;
  }, [follow, children]);
  return (
    <Box
      component="pre"
      ref={box}
      onScroll={({
        currentTarget: { scrollHeight, scrollTop, clientHeight },
      }) => {
        atEnd.current = scrollHeight - scrollTop - clientHeight < END_PX;
      }}
      data-testid={testId}
      sx={{
        ...CODE_FONT,
        m: 0,
        color,
        whiteSpace: "pre",
        overflow: "auto",
        maxHeight: 420,
        ...sx,
      }}
    >
      {children}
    </Box>
  );
});

CodeText.propTypes = {
  children: PropTypes.node,
  testId: PropTypes.string,
  color: PropTypes.string,
  follow: PropTypes.bool,
  sx: PropTypes.object,
};

const PICTURE = PropTypes.shape({
  src: PropTypes.string.isRequired,
  extension: PropTypes.string.isRequired,
  // True when it is drawn only after a press on "Draw this picture".
  ask: PropTypes.bool,
  // True when it is too much for the page, so there is no such button.
  fileOnly: PropTypes.bool,
});

function DownloadPicture({ image, name, takesFocus = false }) {
  const button = useRef(null);
  useEffect(() => {
    if (takesFocus) button.current?.focus({ preventScroll: true });
  }, [takesFocus]);
  return (
    <Button
      ref={button}
      component="a"
      href={image.src}
      download={`${name}.${image.extension}`}
      size="small"
      color="inherit"
      startIcon={<SandboxIcon name="download" size={14} />}
      data-testid="code-cell-download"
      sx={{ alignSelf: "flex-start" }}
    >
      Download
    </Button>
  );
}

DownloadPicture.propTypes = {
  image: PICTURE.isRequired,
  name: PropTypes.string.isRequired,
  takesFocus: PropTypes.bool,
};

/** A long line of text wraps; the columns of a table stay in line. */
function TextResult({ text, isTable = false }) {
  return (
    <CodeText
      testId="code-cell-result"
      sx={
        isTable
          ? undefined
          : { whiteSpace: "pre-wrap", overflowWrap: "anywhere" }
      }
    >
      {text}
    </CodeText>
  );
}

TextResult.propTypes = {
  text: PropTypes.string.isRequired,
  isTable: PropTypes.bool,
};

function ResultImage({ image, text, name }) {
  const [broken, setBroken] = useState(false);
  if (broken) {
    return (
      <>
        {text && <TextResult text={text} />}
        <Typography typography="s2" color="text.secondary">
          Your browser can&apos;t show this picture. Download it to look at it.
        </Typography>
        <DownloadPicture image={image} name={name} />
      </>
    );
  }
  return (
    <Box
      sx={{
        display: "flex",
        flexDirection: "column",
        alignItems: "flex-start",
        gap: 0.5,
      }}
    >
      <Box
        component="img"
        src={image.src}
        alt={text || name}
        data-testid="code-cell-image"
        onError={() => setBroken(true)}
        // Charts are drawn for paper: dark labels on a transparent or white ground.
        sx={{
          display: "block",
          maxWidth: "100%",
          maxHeight: 520,
          objectFit: "contain",
          bgcolor: "common.white",
          border: "1px solid",
          borderColor: "divider",
          borderRadius: 0.5,
        }}
      />
      {/* The button that asked for the picture is gone. */}
      <DownloadPicture image={image} name={name} takesFocus={image.ask} />
    </Box>
  );
}

ResultImage.propTypes = {
  image: PICTURE.isRequired,
  text: PropTypes.string,
  name: PropTypes.string.isRequired,
};

function ResultTable({ table }) {
  return (
    <Box>
      <Box sx={{ maxWidth: "100%", maxHeight: 420, overflow: "auto" }}>
        <Box
          component="table"
          data-testid="code-cell-table"
          sx={{
            ...CODE_FONT,
            borderCollapse: "collapse",
            "& th, & td": {
              px: 1,
              py: 0.25,
              textAlign: "right",
              whiteSpace: "nowrap",
              borderBottom: "1px solid",
              borderColor: "divider",
            },
            "& th": { fontWeight: "fontWeightMedium" },
          }}
        >
          <tbody>
            {table.rows.map((row, index) => (
              // The rows are one fixed answer: their order never changes.
              <tr key={index}>
                {row.map((cell, column) => {
                  const Cell = cell.head ? "th" : "td";
                  return (
                    <Cell key={column} colSpan={cell.span} rowSpan={cell.down}>
                      {cell.text}
                    </Cell>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </Box>
      </Box>
      {(table.more > 0 || table.caption) && (
        <Typography typography="s2" color="text.secondary" sx={{ pt: 0.5 }}>
          {[
            table.caption,
            table.more > 0 && `${table.more} more rows not shown`,
          ]
            .filter(Boolean)
            .join(" · ")}
        </Typography>
      )}
    </Box>
  );
}

ResultTable.propTypes = {
  table: PropTypes.shape({
    rows: PropTypes.array.isRequired,
    more: PropTypes.number,
    caption: PropTypes.string,
  }).isRequired,
};

/** Offers a picture that may take long to draw. */
function PictureOffer({ image, text, name, onDraw }) {
  return (
    <>
      {text && <TextResult text={text} />}
      <Typography typography="s2" color="text.secondary">
        {image.fileOnly
          ? "This picture can't be shown here: it is too large, too complicated or not complete. Download it to look at it."
          : "This picture is drawn when you ask for it. A large one can hold up the page for a while."}
      </Typography>
      <Box sx={{ display: "flex", flexWrap: "wrap", gap: 1 }}>
        {!image.fileOnly && (
          <Button
            size="small"
            variant="outlined"
            color="inherit"
            onClick={onDraw}
            data-testid="code-cell-draw"
          >
            Draw this picture
          </Button>
        )}
        <DownloadPicture image={image} name={name} />
      </Box>
    </>
  );
}

PictureOffer.propTypes = {
  image: PICTURE.isRequired,
  text: PropTypes.string,
  name: PropTypes.string.isRequired,
  onDraw: PropTypes.func.isRequired,
};

/** One result of a cell, as `richResult` gives it: a chart, a table or text. */
function CodeResult({ result, name }) {
  const { image, table, text, page, note } = result;
  const [asText, setAsText] = useState(false);
  const [asked, setAsked] = useState(false);
  // The text form has every row, unless it is only the name of an object.
  const hasMoreRows =
    table?.more > 0 && text.split("\n").length > table.rows.length;
  return (
    <>
      {image && (asked || !image.ask) && (
        <ResultImage image={image} text={text} name={name} />
      )}
      {image && image.ask && !asked && (
        <PictureOffer
          image={image}
          text={text}
          name={name}
          onDraw={() => setAsked(true)}
        />
      )}
      {table && !asText && <ResultTable table={table} />}
      {!image && (!table || asText) && text && (
        <TextResult text={text} isTable={Boolean(table)} />
      )}
      {hasMoreRows && (
        <Button
          size="small"
          color="inherit"
          onClick={() => setAsText((before) => !before)}
          data-testid="code-cell-as-text"
          sx={{ alignSelf: "flex-start" }}
        >
          {asText ? "Show as table" : "Show all rows as text"}
        </Button>
      )}
      {note && (
        <Typography typography="s2" color="text.secondary">
          {note}
        </Typography>
      )}
      {page && <DownloadPicture image={page} name={name} />}
    </>
  );
}

CodeResult.propTypes = {
  result: PropTypes.shape({
    image: PICTURE,
    table: PropTypes.object,
    text: PropTypes.string,
    page: PICTURE,
    note: PropTypes.string,
  }).isRequired,
  name: PropTypes.string.isRequired,
};

// Typing in the cell above must not draw every table on the page again.
export default React.memo(CodeResult);
