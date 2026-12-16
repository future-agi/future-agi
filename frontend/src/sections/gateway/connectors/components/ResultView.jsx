import React, { useId, useState } from "react";
import PropTypes from "prop-types";
import Box from "@mui/material/Box";
import Button from "@mui/material/Button";
import Table from "@mui/material/Table";
import TableBody from "@mui/material/TableBody";
import TableCell from "@mui/material/TableCell";
import TableContainer from "@mui/material/TableContainer";
import TableHead from "@mui/material/TableHead";
import TableRow from "@mui/material/TableRow";
import Typography from "@mui/material/Typography";
import useMediaQuery from "@mui/material/useMediaQuery";
import { useTheme } from "@mui/material/styles";

import { columnLabel, resultCellText, resultFields } from "../tool-form";
import HostText from "./HostText";

const SHOWN_ITEMS = 10;

// Keep the existing host and identifier breaks; numbers never break.
const isWord = (text) => /^\S+$/.test(text);
const isNumber = (text) => /^[-+]?\d[\d,]*(\.\d+)?(e[-+]?\d+)?$/i.test(text);
const WORD_WRAP = { wordBreak: "normal", overflowWrap: "normal" };
const TEXT_WRAP = { wordBreak: "normal", overflowWrap: "break-word" };
const cellWrap = (value) =>
  isWord(resultCellText(value)) ? WORD_WRAP : TEXT_WRAP;

function CellValue({ value }) {
  const text = resultCellText(value);
  if (!isWord(text) || isNumber(text)) return text;
  return <HostText breaks="id">{text}</HostText>;
}

CellValue.propTypes = { value: PropTypes.any };

const cardStyle = {
  border: "1px solid",
  borderColor: "divider",
  borderRadius: 1,
  p: 1.25,
  minWidth: 0,
};

const isGroup = (value) => value !== null && typeof value === "object";

function PreviewLimit({ total }) {
  return total > SHOWN_ITEMS ? (
    <Typography typography="s3" color="text.secondary">
      Showing the first {SHOWN_ITEMS} of {total} items.
    </Typography>
  ) : null;
}

PreviewLimit.propTypes = { total: PropTypes.number.isRequired };

function GroupContents({ value }) {
  if (!Array.isArray(value)) {
    const fields = resultFields(value);
    return fields.length ? (
      <FieldPairs fields={fields} />
    ) : (
      <Typography typography="s2" color="text.secondary">
        No fields to display.
      </Typography>
    );
  }
  return value.length ? (
    <>
      <Box component="ol" sx={{ my: 0, pl: 2.5, display: "grid", gap: 0.75 }}>
        {value.slice(0, SHOWN_ITEMS).map((item, index) => (
          <Box component="li" key={index} sx={{ overflowWrap: "anywhere" }}>
            {Array.isArray(item) ? (
              <FieldGroup label={`Item ${index + 1}`} value={item} />
            ) : isGroup(item) ? (
              <ResultFields value={item} />
            ) : (
              <CellValue value={item} />
            )}
          </Box>
        ))}
      </Box>
      <PreviewLimit total={value.length} />
    </>
  ) : (
    <Typography typography="s2" color="text.secondary">
      The list is empty.
    </Typography>
  );
}

GroupContents.propTypes = {
  value: PropTypes.oneOfType([PropTypes.object, PropTypes.array]).isRequired,
};

function ResultDisclosure({
  label,
  rawName,
  count,
  children,
  pair = false,
  initiallyOpen = false,
}) {
  const id = useId();
  const [open, setOpen] = useState(initiallyOpen);
  return (
    <Box sx={{ py: pair ? 0.25 : 0, minWidth: 0 }}>
      <Box component={pair ? "dt" : "div"}>
        <Button
          size="small"
          variant="outlined"
          title={rawName}
          aria-expanded={open}
          aria-controls={id}
          onClick={() => setOpen((current) => !current)}
          sx={{
            maxWidth: "100%",
            textAlign: "left",
            justifyContent: "flex-start",
            overflowWrap: "anywhere",
            gap: 0.75,
            "&::before": {
              content: '""',
              width: 6,
              height: 6,
              flexShrink: 0,
              borderBottom: "1px solid",
              borderRight: "1px solid",
              transform: open ? "rotate(45deg)" : "rotate(-45deg)",
            },
          }}
        >
          {`${label} · ${count}`}
        </Button>
      </Box>
      <Box
        component={pair ? "dd" : "div"}
        id={id}
        hidden={!open}
        sx={
          initiallyOpen
            ? { mt: 0.5 }
            : {
                m: 0,
                ml: 1.5,
                pl: 1,
                borderLeft: "1px solid",
                borderColor: "divider",
              }
        }
      >
        {open && children}
      </Box>
    </Box>
  );
}

ResultDisclosure.propTypes = {
  label: PropTypes.string.isRequired,
  rawName: PropTypes.string,
  count: PropTypes.string.isRequired,
  children: PropTypes.node.isRequired,
  pair: PropTypes.bool,
  initiallyOpen: PropTypes.bool,
};

function FieldGroup({ value, label, rawName, pair }) {
  return (
    <ResultDisclosure
      label={label}
      rawName={rawName}
      pair={pair}
      count={resultCellText(value)}
    >
      <GroupContents value={value} />
    </ResultDisclosure>
  );
}

FieldGroup.propTypes = {
  value: PropTypes.oneOfType([PropTypes.object, PropTypes.array]).isRequired,
  label: PropTypes.string.isRequired,
  rawName: PropTypes.string,
  pair: PropTypes.bool,
};

