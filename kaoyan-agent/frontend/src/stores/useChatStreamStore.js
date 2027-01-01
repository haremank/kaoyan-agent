// Zustand transient streaming store: only the active assistant message subscribes to token deltas,
// avoiding full ChatPage tree re-renders on every SSE chunk.
import { create } from 'zustand'

export const useChatStreamStore = create((set) => ({
  activeId: '',
  text: '',
  thinking: '',
  isStreaming: false,
  startStream: (aid, initialText = '') =>
    set({ activeId: aid, text: initialText, thinking: '', isStreaming: true }),
  appendChunk: (dt = '', dk = '') =>
    set((state) => ({
      text: dt ? state.text + dt : state.text,
      thinking: dk ? state.thinking + dk : state.thinking,
    })),
  stopStream: () =>
    set({ activeId: '', text: '', thinking: '', isStreaming: false }),
}))
