import { create } from "src/utils/zustand";

const useRerunColumnInExperimentInStore = create((set) => ({
  selectedSourceId: null,
  setSelectedSourceId: (id) => set({ selectedSourceId: id }),
  // The sources whose output columns the view on screen offers to run again
  // (RenderCellRunningOptions); empty where nothing would answer the click.
  rerunSourceIds: [],
  setRerunSourceIds: (ids) => set({ rerunSourceIds: ids }),
}));

export const useRerunColumnInExperimentStoreShallow = (fun) =>
  useRerunColumnInExperimentInStore(fun);
