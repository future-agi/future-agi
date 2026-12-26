import axios, { endpoints } from "src/utils/axios";

export const fetchExportColumns = (projectId, rowType, filtersJson) =>
  axios
    .get(endpoints.project.createBulkExport, {
      params: {
        project_id: projectId,
        row_type: rowType,
        filters: filtersJson,
      },
    })
    .then(({ data }) => data.fields);
