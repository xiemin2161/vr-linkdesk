'use strict';
const buttons = Object.fromEntries(['shoot', 'record', 'retry', 'close'].map(id => [id, document.getElementById(id)]));
for (const [id, button] of Object.entries(buttons)) {
  if (id !== 'record') button.addEventListener('click', () => window.linkDeskCast.action(id));
}
const quality = document.getElementById('record-quality');
const options = document.getElementById('record-options');
const original = options.querySelector('[value="original"]');
let state = {};
let pending;

function setMenu(open) {
  if (options.hidden === !open) return;
  options.hidden = !open;
  quality.setAttribute('aria-expanded', String(open));
  window.linkDeskCast.action(open ? 'record-menu:open' : 'record-menu:close');
}

function render() {
  buttons.shoot.textContent = state.shooting ? '截图中…' : '截图';
  buttons.shoot.disabled = !state.videoLive || state.shooting;
  const busy = state.stopping || Boolean(pending);
  const showStop = state.recording || busy;
  quality.disabled = !state.videoLive || showStop;
  if (quality.disabled) setMenu(false);
  buttons.record.hidden = !showStop;
  quality.hidden = showStop;
  original.hidden = !state.originalAllowed;
  buttons.record.textContent = busy ? (state.recording || pending === 'record' ? '保存中…' : '录制准备中…') : '停止录制';
  buttons.retry.disabled = !state.retry;
  buttons.record.disabled = busy || !state.recording;
}

function submit(action) {
  if (pending || state.stopping) return;
  pending = action;
  render();
  window.linkDeskCast.action(action);
}

quality.addEventListener('click', () => setMenu(options.hidden && !quality.disabled));
options.addEventListener('click', event => {
  const option = event.target.closest('button');
  if (!option || option.hidden || options.hidden || quality.disabled) return;
  submit('record:' + option.value);
});
buttons.record.addEventListener('click', () => {
  if (!buttons.record.disabled) submit('record');
});
document.addEventListener('pointerdown', event => {
  if (!event.target.closest('.record-controls')) setMenu(false);
});
document.addEventListener('keydown', event => {
  if (event.key === 'Escape' && !options.hidden) {
    setMenu(false);
    quality.focus();
    event.preventDefault();
  }
});
window.addEventListener('blur', () => setMenu(false));
window.linkDeskCast.observe(next => {
  state = next;
  if (state.stopping || (pending === 'record' ? !state.recording :
    state.recording || !state.videoLive || (pending === 'record:original' && !state.originalAllowed))) {
    pending = undefined;
  }
  render();
});
