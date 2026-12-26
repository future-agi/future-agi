import { useQuery } from "@tanstack/react-query";

import axios, { endpoints } from "src/utils/axios";

/** The invoice list of the Billing page, card payments for credits included. */
export function useInvoiceHistory({ enabled = true, ...options } = {}) {
  return useQuery({
    queryKey: ["v2-invoices"],
    queryFn: () => axios.get(endpoints.settings.v2.invoices),
    select: (res) => res.data?.result ?? {},
    enabled,
    meta: { errorHandled: true },
    ...options,
  });
}
