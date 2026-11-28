// 信箱页静态核验（D-084）：页面文件齐全 / wxml 配平 / 入口接线 / 素材齐全 / mail-store 行为
const fs = require('node:fs')
const path = require('node:path')
const root = path.resolve(__dirname, '..')
const read = f => fs.readFileSync(path.join(root, f), 'utf8')
let pass = 0, fail = 0
const ok = (cond, msg) => { if (cond) { pass++; console.log('  PASS', msg) } else { fail++; console.log('  FAIL', msg) } }

console.log('=== 信箱页静态核验 D-084 ===')
// 1. app.json 注册
const app = JSON.parse(read('app.json'))
ok(app.pages.includes('pages/mailbox/mailbox'), 'app.json 注册了 pages/mailbox/mailbox')
// 2. 四个文件齐全
for (const ext of ['js','json','wxml','wxss']) ok(fs.existsSync(path.join(root, 'pages/mailbox/mailbox.' + ext)), 'mailbox.' + ext + ' 存在')
// 3. wxml 配平
const wxml = read('pages/mailbox/mailbox.wxml')
ok((wxml.match(/<view[\s>]/g)||[]).length === (wxml.match(/<\/view>/g)||[]).length, 'wxml view 标签配平')
// 4. 状态机关键方法
const js = read('pages/mailbox/mailbox.js')
for (const m of ['openBox','openLetter','typeText','reply','send','mail.markRead','mail.sendLetter']) ok(js.includes(m), 'js 含 ' + m)
// 5. 入口接线
const colWxml = read('pages/collection/collection.wxml'), colJs = read('pages/collection/collection.js')
ok(colWxml.includes('openMailbox') && colWxml.includes('我的信箱'), 'collection.wxml 有信箱入口')
ok(colJs.includes('pages/mailbox/mailbox'), 'collection.js openMailbox 跳转正确')
// 6. 素材
const assetsDir = path.join(root, 'assets/mailbox')
const assets = fs.existsSync(assetsDir) ? fs.readdirSync(assetsDir).filter(f => f.endsWith('.webp')) : []
ok(assets.length === 67, '67 个 webp 素材齐全 (实际 ' + assets.length + ')')
for (const k of ['shellW','doorW','pocket','stamp0','seal0','paper0']) ok(fs.existsSync(path.join(assetsDir, k + '.webp')), '素材 ' + k + '.webp')
ok(wxml.includes('/assets/mailbox/') && !wxml.includes('/components/mailbox/'), 'wxml 素材路径指向 assets/mailbox')
// 7. mail-store 行为（mock wx）
const storePath = path.join(root, 'utils/mail-store.js')
global.wx = { _d: {}, getStorageSync(k) { return this._d[k] }, setStorageSync(k,v) { this._d[k] = v } }
const mail = require(storePath)
const st = mail.load()
ok(st.inbox.length === 5, '默认 5 封信 (实际 ' + st.inbox.length + ')')
ok(st.inbox.filter(l => !l.read).length === 2, '默认 2 封未读')
const before = mail.unreadCount()
mail.markRead('m1')
ok(mail.unreadCount() === before - 1, 'markRead 减少未读计数')
const sent = mail.sendLetter({ to:'妈妈', body:'测试回信' })
ok(sent.id && mail.load().sent.length === 1, 'sendLetter 写入 sent')

console.log('\n结果: pass=' + pass + ' fail=' + fail)
process.exit(fail ? 1 : 0)
