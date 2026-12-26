import React from "react";
import PropTypes from "prop-types";

// The Connectors page opens on its card grid; the tests that load this
// stand-in read the comparison table, so loading it picks the List layout
// (the page's saved choice, IntegrationsSection LAYOUT_STORAGE_KEY). It runs
// when the test file's imports load, before any render. A test that clears
// localStorage sets it again (see IntegrationsSection.grid-ux.test.jsx).
export const LAYOUT_STORAGE_KEY = "gateway-integrations-layout-v1";
window.localStorage.setItem(LAYOUT_STORAGE_KEY, "list");

// A stand-in for ag-grid-react in jsdom (which has no layout for AG Grid's
// virtual rows): a plain table that renders every visible column the way
// the grid would, through its cellRenderer or valueGetter, and reports row
// clicks and Enter on a row as the grid does.
function cellValue(column, data) {
  if (column.valueGetter) return column.valueGetter({ data });
  return column.field ? data[column.field] : undefined;
}

function Cell({ column, data }) {
  const value = cellValue(column, data);
  const selected = column.cellRendererSelector?.({ data, value });
  if (selected?.component || column.cellRenderer) {
    const Renderer = selected?.component || column.cellRenderer;
    return <Renderer data={data} value={value} />;
  }
  if (column.valueFormatter) return column.valueFormatter({ data, value });
  return value ?? "";
}

Cell.propTypes = { column: PropTypes.object, data: PropTypes.object };

export function AgGridReact({
  rowData,
  columnDefs,
  getRowId,
  onRowClicked,
  onCellKeyDown,
}) {
  const columns = columnDefs.filter((column) => !column.hide);
  return (
    <table data-testid="ag-grid-mock">
      <thead>
        <tr>
          {columns.map((column) => (
            <th key={column.colId}>{column.headerName}</th>
          ))}
        </tr>
      </thead>
      <tbody>
        {(rowData || []).map((data) => (
          <tr
            key={getRowId ? getRowId({ data }) : data.id}
            data-testid={`row-${data.id}`}
            onClick={(event) => onRowClicked?.({ data, event })}
            onKeyDown={(event) => onCellKeyDown?.({ data, event })}
          >
            {columns.map((column, index) => {
              // A cell that spans (column colSpan) swallows the cells after it.
              const covered = columns
                .slice(0, index)
                .some(
                  (before, at) =>
                    at + (before.colSpan?.({ data }) || 1) > index,
                );
              if (covered) return null;
              return (
                <td
                  key={column.colId}
                  data-col={column.colId}
                  colSpan={column.colSpan?.({ data }) || 1}
                >
                  <Cell column={column} data={data} />
                </td>
              );
            })}
          </tr>
        ))}
      </tbody>
    </table>
  );
}

AgGridReact.propTypes = {
  rowData: PropTypes.array,
  columnDefs: PropTypes.array.isRequired,
  getRowId: PropTypes.func,
  onRowClicked: PropTypes.func,
  onCellKeyDown: PropTypes.func,
};
