// 照片墙 · D-085 从 zip3 HTML 原型移植（软木板照片网格 + 翻面记录卡）
const wall = require('../../utils/photo-wall-store')

Page({
  data: { photos: [], lit: true, detail: null, editing: false, editTitle: '', editDate: '', editPlace: '', editNote: '' },

  onShow () { this.refresh() },
  back () { wx.navigateBack({ fail: () => wx.switchTab({ url: '/pages/collection/collection' }) }) },
  noop () {},
  refresh () { this.setData({ photos: wall.photos(), lit: wall.isLit() }) },

  toggleLight () { const lit = !this.data.lit; wall.setLit(lit); this.setData({ lit }) },

  openPhoto (e) {
    const id = e.currentTarget.dataset.id
    const p = this.data.photos.find(x => x.id === id)
    if (p) this.setData({ detail: p, editing: false })
  },
  closePhoto () { this.setData({ detail: null, editing: false }) },
  flip () { const d = Object.assign({}, this.data.detail); d.flipped = !d.flipped; this.setData({ detail: d }) },

  longPress (e) {
    const id = e.currentTarget.dataset.id
    wx.showActionSheet({
      itemList: ['查看/翻面', '编辑记录', '置顶'],
      success: r => {
        if (r.tapIndex === 0) this.openPhoto(e)
        else if (r.tapIndex === 1) { this.openPhoto(e); this.startEdit() }
        else if (r.tapIndex === 2) { wall.update(id, { top: true }); this.refresh(); wx.showToast({ title: '已置顶' }) }
      }
    })
  },

  startEdit () {
    const d = this.data.detail || {}
    this.setData({ editing: true, editTitle: d.title || '', editDate: d.date || '', editPlace: d.place || '', editNote: d.note || '' })
  },
  onField (e) { this.setData({ ['edit' + e.currentTarget.dataset.k]: e.detail.value }) },
  saveEdit () {
    const d = this.data.detail
    if (!d) return
    const item = wall.update(d.id, { title: this.data.editTitle, date: this.data.editDate, place: this.data.editPlace, note: this.data.editNote })
    this.setData({ detail: Object.assign({}, d, item, { flipped: true }), editing: false })
    this.refresh()
    wx.showToast({ title: '已保存' })
  },

  addPhoto () {
    // 复刻 zip3 的 input[type=file]：wx.chooseMedia，接后端 /api/photo/upload（cloud-service 无 multipart，用 wx.uploadFile）
    wx.chooseMedia({ count: 1, mediaType: ['image'], success: res => {
      const file = res.tempFiles[0]
      wall.update('local-' + Date.now(), { src: file.tempFilePath, title: '新照片', date: '', place: '', note: '', local: true })
      this.refresh()
      wx.showToast({ title: '已挂到墙上（本地）' })
    }})
  }
})
