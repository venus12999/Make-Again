// 昼夜主题（D-086 从 zip4 liquid-chat.html 移植的"跟随时段+手动记住"语义）
// 小程序无 WebGL 真折射玻璃（HTML 原型核心），保留用户可感知的昼夜切换；
// 玻璃质感继续用 chat.wxss 已有的 backdrop-filter（不重复实现）。
const KEY = 'maTheme'

// 返回 'dark' | 'light'：手动选过就记住，否则跟当地时段（6:00–18:00 白天）
function mode () {
  let saved = null
  try { saved = wx.getStorageSync(KEY) } catch (_) {}
  if (saved === 'dark' || saved === 'light') return saved
  const h = new Date().getHours()
  return (h >= 6 && h < 18) ? 'light' : 'dark'
}

function isDark () { return mode() === 'dark' }

function toggle () {
  const next = isDark() ? 'light' : 'dark'
  try { wx.setStorageSync(KEY, next) } catch (_) {}
  return next
}

module.exports = { mode, isDark, toggle }
