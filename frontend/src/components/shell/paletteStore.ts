import { create } from 'zustand';

interface PaletteState {
  shown: boolean;
  open: () => void;
  close: () => void;
  toggle: () => void;
}

export const usePaletteStore = create<PaletteState>(set => ({
  shown: false,
  open: () => set({ shown: true }),
  close: () => set({ shown: false }),
  toggle: () => set(s => ({ shown: !s.shown })),
}));
