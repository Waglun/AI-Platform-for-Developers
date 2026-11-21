/* One public script; credentials stay in the host's first-party storage. */
(() => {
  'use strict';
  const script = document.currentScript;
  const origin = new URL(script.src).origin;
  if (document.getElementById('ai-sales-widget')) return;
  const key = `ai-sales-visitor-v1:${origin}`;
  const box = document.createElement('div'); box.id = 'ai-sales-widget';
  const toggle = document.createElement('button'); toggle.textContent = 'Чат с консультантом';
  toggle.type = 'button'; toggle.setAttribute('aria-expanded', 'false');
  const frame = document.createElement('iframe'); frame.title = 'Консультант по квартирам';
  frame.src = `${origin}/widget/?parent=${encodeURIComponent(location.origin)}`;
  frame.referrerPolicy = 'no-referrer';
  frame.style.cssText = 'display:none;width:min(420px,calc(100vw - 24px));height:min(740px,calc(100dvh - 90px));border:0;border-radius:16px;background:white;box-shadow:0 8px 40px #0003';
  box.style.cssText = 'position:fixed;right:12px;bottom:12px;z-index:2147483000;display:flex;flex-direction:column;align-items:flex-end;gap:8px';
  toggle.style.cssText = 'padding:14px;border:0;border-radius:12px;background:#ee743b;color:#16273d;cursor:pointer;font:700 16px system-ui';
  toggle.onclick = () => { const open = frame.style.display === 'none'; frame.style.display = open ? 'block' : 'none'; toggle.setAttribute('aria-expanded', String(open)); };
  window.addEventListener('message', event => {
    if (event.origin !== origin || event.source !== frame.contentWindow) return;
    const data = event.data;
    if (data?.type === 'ai-sales-reset') {
      try { localStorage.removeItem(key); } catch { /* storage can be disabled */ }
      frame.src = `${origin}/widget/?parent=${encodeURIComponent(location.origin)}`;
      return;
    }
    if (data?.type !== 'ai-sales-ready' || typeof data.token !== 'string' || data.token.length > 2048) return;
    let token = data.token, persistent = true;
    try { token = localStorage.getItem(key) || token; localStorage.setItem(key, token); }
    catch { persistent = false; }
    if (/^#[0-9a-f]{6}$/i.test(data.color)) {
      toggle.style.backgroundColor = data.color;
      toggle.style.color = data.color.toLowerCase() === '#ee743b' ? '#16273d' : 'white';
    }
    frame.contentWindow.postMessage({type: 'ai-sales-init', token, persistent}, origin);
  });
  box.append(frame, toggle); (document.body || document.documentElement).append(box);
})();
