// 我的信箱 · 页面控制器（D-084 从前端同学 HTML 原型 zip2 移植）
// 状态：home（信箱）→ stack（信堆）→ read（读信/回信）→ 寄出回 home
// 动画用 wx.createAnimation（HTML 原型的 Web Animations API 在小程序不可用）
const mail = require('../../utils/mail-store')
const { showError } = require('../../utils/ui')

const wait = ms => new Promise(r => setTimeout(r, ms))

Page({
  data: {
    view: 'home',          // home | stack | read | compose
    busy: false,
    letters: [],           // 信堆
    current: -1,           // 当前读的信 index
    letter: null,          // 当前信对象
    unread: 0,
    // 回信表单
    to: '', from: '', greeting: '亲爱的你', body: '', sign: '', date: '',
    // 动画对象
    doorAnim: {}, stackAnim: {}, paperAnim: {}, sealAnim: {}, flyAnim: {},
    typed: '',             // 打字机正文
    sentCount: 0
  },

  onLoad () { this.setData({ date: mail.formatDate(new Date()) }) },
  onShow () { this.refresh() },

  refresh () {
    const st = mail.load()
    this.setData({ letters: st.inbox, unread: st.inbox.filter(l => !l.read).length, sentCount: st.sent.length, name: st.name || 'MAKE AGAIN' })
  },

  anim (name, opt) {
    const a = wx.createAnimation({ duration: opt.duration || 400, timingFunction: opt.timing || 'ease-in-out' })
    opt.run(a)
    this.setData({ [name]: a.export() })
  },

  // HOME → STACK：开门 → 信堆展开
  async openBox () {
    if (this.data.busy) return
    this.setData({ busy: true })
    this.anim('doorAnim', { duration: 900, timing: 'ease-out', run: a => a.rotateY(-105).step() })
    await wait(650)
    this.setData({ view: 'stack' })
    this.anim('stackAnim', { duration: 600, run: a => a.opacity(1).scale(1).step() })
    await wait(400)
    this.setData({ busy: false })
  },

  // STACK → HOME
  async closeBox () {
    if (this.data.busy) return
    this.setData({ busy: true, view: 'home' })
    this.anim('doorAnim', { duration: 700, run: a => a.rotateY(0).step() })
    await wait(500)
    this.setData({ busy: false })
  },

  // STACK → READ：翻面 → 抽纸 → 打字
  async openLetter (e) {
    if (this.data.busy) return
    const idx = Number(e.currentTarget.dataset.idx)
    const letter = this.data.letters[idx]
    if (!letter) return
    this.setData({ busy: true, view: 'read', current: idx, letter, typed: '' })
    mail.markRead(letter.id)
    this.anim('paperAnim', { duration: 700, run: a => a.opacity(0).translateY(-30).step() })
    await wait(400)
    this.anim('paperAnim', { duration: 800, run: a => a.opacity(1).translateY(0).rotateX(0).step() })
    await wait(400)
    this.typeText(letter.body)
    this.setData({ busy: false })
    this.refresh()
  },

  typeText (text) {
    if (this._typer) clearInterval(this._typer)
    let i = 0
    this.setData({ typed: '' })
    this._typer = setInterval(() => {
      i += 1
      if (i > text.length) { clearInterval(this._typer); return }
      this.setData({ typed: text.slice(0, i) })
    }, 28)
  },

  closeLetter () {
    if (this._typer) clearInterval(this._typer)
    this.setData({ view: 'stack', letter: null, typed: '' })
  },

  // READ → COMPOSE（回信）
  reply () {
    const l = this.data.letter || {}
    this.setData({ view: 'compose', to: l.from || '', from: this.data.name || 'MAKE AGAIN', greeting: '亲爱的你', body: '', sign: '' })
  },

  onField (e) { const k = e.currentTarget.dataset.k; this.setData({ [k]: e.detail.value }) },

  // COMPOSE → 寄出动画 → HOME
  async send () {
    if (this.data.busy || !this.data.body.trim()) return
    this.setData({ busy: true })
    try {
      mail.sendLetter({
        to: this.data.to, from: this.data.from, greeting: this.data.greeting,
        body: this.data.body, sign: this.data.sign, date: this.data.date
      })
    } catch (e) { showError(e) }
    this.anim('flyAnim', { duration: 1000, run: a => a.translateY(-320).scale(0.3).opacity(0).step() })
    this.anim('sealAnim', { duration: 600, run: a => a.scale(1.3).opacity(0).step() })
    await wait(800)
    this.setData({ view: 'home', busy: false, body: '', flyAnim: {}, sealAnim: {} })
    this.refresh()
    wx.showToast({ title: '已寄出', icon: 'success' })
  },

  backToHome () { this.setData({ view: 'home', letter: null }) }
})
