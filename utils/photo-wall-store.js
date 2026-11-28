// 照片墙本地数据层（D-085 从 zip3 照片墙原型移植）
// 数据优先取后端 listCollection('photos')（cloud-service 已接 GET /api/photo/{uid}），
// 展示字段（相框/位置/翻面文字）用本地覆盖层 maWallMini，不污染后端对象。
const KEY = 'maWallMini'
const service = require('./service')

// 9 张示例照片（zip3 gen.py 生成，空态占位）
const SAMPLES = [
  { id: 'g_cafe', src: '/assets/photo-wall/g_cafe.jpeg', title: '那家咖啡馆', date: '2025.04', place: '街角', note: '我们总在靠窗的位置坐很久。' },
  { id: 'g_sakura', src: '/assets/photo-wall/g_sakura.jpeg', title: '樱花季', date: '2025.03', place: '公园', note: '你说粉色的花像那时候的心情。' },
  { id: 'g_mistlake', src: '/assets/photo-wall/g_mistlake.jpeg', title: '雾里的湖', date: '2024.10', place: '湖边', note: '清晨的雾还没散，水面很安静。' },
  { id: 'g_pinkmoon', src: '/assets/photo-wall/g_pinkmoon.jpeg', title: '粉色的月亮', date: '2024.09', place: '阳台', note: '那晚的月亮是粉色的，你拍下来了。' },
  { id: 'g_citynight', src: '/assets/photo-wall/g_citynight.jpeg', title: '城市的夜', date: '2024.08', place: '下班路上', note: '路灯一盏盏亮起来。' },
  { id: 'g_sunset', src: '/assets/photo-wall/g_sunset.jpeg', title: '最后一次日落', date: '2024.07', place: '海边', note: '那天我们 together 看了很久。' },
  { id: 'g_stars', src: '/assets/photo-wall/g_stars.jpeg', title: '星空', date: '2024.06', place: '山上', note: '星星很多，你想数清楚。' },
  { id: 'g_balloon', src: '/assets/photo-wall/g_balloon.jpeg', title: '气球', date: '2024.05', place: '集市', note: '你买了一个气球给我。' },
  { id: 'g_snowwindow', src: '/assets/photo-wall/g_snowwindow.jpeg', title: '窗上的雪', date: '2024.01', place: '家里', note: '冬天，窗外在下雪。' }
]

function loadLocal () {
  try { return wx.getStorageSync(KEY) || { items: [], lit: true } } catch (_) { return { items: [], lit: true } }
}
function saveLocal (data) { try { wx.setStorageSync(KEY, data) } catch (_) {} }

// 合并：后端照片（真实）+ 本地覆盖（展示字段/文字）；后端为空时用示例图空态
function photos () {
  let backend = []
  try { backend = service.listCollection('photos') || [] } catch (_) {}
  const local = loadLocal()
  const override = {}
  ;(local.items || []).forEach(x => { override[x.id] = x })
  if (backend.length) {
    return backend.map((p, i) => Object.assign({
      id: p.photo_id || p.id, src: p.photo_url, title: p.title || '照片',
      date: (p.created_at || '').slice(0, 10), place: '', note: p.description || '',
      frame: i % 4, flipped: false
    }, override[p.photo_id || p.id] || {}))
  }
  // 空态：9 张示例图 + 本地编辑覆盖
  return SAMPLES.map((s, i) => Object.assign({ frame: i % 4, flipped: false }, s, override[s.id] || {}))
}

function update (id, patch) {
  const local = loadLocal()
  const idx = (local.items || []).findIndex(x => x.id === id)
  const base = idx >= 0 ? local.items[idx] : { id }
  const item = Object.assign({}, base, patch)
  if (idx >= 0) local.items[idx] = item; else (local.items = local.items || []).push(item)
  saveLocal(local)
  return item
}

function setLit (lit) { const d = loadLocal(); d.lit = !!lit; saveLocal(d) }
function isLit () { return loadLocal().lit !== false }

module.exports = { photos, update, setLit, isLit, SAMPLES }
