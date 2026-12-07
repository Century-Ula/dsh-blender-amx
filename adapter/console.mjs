/**
 * Standalone console page at `/amx`.
 *
 * The only human surface after the v2.0.0 sidebar removal (bookmark it,
 * open it on a second monitor, hand it to someone who has no panel). It is one
 * self-contained document: no build step, no CDN, no imports.
 */

import { API_PREFIX } from './api.mjs';

const PAGE = `<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>dsh-Blender-Amx 控制台</title>
<style>
:root{color-scheme:light dark;--bg:#fff;--bg2:#f6f7f9;--fg:#1b1f24;--dim:#5f6b7a;--bd:#dde1e7;--ok:#1a7f37;--warn:#9a6700;--err:#b42318;--brand:#2563eb}
@media (prefers-color-scheme:dark){:root{--bg:#111417;--bg2:#181c21;--fg:#e6e9ee;--dim:#9aa4b2;--bd:#2b313a;--ok:#3fb950;--warn:#d29922;--err:#f85149;--brand:#4d8bff}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--fg);font:13px/1.5 ui-sans-serif,system-ui,"Segoe UI",sans-serif}
header{display:flex;align-items:center;gap:12px;flex-wrap:wrap;padding:12px 18px;border-bottom:1px solid var(--bd)}
h1{font-size:15px;margin:0}
.sub{color:var(--dim);font-size:12px}
.pills{margin-left:auto;display:flex;gap:6px;flex-wrap:wrap}
.pill{display:inline-flex;align-items:center;gap:6px;padding:3px 9px;border:1px solid var(--bd);border-radius:999px;font-size:12px;color:var(--dim);background:var(--bg2)}
.dot{width:7px;height:7px;border-radius:50%;background:var(--dim)}
.dot.ok{background:var(--ok)}.dot.warn{background:var(--warn)}.dot.err{background:var(--err)}
main{display:grid;grid-template-columns:minmax(240px,320px) 1fr;gap:14px;padding:14px 18px;align-items:start}
.card{border:1px solid var(--bd);border-radius:10px;background:var(--bg2);overflow:hidden}
.card h2{font-size:12px;text-transform:uppercase;letter-spacing:.6px;color:var(--dim);margin:0;padding:9px 11px;border-bottom:1px solid var(--bd);font-weight:600}
ul{list-style:none;margin:0;padding:6px;max-height:52vh;overflow:auto}
li{padding:5px 7px;border-radius:6px;cursor:pointer;border:1px solid transparent;font-family:ui-monospace,Consolas,monospace;font-size:12px}
li:hover{background:var(--bg)}
li.active{background:var(--bg);border-color:var(--brand)}
li .fam{color:var(--dim);font-family:inherit;font-size:11px;margin-left:6px}
.col{display:flex;flex-direction:column;gap:12px;min-width:0}
.row{display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:9px 11px}
input,textarea{width:100%;padding:6px 8px;border:1px solid var(--bd);border-radius:7px;background:var(--bg);color:var(--fg);font:inherit;font-family:ui-monospace,Consolas,monospace;font-size:12.5px}
textarea{min-height:120px;resize:vertical}
button{padding:5px 12px;border:1px solid var(--bd);border-radius:7px;background:var(--bg);color:var(--fg);font:inherit;font-size:12.5px;cursor:pointer}
button:hover:not(:disabled){border-color:var(--brand)}
button:disabled{opacity:.5;cursor:not-allowed}
button.primary{background:var(--brand);border-color:var(--brand);color:#fff;font-weight:600}
pre{margin:0;padding:10px 11px;border-top:1px solid var(--bd);background:var(--bg);font-family:ui-monospace,Consolas,monospace;font-size:12px;white-space:pre-wrap;word-break:break-word;max-height:38vh;overflow:auto}
pre.err{color:var(--err)}
img.shot{display:block;max-width:100%;border-radius:8px;border:1px solid var(--bd);margin:0 11px 11px}
.hint{color:var(--dim);font-size:11.5px;padding:0 11px 10px}
a{color:var(--brand)}
</style>
</head>
<body>
<header>
  <h1>dsh-Blender-Amx 控制台</h1>
  <span class="sub" id="ver">…</span>
  <div class="pills" id="pills"></div>
</header>
<main>
  <section class="card">
    <h2>契约 op（<span id="opcount">0</span>）</h2>
    <div class="row"><input id="q" placeholder="按名字过滤，如 gate / qc / asm"></div>
    <ul id="ops"><li class="hint">正在读取…</li></ul>
  </section>
  <section class="col">
    <div class="card">
      <h2 id="opTitle">执行</h2>
      <div class="row">
        <input id="opName" placeholder="op 名，如 qc_mesh_check（留空则直接跑下方代码）">
        <button id="runCall">调用 op</button>
      </div>
      <div class="row"><textarea id="code" placeholder="bpy 代码，例如：result = len(bpy.data.objects)"></textarea></div>
      <div class="row">
        <button class="primary" id="runCode">运行代码</button>
        <button id="see">截取当前视口</button>
        <button id="refresh">刷新状态</button>
        <button id="logBtn">看日志</button>
        <span class="sub" id="meta"></span>
      </div>
      <div id="out"><pre>就绪。</pre></div>
    </div>
  </section>
</main>
<script>
(function(){
  var API = '${API_PREFIX}';
  var state = { ops: [], selected: null };

  function el(id){ return document.getElementById(id); }
  function jam(e){ return (e && e.error && e.error.message) ? e.error : { code: 'ERROR', message: String(e) }; }
  function render(v){ return typeof v === 'string' ? v : JSON.stringify(v, null, 2); }

  function out(text, isErr){
    var node = document.createElement('pre');
    if (isErr) node.className = 'err';
    node.textContent = text;
    el('out').innerHTML = '';
    el('out').appendChild(node);
  }

  function call(path, init){
    return fetch(API + path, init).then(function(res){
      return res.text().then(function(text){
        var body;
        try { body = text ? JSON.parse(text) : {}; } catch (parseError) { throw new Error('HTTP ' + res.status + ': ' + text.slice(0, 160)); }
        if (!res.ok || body.ok === false) throw jam(body);
        return body;
      });
    });
  }

  function pill(kind, label){
    return '<span class="pill"><i class="dot ' + (kind || '') + '"></i>' + label + '</span>';
  }

  function paintStatus(s){
    var st = s.status || {};
    el('ver').textContent = 'v' + s.engineVersion + ' · 前缀 ' + (s.namespace || '?') + ' · pid ' + s.pid;
    var engineOk = st && st.ok !== false && (st.connected !== false);
    el('pills').innerHTML = [
      pill(engineOk ? 'ok' : 'err', engineOk ? 'Blender 在线' : 'Blender 离线'),
      pill(s.license && s.license.ok ? 'ok' : (s.license && s.license.mode === 'dev' ? 'warn' : 'err'), '许可 ' + ((s.license && (s.license.mode || '?')) || '?')),
      pill(s.startupError ? 'err' : 'ok', s.startupError ? '启动有错' : '启动正常')
    ].join('');
  }

  function loadStatus(){
    return call('/status').then(function(s){ paintStatus(s); return s; }).catch(function(e){ el('pills').innerHTML = pill('err', jam(e).message); });
  }

  function paintOps(filter){
    var needle = (filter || '').toLowerCase();
    var rows = state.ops.filter(function(op){ return !needle || op.name.toLowerCase().indexOf(needle) >= 0; }).slice(0, 400);
    el('opcount').textContent = String(state.ops.length);
    if (!rows.length) { el('ops').innerHTML = '<li class="hint">没有匹配的 op</li>'; return; }
    el('ops').innerHTML = rows.map(function(op){
      return '<li data-op="' + op.name + '"' + (state.selected === op.name ? ' class="active"' : '') + '>' +
        op.name + '<span class="fam">' + (op.family || '') + '</span></li>';
    }).join('');
  }

  function loadOps(){
    return call('/ops').then(function(body){
      var catalog = body.catalog || {};
      var list = Array.isArray(catalog.ops) ? catalog.ops
        : Array.isArray(catalog.implemented) ? catalog.implemented
        : Array.isArray(catalog.names) ? catalog.names.map(function(n){ return { name: n }; })
        : [];
      state.ops = list.map(function(op){ return typeof op === 'string' ? { name: op } : op; });
      paintOps(el('q').value);
      return state.ops;
    }).catch(function(e){
      el('ops').innerHTML = '<li class="hint">无法读取目录：' + jam(e).message + '</li>';
    });
  }

  function pickOp(name){
    state.selected = name;
    el('opName').value = name;
    paintOps(el('q').value);
    call('/help?op=' + encodeURIComponent(name)).then(function(body){
      el('opTitle').textContent = '执行 · ' + name;
      out(render(body.help));
    }).catch(function(e){ out(jam(e).message, true); });
  }

  el('q').addEventListener('input', function(){ paintOps(el('q').value); });
  el('ops').addEventListener('click', function(event){
    var li = event.target.closest('li[data-op]');
    if (li) pickOp(li.getAttribute('data-op'));
  });

  el('refresh').addEventListener('click', function(){ loadStatus(); loadOps(); out('已刷新。'); });

  el('runCode').addEventListener('click', function(){
    var code = el('code').value;
    if (!code.trim()) return out('代码为空。', true);
    out('运行中…');
    call('/run', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ code: code, persistent: true }) })
      .then(function(body){ el('meta').textContent = body.result && body.result.elapsedMs ? body.result.elapsedMs + ' ms' : ''; out(render(body.result)); })
      .catch(function(e){ out(jam(e).message, true); });
  });

  el('runCall').addEventListener('click', function(){
    var op = el('opName').value.trim();
    if (!op) return out('先填一个 op 名，或用「运行代码」。', true);
    var args = {};
    out('调用 ' + op + ' …');
    call('/call', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ op: op, args: args, holder: 'console' }) })
      .then(function(body){ out(render(body.result)); })
      .catch(function(e){ out(jam(e).message, true); });
  });

  el('see').addEventListener('click', function(){
    out('截图中…');
    call('/see', { method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify({ mode: 'auto' }) })
      .then(function(body){
        el('out').innerHTML = '';
        var img = document.createElement('img');
        img.className = 'shot';
        img.alt = 'Blender 视口';
        img.src = 'data:' + (body.image.mimeType || 'image/png') + ';base64,' + body.image.data;
        el('out').appendChild(img);
        el('meta').textContent = (body.meta && body.meta.bytes ? Math.round(body.meta.bytes / 1024) + ' KB' : '') + ' · ' + ((body.meta && body.meta.elapsedMs) || '?') + ' ms';
      })
      .catch(function(e){ out(jam(e).message, true); });
  });

  el('logBtn').addEventListener('click', function(){
    call('/log?lines=200').then(function(body){ out(body.lines.join('\\n')); }).catch(function(e){ out(jam(e).message, true); });
  });

  loadStatus();
  loadOps();
})();
</script>
</body>
</html>
`;

export const CONSOLE_PATH = '/amx';

/** Prefix handler for `/amx`; anything else under it gets a small 404. */
export function createConsole() {
  const html = Buffer.from(PAGE, 'utf8');
  return function handle(req, res) {
    const pathname = (() => {
      try {
        return new URL(req.url || '/', 'http://localhost').pathname.replace(/\/+$/, '') || '/';
      } catch {
        return '/';
      }
    })();
    if (pathname === CONSOLE_PATH) {
      res.writeHead(200, { 'content-type': 'text/html; charset=utf-8', 'cache-control': 'no-store', 'content-length': html.length });
      res.end(html);
      return;
    }
    res.writeHead(404, { 'content-type': 'text/plain; charset=utf-8' });
    res.end('not found');
  };
}
