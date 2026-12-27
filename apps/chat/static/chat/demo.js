/* No HTML interpretation of model, document or catalog strings. */
(() => {
  'use strict';
  const el = id => document.getElementById(id);
  const widget = document.getElementById('widget-config');
  const config = widget ? JSON.parse(widget.textContent) : null;
  const sage = !config && document.body.classList.contains('sage-chat');
  const key = config ? `sales-widget-pending-v1:${config.parent}:${config.catalog}` : 'sales-chat-pending-v1';
  let credential;
  let conversation, pending, busy = false, timer;
  try { pending = JSON.parse(sessionStorage.getItem(key)); } catch { pending = null; }
  function save() { try { pending ? sessionStorage.setItem(key, JSON.stringify(pending)) : sessionStorage.removeItem(key); } catch { /* cookie/session check still works */ } }
  const csrf = document.querySelector('[name=csrfmiddlewaretoken]').value;
  function state(text) { el('status').textContent = text; }
  function lock(value) { busy = value; el('send').disabled = value || !conversation || !!pending; el('content').disabled = value || !!pending; document.querySelectorAll('#suggestions button,.card button').forEach(b => b.disabled = value || !!pending || b.dataset.selected === 'true'); }
  function scrollToLatest() {
    const messages = el('messages');
    messages.scrollTop = messages.scrollHeight;
    requestAnimationFrame(() => { messages.scrollTop = messages.scrollHeight; });
  }
  async function api(url, body) {
    const response = await fetch(url, {method: body ? 'POST' : 'GET', credentials: config ? 'omit' : 'same-origin',
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf, ...(credential ? {'X-Chat-Visitor': credential} : {})}, body: body ? JSON.stringify(body) : undefined});
    if (!response.ok) {
      if ([403,404].includes(response.status)) el('cookie-help').hidden = false;
      if (config && response.status === 403) {
        el('cookie-help').textContent = 'Срок доступа истёк или доступ недействителен. Можно начать новый диалог.';
        if (!el('new-widget-session')) {
          const reset = document.createElement('button'); reset.id = 'new-widget-session'; reset.type = 'button'; reset.textContent = 'Начать новый диалог';
          reset.onclick = () => parent.postMessage({type: 'ai-sales-reset'}, config.parent);
          el('cookie-help').append(reset);
        }
      }
      throw new Error(response.status === 429 ? 'Слишком частые запросы. Подождите минуту.' : 'Не удалось получить ответ. Сообщение можно восстановить.');
    }
    return response.json();
  }
  function node(tag, text, parent, cls) { const n = document.createElement(tag); n.textContent = text; if (cls) n.className = cls; parent.append(n); return n; }
  function button(text, parent, run) { const b = node('button', text, parent); b.type = 'button'; b.onclick = run; return b; }
  function planUrl(card) {
    try {
      const url = new URL(card.plan_url);
      return ['http:', 'https:'].includes(url.protocol) ? url.href : null;
    } catch { return null; }
  }
  function apartmentName(card) { return card.is_studio ? 'Студия' : `${card.rooms}-комнатная`; }
  function price(card) { return `${Number(card.price_rub).toLocaleString('ru-RU')} ₽`; }
  function freshness(card) {
    const date = new Date(card.catalog_synced_at);
    return card.catalog_synced_at && !Number.isNaN(date.valueOf()) ?
      date.toLocaleString('ru-RU', {day:'2-digit', month:'2-digit', year:'numeric', hour:'2-digit', minute:'2-digit'}) : 'неизвестна';
  }
  function planPreview(card, parent) {
    const url = planUrl(card);
    const plan = node(url ? 'a' : 'div', url ? 'Открыть планировку' : 'Планировка не предоставлена', parent, 'sage-plan');
    if (!url) return;
    plan.href = url; plan.target = '_blank'; plan.rel = 'noopener noreferrer';
    // Only the known public media origin is loaded inline; all other plans remain links.
    if (new URL(url).origin === 'https://storage.yandexcloud.net') {
      const image = document.createElement('img');
      image.alt = `Планировка квартиры №${card.number}`;
      image.loading = 'lazy'; image.referrerPolicy = 'no-referrer';
      image.onerror = () => { image.remove(); node('span', 'Планировка доступна по ссылке', plan); };
      image.src = url; plan.replaceChildren(image);
    }
  }
  function chooseApartment(card, parent, selected) {
    const choose = button(selected ? 'Квартира выбрана' : 'Выбрать квартиру', parent, () => {
      if (sage && el('sage-details').open) el('sage-details').close();
      send({action: 'select_apartment', apartment_id: card.id});
    });
    choose.dataset.selected = String(selected); choose.disabled = selected || busy || !!pending;
    choose.setAttribute('aria-pressed', String(selected));
  }
  function showApartment(card, selected) {
    const dialog = el('sage-details'), body = el('sage-details-body');
    el('sage-details-title').textContent = `${apartmentName(card)} · ${card.area_m2} м²`;
    body.replaceChildren(); planPreview(card, body);
    node('p', price(card), body, 'sage-price');
    node('p', `${card.building_name} · этаж ${card.floor_number} · квартира №${card.number}`, body);
    node('p', `Синхронизация: ${freshness(card)}. Наличие перепроверим при выборе.`, body);
    chooseApartment(card, body, selected); dialog.showModal();
  }
  function sageCard(card, box, selected) {
    const main = node('div', '', box, 'sage-card-main'); planPreview(card, main);
    const info = node('div', '', main, 'sage-card-info');
    node('p', price(card), info, 'sage-price');
    node('p', `${apartmentName(card)} · ${card.area_m2} м²`, info, 'sage-spec');
    node('p', `${card.building_name} · этаж ${card.floor_number}`, info, 'sage-location');
    const actions = node('div', '', info, 'sage-card-actions');
    button('Подробнее', actions, () => showApartment(card, selected));
    chooseApartment(card, actions, selected);
    const footer = node('div', '', box, 'sage-card-footer');
    node('p', `Синхронизация: ${freshness(card)}. Наличие перепроверим при выборе.`, footer);
  }
  function render(data) {
    conversation = data.conversation_id;
    const contact = data.contact_form;
    const contactUrl = contact?.available && contact.url === `/api/chat/${conversation}/contact/` ? contact.url : null;
    const selected = data.context?.selected_apartment_ids || [];
    el('messages').replaceChildren(); el('suggestions').replaceChildren();
    if (sage) el('messages').append(el('sage-intro').content.cloneNode(true));
    for (const message of data.messages) {
      const m = node('article', '', el('messages'), `message ${message.role}`);
      node('strong', message.role === 'visitor' ? 'Вы' : 'Консультант', m);
      const metadata = message.metadata || {};
      const demoTerms = (metadata.sources || []).some(source => source.test_only);
      if (demoTerms) {
        const notice = node('p', 'Демонстрационные условия · не предложение банка или застройщика', m, sage ? 'sage-source' : undefined);
        notice.setAttribute('role', 'note');
      }
      // Keep saved history intact; the provenance note also covers earlier replies.
      const content = demoTerms ? message.content.replaceAll('Это вымышленные условия.', '').trim() : message.content;
      node('p', content, m);
      if (metadata.contact_form?.requested && contactUrl) {
        const link = node('a', 'Открыть форму обращения', m);
        link.href = contactUrl;
      }
      if (metadata.type === 'apartment_selection') {
        m.classList.add('selection');
        if (metadata.card) {
          node('p', `Выбрана квартира №${metadata.card.number} · ${metadata.card.area_m2} м² · ${Number(metadata.card.price_rub).toLocaleString('ru-RU')} ₽`, m);
          if (contactUrl) {
            const link = node('a', 'Перейти к контакту и подтверждению обращения', m);
            link.href = contactUrl;
          }
        }
      }
      // A selection is a confirmation, not a new search result with another select button.
      for (const card of metadata.type === 'apartment_selection' ? [] : metadata.cards || (metadata.card ? [metadata.card] : [])) {
        const box = node('div', '', m, 'card');
        if (sage) { sageCard(card, box, selected.includes(card.id)); continue; }
        node('strong', `${card.is_studio ? 'Студия' : card.rooms + '-комнатная'} · ${card.area_m2} м²`, box);
        node('p', `${Number(card.price_rub).toLocaleString('ru-RU')} ₽ · ${card.building_name} · этаж ${card.floor_number}`, box);
        node('p', `Синхронизация: ${card.catalog_synced_at || 'неизвестна'}. Наличие перепроверим при выборе.`, box);
        if (typeof card.plan_url === 'string' && /^https?:\/\//i.test(card.plan_url)) {
          const plan = node('a', 'Открыть планировку', box);
          plan.href = card.plan_url;
          plan.target = '_blank';
          plan.rel = 'noopener noreferrer';
        }
        const isSelected = selected.includes(card.id);
        const choose = button(isSelected ? 'Квартира выбрана' : 'Выбрать квартиру', box, () => send({action: 'select_apartment', apartment_id: card.id}));
        choose.dataset.selected = String(isSelected);
        choose.setAttribute('aria-pressed', String(isSelected));
      }
      for (const source of metadata.sources || []) {
        if (!source.test_only) node('p', `Источник: ${source.title}`, m, sage ? 'sage-source' : undefined);
      }
    }
    const first = data.messages[0];
    for (const text of first?.metadata?.suggestions || []) button(text, el('suggestions'), () => send({content: text}));
    // Only a same-origin server route is accepted for operations.
    if (contactUrl) {
      el('contact').href = contactUrl; el('contact').hidden = false;
      el('contact').target = '_self';
    }
    el('lead').textContent = data.lead_id ? `Обращение №${data.lead_id} создано в тестовой CRM.` : '';
    scrollToLatest();
    lock(busy);
  }
  async function deliver() {
    if (busy || !pending) return;
    lock(true); el('retry').hidden = true; state('Консультант готовит ответ…');
    try {
      const data = await api(`/api/chat/${pending.conversation}/messages/`, pending.payload);
      if (data.processing?.status === 'processing') {
        state('Сообщение сохранено. Ожидаем завершения…');
        timer = setTimeout(deliver, 4000); return;
      }
      pending = null; save(); render(data); el('content').value = '';
      state(data.processing?.status === 'llm_error' ? 'Сообщение сохранено. Можно обратиться к менеджеру или написать позже.' :
        data.processing?.status === 'apartment_selection' && data.messages.at(-1)?.metadata?.card ?
          'Квартира выбрана. Для обращения менеджеру перейдите к контакту и подтверждению.' : 'Можно продолжить диалог.');
    } catch (error) { state(error.message); el('retry').hidden = false; }
    finally { lock(false); }
  }
  function send(payload) {
    if (busy || pending || !conversation) return;
    pending = {conversation, payload: {request_id: crypto.randomUUID(), ...payload}};
    save(); deliver();
  }
  el('composer').onsubmit = event => { event.preventDefault(); const content = el('content').value.trim(); if (content) send({content}); };
  el('retry').onclick = () => conversation ? deliver() : start();
  if (sage) {
    const input = el('content');
    input.addEventListener('keydown', event => {
      if (event.key === 'Enter' && !event.shiftKey && !event.isComposing) {
        event.preventDefault(); if (!busy && !pending && conversation) el('composer').requestSubmit();
      }
    });
    input.addEventListener('input', () => { input.style.height = 'auto'; input.style.height = Math.min(input.scrollHeight,120) + 'px'; });
    el('sage-details-close').onclick = () => el('sage-details').close();
    el('sage-details').addEventListener('click', event => {
      const d = el('sage-details'), r = d.getBoundingClientRect();
      if (event.target === d && (event.clientX < r.left || event.clientX > r.right || event.clientY < r.top || event.clientY > r.bottom)) d.close();
    });
  }
  async function start() {
    lock(true);
    try {
      const data = await api('/api/chat/start/', {entry_page: location.pathname});
      // Verify that cookies actually survive before accepting any visitor text.
      await api(`/api/chat/${data.conversation_id}/messages/`);
      render(data);
      if (pending && pending.conversation !== conversation) {
        state('Сессия изменилась. Неотправленный текст сохранён в поле; отправьте его явно.');
        el('content').value = pending.payload.content || ''; pending = null; save();
      } else state('Можно начать с любого вопроса.');
      if (!pending && data.pending_request) {
        pending = {conversation, payload: data.pending_request}; save();
      }
    } catch (error) { state(error.message); el('retry').hidden = false; }
    finally { lock(false); }
    if (conversation && pending) deliver();
  }
  window.addEventListener('pagehide', () => clearTimeout(timer));
  // Contact forms keep the same explicit preview/consent/confirmation server flow.
  // Fetching with a header avoids putting visitor credentials in URLs or HTML forms.
  async function contact(url, body) {
    const response = await fetch(url, {method: body ? 'POST' : 'GET', credentials: 'omit',
      headers: {'X-Chat-Visitor': credential}, body});
    if (!response.ok) { state('Не удалось открыть форму обращения. Попробуйте позже.'); return; }
    const doc = new DOMParser().parseFromString(await response.text(), 'text/html');
    const panel = el('widget-contact'); panel.replaceChildren(...doc.querySelector('main').childNodes);
    panel.hidden = false; el('composer').closest('section').hidden = true;
    panel.querySelector('a').onclick = event => { event.preventDefault(); panel.hidden = true; el('composer').closest('section').hidden = false; start(); };
    for (const form of panel.querySelectorAll('form')) form.onsubmit = event => {
      event.preventDefault(); if (!form.reportValidity()) return;
      const data = new FormData(form); if (event.submitter?.name) data.set(event.submitter.name, event.submitter.value);
      for (const button of panel.querySelectorAll('button')) button.disabled = true;
      contact(url, data).catch(() => state('Не удалось отправить форму. Повторите попытку.'))
        .finally(() => { for (const button of panel.querySelectorAll('button')) button.disabled = false; });
    };
  }
  if (config) {
    document.body.classList.add('widget');
    el('widget-logo').src = config.logo; el('widget-logo').hidden = false;
    document.documentElement.style.setProperty('--chat-color', config.color);
    document.documentElement.style.setProperty(
      '--chat-button-text', config.color.toLowerCase() === '#ee743b' ? '#16273d' : 'white',
    );
    document.addEventListener('click', event => {
      const link = event.target.closest('a');
      if (link && link.getAttribute('href') === `/api/chat/${conversation}/contact/`) {
        event.preventDefault(); contact(link.getAttribute('href')).catch(() => state('Форма временно недоступна.'));
      }
    });
    window.addEventListener('message', event => {
      if (event.source !== parent || event.origin !== config.parent || credential || event.data?.type !== 'ai-sales-init') return;
      if (typeof event.data.token !== 'string' || event.data.token.length > 2048) return;
      credential = event.data.token;
      if (!event.data.persistent) { el('cookie-help').hidden = false; el('cookie-help').textContent = 'Хранилище сайта недоступно. После закрытия страницы история может не восстановиться.'; }
      start();
    });
    parent.postMessage({type: 'ai-sales-ready', token: config.token, color: config.color}, config.parent);
  } else start();
})();
