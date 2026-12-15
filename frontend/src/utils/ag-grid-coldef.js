export const getColDefCol = (colDef) => colDef?.context?.col ?? colDef?.col;

export const getColDefDataType = (colDef) =>
  colDef?.context?.dataType ?? colDef?.dataType;

export const getColDefOriginType = (colDef) =>
  colDef?.context?.originType ?? colDef?.originType;
