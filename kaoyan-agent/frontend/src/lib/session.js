// R50: 共享会话 id（原 App.jsx 模块级 _threadId）。
let threadId = null
export const getThreadId = () => threadId
export const setThreadId = (v) => { threadId = v }
