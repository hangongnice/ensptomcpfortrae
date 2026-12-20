/* Opening a result only changes the active view or terminal. */
import { $, bus, endpoint, state, vendors } from './core.js';

export function initFinder() {
  const dialog = $('finder');
  const input = $('finder-query');
  const results = $('finder-results');
  const pages = [...document.querySelectorAll('.side-nav [data-view]')];

  const deviceIcon = document.querySelector('[data-view="inventory-view"] svg');

  function render() {
    const words = input.value.toLowerCase().trim().split(/\s+/);
    const matches = text => words.every(word => text.toLowerCase().includes(word));
    const rows = [];
    function add(label, detail, glyph, open) {
      const button = document.createElement('button');
      button.type = 'button';
      const name = document.createElement('span');
      const hint = document.createElement('small');
      name.textContent = label;
      hint.textContent = detail;
      button.append(glyph.cloneNode(true), name, hint);
      button.addEventListener('click', () => {
        dialog.close();
        open();
      });
      rows.push(button);
    }

    for (const item of state.inventory.values()) {
      const addr = endpoint(item);
      if (!matches([item.name, item.path, addr, item.transport, vendors[item.vendor]].join(' '))) continue;
      add(item.name, addr, deviceIcon, () => bus.emit('device:select', item.path));
    }
    for (const page of pages) {
      const name = page.querySelector('.nav-label').textContent;
      if (matches(name + ' ' + page.dataset.view)) {
        add(name, '页面', page.querySelector('svg'), () => page.click());
      }
    }
    results.replaceChildren(...rows);
    if (!rows.length) results.textContent = '没有匹配的设备或页面';
    results.scrollTop = 0;
  }

  function show() {
    input.value = '';
    render();
    dialog.showModal();
  }
  $('open-finder').addEventListener('click', show);
  $('finder-close').addEventListener('click', () => dialog.close());
  input.addEventListener('input', render);
  dialog.addEventListener('keydown', event => {
    if (event.isComposing) return;
    if (event.key === 'Enter' && event.target === input) {
      event.preventDefault();
      results.firstElementChild?.click();
    } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
      event.preventDefault();
      const down = event.key === 'ArrowDown';
      const step = down ? 'nextElementSibling' : 'previousElementSibling';
      const first = down ? results.firstElementChild : results.lastElementChild;
      (results.contains(event.target) ? event.target[step] || input : first)?.focus();
    }
  });
  document.addEventListener('keydown', event => {
    if (!(event.ctrlKey || event.metaKey) || event.altKey || event.key.toLowerCase() !== 'k') return;
    if (event.isComposing || document.querySelector('dialog[open], .slot.is-maximized') ||
        event.target.closest('input, textarea, select, [contenteditable], .xterm, .mode-xterm-btn')) return;
    event.preventDefault();
    show();
  });
}
