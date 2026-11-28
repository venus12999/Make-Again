// 我的信箱 · 本地数据层（D-084 信箱原型移植）
// 口径：先从前端同学 HTML 原型（zip2）搬 5 封默认信 + maPost3 结构；
// 后端目前无「个人信件 CRUD」API（调研 docs/MAILBOX_PORT_SPEC.md 标 NOT_FOUND），
// 故先用本地 storage 跑通；后续接 service 时只替换本文件的读写实现。
const KEY = 'maPost3'

const DEFAULT_INBOX = [
  { id: 'm1', from: 'Make Again', to: '给你', date: '2026.11.26', body: '你好呀：\n\n这是你的第一封信。\n以后想说的话、想留住的那天，\n都可以写下来，投进这个小信箱。\n它会一直替你收着。', read: false },
  { id: 'm2', from: '三个月前的你', to: '给现在的我', date: '2026.08.26', body: '现在的你：\n\n希望你已经不用每天\n靠一杯咖啡撑过下午。\n希望那件睡不着的事，\n已经能笑着说出来了。', read: false },
  { id: 'm3', from: '小雨', to: '给你', date: '2026.10.31', body: '嘿：\n\n今天路过那家面馆，\n老板还记得我们点的是什么。\n下次一起去吧。', read: true },
  { id: 'm4', from: '妈妈', to: '给女儿', date: '2026.10.12', body: '天冷了，\n记得把那件厚外套拿出来。\n冰箱里给你包了饺子。', read: true },
  { id: 'm5', from: '阿树', to: '给老朋友', date: '2026.09.03', body: '那年夏天的海，\n我还留着你拍的那张照片。\n有空回来看看。', read: true }
]

function defaults () {
  return { color: '#B69ACB', mat: 'w', mode: 'auto', seal: 0, paper: 0, name: 'MAKE AGAIN', recent: [], inbox: DEFAULT_INBOX.slice(), sent: [] }
}

function load () {
  let st = defaults()
  try {
    const raw = wx.getStorageSync(KEY)
    if (raw) Object.assign(st, raw)
  } catch (_) {}
  if (!Array.isArray(st.inbox) || !st.inbox.length) st.inbox = DEFAULT_INBOX.slice()
  if (!Array.isArray(st.sent)) st.sent = []
  return st
}

function save (st) {
  try { wx.setStorageSync(KEY, st) } catch (_) {}
}

function markRead (id) {
  const st = load()
  const letter = st.inbox.find(l => l.id === id)
  if (letter && !letter.read) { letter.read = true; save(st) }
  return letter || null
}

function unreadCount () {
  return load().inbox.filter(l => !l.read).length
}

function sendLetter ({ to, from, greeting, body, sign, date }) {
  const st = load()
  const letter = {
    id: 's' + Date.now(), from: from || st.name || 'MAKE AGAIN', to: to || '给你',
    greet: greeting || '', date: date || formatDate(new Date()), body: body || '',
    sign: sign || '', read: true
  }
  st.sent.unshift(letter)
  save(st)
  return letter
}

function formatDate (d) {
  const p = n => ('0' + n).slice(-2)
  return d.getFullYear() + '.' + p(d.getMonth() + 1) + '.' + p(d.getDate())
}

module.exports = { load, save, markRead, unreadCount, sendLetter, formatDate, DEFAULT_INBOX }