function FieldPairs({ fields }) {
  return (
    <Box component="dl" sx={{ m: 0 }}>
      {fields.map(({ key, label, rawName, value }) =>
        isGroup(value) ? (
          <FieldGroup
            key={key}
            value={value}
            label={label}
            rawName={rawName}
            pair
          />
        ) : (
          <Box
            key={key}
            sx={{
              display: "grid",
              gridTemplateColumns: "minmax(72px, 35%) minmax(0, 1fr)",
              gap: 1,
              py: 0.25,
            }}
          >
            <Typography
              component="dt"
              title={rawName}
              typography="s3"
              color="text.secondary"
              sx={{ overflowWrap: "anywhere" }}
            >
              {label}
            </Typography>
            <Typography
              component="dd"
              typography="s2"
              sx={{ m: 0, minWidth: 0, overflowX: "auto", ...cellWrap(value) }}
            >
              <CellValue value={value} />
            </Typography>
          </Box>
        ),
      )}
    </Box>
  );
}

FieldPairs.propTypes = { fields: PropTypes.array.isRequired };

export function ResultFields({ value }) {
  const fields = resultFields(value);
  return (
    <Box sx={cardStyle}>
      {fields.length ? (
        <FieldPairs fields={fields} />
      ) : (
        <Typography typography="s2" color="text.secondary">
          No fields to display.
        </Typography>
      )}
    </Box>
  );
}

ResultFields.propTypes = {
  value: PropTypes.oneOfType([PropTypes.object, PropTypes.array]).isRequired,
};

const ownValue = (item, column) =>
  Object.hasOwn(item, column) ? item[column] : undefined;

// The column cap keeps the table compact, but doesn't hide nested groups.
const overflowGroups = (item, columns) =>
  resultFields(item).filter(
    ({ key, value }) => isGroup(value) && !columns.includes(key),
  );

// On a phone each item is a card of its fields, one per line.
function ResultCards({ rows, columns, toolLabel }) {
  return (
    <Box
      component="ul"
      aria-label={`${toolLabel} items`}
      sx={{
        listStyle: "none",
        m: 0,
        p: 0,
        display: "flex",
        flexDirection: "column",
        gap: 1,
      }}
    >
      {rows.map((item, index) => (
        <Box component="li" key={index} sx={cardStyle}>
          <FieldPairs
            fields={[
              ...columns.map((column) => ({
                key: column,
                label: columnLabel(column),
                rawName: column,
                value: ownValue(item, column),
              })),
              ...overflowGroups(item, columns),
            ]}
          />
        </Box>
      ))}
    </Box>
  );
}

ResultCards.propTypes = {
  rows: PropTypes.array.isRequired,
  columns: PropTypes.array.isRequired,
  toolLabel: PropTypes.string.isRequired,
};

export function ResultTable({ list, toolLabel }) {
  const rows = list.items.slice(0, SHOWN_ITEMS);
  const theme = useTheme();
  const narrow = useMediaQuery(theme.breakpoints.down("sm"));
  const preview = (
    <Box sx={{ display: "flex", flexDirection: "column", gap: 0.5 }}>
      {narrow ? (
        <ResultCards rows={rows} columns={list.columns} toolLabel={toolLabel} />
      ) : (
        <TableContainer
          sx={{
            border: "1px solid",
            borderColor: "divider",
            borderRadius: 1,
            maxHeight: 320,
          }}
        >
          <Table size="small" stickyHeader aria-label={`${toolLabel} items`}>
            <TableHead>
              <TableRow>
                {list.columns.map((column) => (
                  <TableCell
                    key={column}
                    title={column}
                    sx={{ ...TEXT_WRAP, verticalAlign: "bottom" }}
                  >
                    {columnLabel(column)}
                  </TableCell>
                ))}
              </TableRow>
            </TableHead>
            <TableBody>
              {rows.map((item, index) => {
                const groups = overflowGroups(item, list.columns);
                return (
                  <React.Fragment key={index}>
                    <TableRow>
                      {list.columns.map((column) => {
                        const value = ownValue(item, column);
                        return (
                          <TableCell
                            key={column}
                            sx={{ ...cellWrap(value), verticalAlign: "top" }}
                          >
                            {isGroup(value) ? (
                              <FieldGroup
                                value={value}
                                label={columnLabel(column)}
                                rawName={column}
                              />
                            ) : (
                              <CellValue value={value} />
                            )}
                          </TableCell>
                        );
                      })}
                    </TableRow>
                    {groups.length > 0 && (
                      <TableRow
                        aria-label={`Additional fields for item ${index + 1}`}
                      >
                        <TableCell colSpan={list.columns.length}>
                          <FieldPairs fields={groups} />
                        </TableCell>
                      </TableRow>
                    )}
                  </React.Fragment>
                );
              })}
            </TableBody>
          </Table>
        </TableContainer>
      )}
      <PreviewLimit total={list.items.length} />
    </Box>
  );
  return list.rawName !== undefined ? (
    <ResultDisclosure
      label={columnLabel(list.rawName)}
      rawName={list.rawName}
      count={resultCellText(list.items)}
      initiallyOpen
    >
      {preview}
    </ResultDisclosure>
  ) : (
    preview
  );
}

ResultTable.propTypes = {
  list: PropTypes.object.isRequired,
  toolLabel: PropTypes.string.isRequired,
};
