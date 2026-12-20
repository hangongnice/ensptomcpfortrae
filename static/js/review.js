import { state, esc, endpoint, envLabels, notify } from './core.js';

// Snapshot the intended targets for the review, including re-used Pro paths.
export function targetIdentity(path) {
  const d = state.inventory.get(path);
  return JSON.stringify(d && [d.path, d.name, d.transport, endpoint(d), d.vendor, d.env, d.read_only, d.connected]);
}

export async function reviewAction({ title, description, paths, commands = [], action, warning = '' }) {
  const before = paths.map(targetIdentity);
  const dialog = document.createElement('dialog');
  dialog.className = 'panel-dialog review-dialog';
  dialog.setAttribute('aria-label', title);
  dialog.innerHTML = `
    <div class="dlg-head"><h2>${esc(title)}</h2><p class="muted-note">${esc(description)}</p></div>
    <div class="dlg-body form-stack">
      ${warning ? `<p class="review-warning">${esc(warning)}</p>` : ''}
      <section>
        <h3 class="sub-heading">目标设备 · ${paths.length} 台</h3>
        <ul class="review-targets">${paths.map(path => {
          const item = state.inventory.get(path);
          const detail = item ? [endpoint(item), envLabels[item.env], item.read_only && '只读', !item.connected && '离线'].filter(Boolean).join(' · ') : '不在当前清单';
          return `<li><strong>${esc(item?.name || path)}</strong><span>${esc(detail)}</span></li>`;
        }).join('')}</ul>
      </section>
      ${commands.length ? `<section><h3 class="sub-heading">待执行命令 · ${commands.length} 条</h3>
        <pre class="review-script">${esc(commands.join('\n'))}</pre></section>` : ''}
    </div>
    <form method="dialog" class="dlg-foot">
      <button class="btn btn-ghost" value="cancel" autofocus>取消</button>
      <button class="btn btn-primary" value="proceed">${esc(action)}</button>
    </form>`;
  document.body.append(dialog);
  const closed = new Promise(resolve => dialog.addEventListener('close', resolve, { once: true }));
  dialog.showModal();
  await closed;
  dialog.remove();
  if (dialog.returnValue !== 'proceed') return false;
  if (paths.some((p, i) => targetIdentity(p) !== before[i])) {
    notify('目标设备或连接状态已变更，请重新核对。', 'error');
    return false;
  }
  return true;
}
