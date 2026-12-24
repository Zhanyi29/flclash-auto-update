/**
 * Safari Bookmarklet for one-tap Shadowrocket 3.1 (module) + 3.2 (subscription)
 * import directly from the provider tutorial page (zero Shortcuts app, zero Apple
 * signing required).
 *
 * Usage on iPhone:
 * 1. Bookmark any page in Safari, then edit the bookmark.
 * 2. Name it e.g. "小火箭导入" and replace the URL with the single-line
 *    `javascript:...` code below.
 * 3. Open your Shadowrocket tutorial page in Safari and tap that bookmark.
 *    A floating toolbar appears at the top with three direct buttons:
 *    - 断开旧代理 (`shadowrocket://disconnect`)
 *    - 3.1 一键导入模块 (`shadowrocket://install?module=...`)
 *    - 3.2 一键导入订阅 (`sub://...`)
 */

// --- Readable source ---
/*
(function () {
  var barId = '__sr_quick_bar__';
  var old = document.getElementById(barId);
  if (old) old.remove();

  var modEl = document.getElementById('moduleLinkValue');
  var subEl = document.getElementById('sublinkValue');
  var modUrl = modEl ? (modEl.value || '').trim() : '';
  var subUrl = subEl ? (subEl.value || '').trim() : '';

  if (!modUrl || !subUrl) {
    var src = typeof importSublink === 'function' ? importSublink.toString() : '';
    var m = src.match(/https?:\/\/[^'"\s]+/);
    if (m) {
      if (!modUrl) modUrl = m[0] + '&via=shadowrocket_module';
      if (!subUrl) subUrl = m[0] + '&via=shadowrocket';
    }
  }

  if (!modUrl || !subUrl) {
    alert('未找到 3.1/3.2 链接，请先在 Safari 登录并打开 Shadowrocket 教程页');
    return;
  }

  var step31 = 'shadowrocket://install?module=' + encodeURIComponent(modUrl);
  var step32 = 'sub://' + btoa(subUrl);

  var bar = document.createElement('div');
  bar.id = barId;
  bar.style.cssText = [
    'position:fixed',
    'top:0',
    'left:0',
    'right:0',
    'z-index:2147483647',
    'display:flex',
    'gap:8px',
    'align-items:center',
    'justify-content:center',
    'flex-wrap:wrap',
    'padding:12px 10px',
    'background:#0f172a',
    'box-shadow:0 4px 20px rgba(0,0,0,.45)',
    'font-family:-apple-system,sans-serif'
  ].join(';');

  function makeBtn(label, href, bg) {
    var a = document.createElement('a');
    a.textContent = label;
    a.href = href;
    a.style.cssText =
      'padding:9px 12px;border-radius:10px;color:#fff;text-decoration:none;' +
      'font-size:14px;font-weight:600;background:' + bg;
    return a;
  }

  var close = document.createElement('button');
  close.textContent = '×';
  close.type = 'button';
  close.onclick = function () { bar.remove(); };
  close.style.cssText =
    'padding:6px 10px;border:0;border-radius:8px;background:#334155;' +
    'color:#fff;font-size:16px;font-weight:700;cursor:pointer';

  bar.appendChild(makeBtn('断开旧代理', 'shadowrocket://disconnect', '#475569'));
  bar.appendChild(makeBtn('3.1 导入模块', step31, '#0ea5e9'));
  bar.appendChild(makeBtn('3.2 导入订阅', step32, '#22c55e'));
  bar.appendChild(close);
  document.body.appendChild(bar);
})();
*/

// --- Single-line Safari Bookmarklet (copy this whole line) ---
javascript:(function(){var id='__sr_quick_bar__',old=document.getElementById(id);if(old)old.remove();var me=document.getElementById('moduleLinkValue'),se=document.getElementById('sublinkValue'),mu=me?(me.value||'').trim():'',su=se?(se.value||'').trim():'';if(!mu||!su){var src=typeof importSublink==='function'?importSublink.toString():'',m=src.match(/https?:\/\/[^'"\s]+/);if(m){if(!mu)mu=m[0]+'&via=shadowrocket_module';if(!su)su=m[0]+'&via=shadowrocket';}}if(!mu||!su){alert('未找到 3.1/3.2 链接，请先在 Safari 登录并打开 Shadowrocket 教程页');return;}var s31='shadowrocket://install?module='+encodeURIComponent(mu),s32='sub://'+btoa(su),bar=document.createElement('div');bar.id=id;bar.style.cssText='position:fixed;top:0;left:0;right:0;z-index:2147483647;display:flex;gap:8px;align-items:center;justify-content:center;flex-wrap:wrap;padding:12px 10px;background:#0f172a;box-shadow:0 4px 20px rgba(0,0,0,.45);font-family:-apple-system,sans-serif';function btn(t,h,c){var a=document.createElement('a');a.textContent=t;a.href=h;a.style.cssText='padding:9px 12px;border-radius:10px;color:#fff;text-decoration:none;font-size:14px;font-weight:600;background:'+c;return a;}var x=document.createElement('button');x.textContent='×';x.type='button';x.onclick=function(){bar.remove();};x.style.cssText='padding:6px 10px;border:0;border-radius:8px;background:#334155;color:#fff;font-size:16px;font-weight:700';bar.appendChild(btn('断开旧代理','shadowrocket://disconnect','#475569'));bar.appendChild(btn('3.1 导入模块',s31,'#0ea5e9'));bar.appendChild(btn('3.2 导入订阅',s32,'#22c55e'));bar.appendChild(x);document.body.appendChild(bar);})();
