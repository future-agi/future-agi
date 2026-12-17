// Test stand-in for ag-grid-react on the auto routing page. The decisions
// grid (the one that opens a row) is a bare marker whose props go to
// `store.props`; every other grid (Candidates, Set aside) renders its rows as
// a plain table, through the columns' getters, formatters and renderers, so a
// test reads what the reader sees.
import React, { createElement, forwardRef } from "react";

function cellContent(column, data) {
  const value = column.valueGetter
    ? column.valueGetter({ data })
    : column.field
      ? data[column.field]
      : undefined;
  const text = column.valueFormatter
    ? column.valueFormatter({ value, data })
    : value;
  if (column.cellRenderer) {
    return createElement(column.cellRenderer, {
      value,
      data,
      valueFormatted: text,
    });
  }
  return text == null ? "" : String(text);
}

export function mockAgGrid(store) {
  // eslint-disable-next-line react/prop-types
  return forwardRef(function MockGrid(props, _ref) {
    // eslint-disable-next-line react/prop-types
    const { onRowClicked, rowData = [], columnDefs = [] } = props;
    if (onRowClicked) {
      if (store) store.props = props;
      return <div data-testid="ag-grid" />;
    }
    return (
      <table data-testid="ag-grid-table">
        <thead>
          <tr>
            {columnDefs.map((column) => (
              <th key={column.colId || column.field}>{column.headerName}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rowData.map((data, index) => (
            <tr key={index}>
              {columnDefs.map((column) => (
                <td key={column.colId || column.field}>
                  {cellContent(column, data)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    );
  });
}
