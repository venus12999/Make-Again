// 昼夜主题核验（D-086）
const fs = require('node:fs'), path = require('node:path')
const root = path.resolve(__dirname, '..'), read = f => fs.readFileSync(path.join(root,f),'utf8')
let pass=0, fail=0; const ok=(c,m)=>{c?(pass++,console.log('  PASS',m)):(fail++,console.log('  FAIL',m))}
console.log('=== 昼夜主题核验 D-086 ===')
const js = read('pages/chat/chat.js'), wxml = read('pages/chat/chat.wxml'), wxss = read('pages/chat/chat.wxss')
ok(js.includes("require('../../utils/theme-store')"), 'chat.js 引入 theme-store')
ok(js.includes('toggleTheme') && js.includes('dark: theme.isDark()'), 'chat.js 昼夜状态+切换')
ok(wxml.includes("{{dark ? 'ma-dark' : ''}}") && wxml.includes('toggleTheme'), 'chat.wxml 根class+切换按钮')
ok(wxss.includes('.ma-dark') && wxss.includes('.ma-theme-toggle'), 'chat.wxss 深色样式')
ok((wxml.match(/<view[\s>]/g)||[]).length === (wxml.match(/<\/view>/g)||[]).length, 'wxml view 配平')
global.wx = { _d:{}, getStorageSync(k){return this._d[k]}, setStorageSync(k,v){this._d[k]=v} }
const theme = require(path.join(root,'utils/theme-store.js'))
const m = theme.mode(); ok(m==='light'||m==='dark','mode 返回合法值 '+m)
const next = theme.toggle(); ok(next!==m && theme.mode()===next,'toggle 切换并记住')
console.log('\n结果 pass='+pass+' fail='+fail); process.exit(fail?1:0)
