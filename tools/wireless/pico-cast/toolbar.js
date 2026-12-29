'use strict';
const buttons = Object.fromEntries(['shoot', 'record', 'retry', 'close'].map(id => [id, document.getElementById(id)]));
for (const [id, button] of Object.entries(buttons)) {
  button.addEventListener('click', () => window.linkDeskCast.action(id));
}
const quality = document.getElementById('record-quality');
quality.addEventListener('change', () => {
  if (!quality.value) return;
  window.linkDeskCast.action('record:' + quality.value);
  quality.value = '';
});
window.linkDeskCast.observe(state => {
  buttons.shoot.textContent = state.shooting ? '截图中…' : '截图';
  buttons.shoot.disabled = !state.videoLive || state.shooting;
  const showStop = state.recording || state.stopping;
  buttons.record.hidden = !showStop;
  quality.hidden = showStop;
  quality.disabled = !state.videoLive || showStop;
  quality.querySelector('[value="original"]').hidden = !state.originalAllowed;
  buttons.record.textContent = state.stopping ? (state.recording ? '保存中…' : '录制准备中…') : '停止录制';
  buttons.retry.disabled = !state.retry;
  buttons.record.disabled = state.stopping || !state.recording;
});
