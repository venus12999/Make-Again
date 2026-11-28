// 照片墙核验（D-085）：页面文件 / wxml 配平 / 入口 / 素材 / 数据层
const fs = require('node:fs')
const path = require('node:path')
const root = path.resolve(__dirname, '..')
const read = f => fs.readFileSync(path.join(root, f), 'utf8')
let pass = 0, fail = 0
const ok = (c, m) => { if (c) { pass++; console.log('  PASS', m) } else { fail++; console.log('  FAIL', m) } }

console.log('=== 照片墙核验 D-085 ===')
const app = JSON.parse(read('app.json'))
ok(app.pages.includes('pages/photo-wall/photo-wall'), 'app.json 注册 photo-wall')
for (const ext of ['js','json','wxml','wxss']) ok(fs.existsSync(path.join(root, 'pages/photo-wall/photo-wall.' + ext)), 'photo-wall.' + ext + ' 存在')
const wxml = read('pages/photo-wall/photo-wall.wxml')
ok((wxml.match(/<view[\s>]/g)||[]).length === (wxml.match(/<\/view>/g)||[]).length, 'wxml view 配平')
ok(wxml.includes('pw-flipped') && wxml.includes('bindlongpress'), '翻面+长按菜单已接')
const js = read('pages/photo-wall/photo-wall.js')
for (const m of ['openPhoto','flip','saveEdit','toggleLight','wall.photos','wall.update']) ok(js.includes(m), 'js 含 ' + m)
const colWxml = read('pages/collection/collection.wxml'), colJs = read('pages/collection/collection.js')
ok(colWxml.includes('openPhotoWall') && colJs.includes('pages/photo-wall/photo-wall'), 'collection 照片peg入口接线')
const dir = path.join(root, 'assets/photo-wall')
const files = fs.existsSync(dir) ? fs.readdirSync(dir) : []
ok(files.filter(f => f.startsWith('g_')).length === 9, '9 张示例照片 (实际 ' + files.filter(f=>f.startsWith('g_')).length + ')')
for (const k of ['washi.webp','st0.webp','g_cafe.jpeg']) ok(fs.existsSync(path.join(dir,k)), '素材 ' + k)

// 数据层（mock wx + service）
global.wx = { _d:{}, getStorageSync(k){return this._d[k]}, setStorageSync(k,v){this._d[k]=v} }
const servicePath = path.join(root, 'utils/service.js')
require.cache[servicePath] = { id:servicePath, filename:servicePath, loaded:true, exports:{ listCollection:() => [] } }
const wall = require(path.join(root, 'utils/photo-wall-store.js'))
const photos = wall.photos()
ok(photos.length === 9, '空态 9 张示例图 (实际 ' + photos.length + ')')
const item = wall.update(photos[0].id, { title:'测试标题', note:'测试记录' })
ok(item.title === '测试标题' && wall.photos()[0].title === '测试标题', 'update 写回并生效')
ok(wall.isLit() === true, '灯默认亮')

console.log('\n结果: pass=' + pass + ' fail=' + fail)
process.exit(fail ? 1 : 0)
