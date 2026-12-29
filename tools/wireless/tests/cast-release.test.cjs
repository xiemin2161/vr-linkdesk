const test = require('node:test');
const assert = require('node:assert/strict');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { runInNewContext } = require('node:vm');

test('recording toolbar closes the quality menu and rejects repeat clicks until recording settles', () => {
  function element({ hidden = false, disabled = false, value = '' } = {}) {
    const listeners = {};
    return {
      hidden, disabled, value,
      addEventListener: (name, listener) => { listeners[name] = listener; },
      setAttribute(name, val) { this[name] = val; },
      closest: function () { return this; },
      click(target = this) { if (!this.disabled) listeners.click?.({ target }); }
    };
  }
  const quality = element({ disabled: true });
  const original = element({ value: 'original', hidden: true });
  const options = element({ hidden: true });
  options.querySelector = () => original;
  const record = element({ hidden: true, disabled: true });
  const ids = { 'record-quality': quality, 'record-options': options, record,
    shoot: element(), retry: element(), close: element() };
  const actions = [];
  let observe;
  runInNewContext(readFileSync(join(__dirname, '../pico-cast/toolbar.js'), 'utf8'), {
    document: { getElementById: id => ids[id], addEventListener() {} },
    window: { addEventListener() {}, linkDeskCast: {
      action: value => actions.push(value), observe: listener => { observe = listener; }
    } }
  });
  observe({ videoLive: true });
  quality.click();
  assert.equal(options.hidden, false);
  assert.equal(quality['aria-expanded'], 'true');
  options.click(original);
  assert.deepEqual(actions, ['record-menu:open']);
  const fourK = element({ value: '4k' });
  options.click(fourK);
  observe({ videoLive: true }); // A state update queued before the main process receives the request.
  quality.click();
  options.click(fourK);
  assert.equal(options.hidden, true);
  assert.equal(quality.disabled, true);
  assert.equal(record.disabled, true);
  assert.deepEqual(actions, ['record-menu:open', 'record-menu:close', 'record:4k']);
  observe({ videoLive: true, stopping: true });
  assert.equal(record.textContent, '录制准备中…');
  observe({ videoLive: true, recording: true });
  assert.equal(record.disabled, false);
  assert.equal(record.textContent, '停止录制');
  record.click();
  observe({ videoLive: true, recording: true });
  record.click();
  assert.equal(record.disabled, true);
  assert.equal(actions.filter(action => action === 'record').length, 1);
  observe({ videoLive: true, recording: true, stopping: true });
  assert.equal(record.textContent, '保存中…');
  observe({ videoLive: true, originalAllowed: true });
  assert.equal(quality.disabled, false);
  assert.equal(record.hidden, true);
  assert.equal(original.hidden, false);
});

function page() {
  const clicks = [];
  const video = {
    readyState: 4, getClientRects: () => [1],
    getBoundingClientRect: () => ({ left: 0, top: 0, width: 640, height: 360 }),
    dispatchEvent(event) {
      if (event.type === 'mousemove' && ++document.moves === 2) document.labels = ['结束投屏'];
    }
  };
  const document = {
    body: { innerText: '' }, labels: [], moves: 0, video,
    querySelector: () => document.video, elementFromPoint: () => video,
    querySelectorAll: () => document.labels.map(innerText => ({
      innerText, getAttribute: () => null, getClientRects: () => [1],
      click: () => clicks.push(innerText)
    }))
  };
  const source = readFileSync(join(__dirname, '../pico-cast/release-session.js'), 'utf8');
  const step = runInNewContext(source, {
    document, window: {}, performance, getComputedStyle: () => ({ visibility: 'visible' }),
    MouseEvent: class { constructor(type) { this.type = type; } }
  });
  return { document, step, clicks };
}

test('reveal controls again but never repeat end or confirmation', () => {
  const { document, step, clicks } = page();
  let phase = 'control';
  for (let i = 0; i < 5; i++) phase = step(phase);
  assert.equal(phase, 'dialog');
  document.labels = ['结束'];
  assert.equal(step(phase), 'dialog');
  document.body.innerText = '结束投屏？';
  for (let i = 0; i < 30; i++) phase = step(phase);
  assert.equal(phase, 'receipt');
  assert.deepEqual(clicks, ['结束投屏', '结束']);
  document.labels = ['建立投屏'];
  assert.equal(step(phase), 'receipt');
  document.video = null;
  assert.equal(step(phase), 'confirmed');
});

test('missing player or ambiguous end control cannot prove release', () => {
  const { document, step, clicks } = page();
  document.video = null;
  assert.equal(step('receipt'), 'receipt');
  document.labels = ['结束投屏', '结束投屏'];
  assert.equal(step('control'), 'control');
  assert.deepEqual(clicks, []);
});

function capturePage(width, height) {
  const canvases = [];
  const recorders = [];
  const createTrack = () => ({
    stopped: false,
    stop() { this.stopped = true; },
    clone: () => createTrack(),
    addEventListener() {},
    removeEventListener() {}
  });
  class MediaStream {
    constructor(tracks) { this.tracks = tracks; }
    getTracks() { return this.tracks; }
    getVideoTracks() { return this.tracks; }
  }
  const sourceTrack = createTrack();
  const video = {
    videoWidth: width, videoHeight: height, readyState: 4,
    srcObject: new MediaStream([sourceTrack]),
    addEventListener() {}, removeEventListener() {},
    requestVideoFrameCallback(callback) { this.nextFrame = callback; return 1; },
    cancelVideoFrameCallback() { this.nextFrame = null; }
  };
  const context = {
    MediaStream,
    MediaRecorder: class {
      static isTypeSupported() { return true; }
      constructor(stream, options) {
        this.stream = stream;
        this.options = options;
        recorders.push(this);
      }
      start() { this.state = 'recording'; }
      stop() { this.state = 'inactive'; this.onstop(); }
    },
    document: {
      querySelector: () => video,
      createElement() {
        const draws = [];
        const canvas = {
          draws,
          getContext: () => ({ fillRect() {}, drawImage: (_, ...coords) => draws.push(coords) }),
          captureStream: () => new MediaStream([createTrack()])
        };
        canvases.push(canvas);
        return canvas;
      }
    }
  };
  runInNewContext(readFileSync(join(__dirname, '../pico-cast/media-source.js'), 'utf8'), context);
  return { capture: context.linkDeskVideoCapture, video, sourceTrack, canvases, recorders };
}

test('4K and 2K record exact pixel sizes and never stop the source track', async () => {
  for (const [quality, width, height, bitrate] of [['4k', 3840, 2160, 25000000], ['2k', 2560, 1440, 12000000]]) {
    const { capture, sourceTrack, canvases, recorders } = capturePage(3840, 2160);
    capture.start(quality);
    const [canvas] = canvases;
    assert.equal(canvas.width, width);
    assert.equal(canvas.height, height);
    assert.deepEqual(canvas.draws[0], [0, 0, width, height]);
    assert.equal(recorders[0].options.videoBitsPerSecond, bitrate);
    capture.stop();
    await Promise.resolve();
    assert.equal(capture.take().finished, true);
    assert.equal(recorders[0].stream.getTracks()[0].stopped, true);
    assert.equal(sourceTrack.stopped, false);
  }
});

test('insufficient source cannot be upscaled and original remains available', () => {
  const { capture, canvases, recorders, sourceTrack } = capturePage(1920, 1080);
  for (const quality of ['4k', '2k']) {
    assert.equal(capture.start(quality).insufficientResolution, true);
  }
  assert.equal(canvases.length, 0);
  assert.equal(recorders.length, 0);
  capture.start('original');
  assert.equal(recorders[0].options.videoBitsPerSecond, 12000000);
  assert.equal(recorders[0].stream.getTracks().length, 1);
  assert.notEqual(recorders[0].stream.getTracks()[0], sourceTrack);
  capture.discard();
  assert.equal(sourceTrack.stopped, false);
});

test('recording stops before rendering a frame below the chosen quality', async () => {
  const { capture, video, canvases } = capturePage(3840, 2160);
  capture.start('4k');
  video.videoWidth = 1920;
  video.videoHeight = 1080;
  video.nextFrame();
  await Promise.resolve();
  assert.equal(canvases[0].draws.length, 1);
  const result = capture.take();
  assert.equal(result.finished, true);
  assert.equal(result.resolutionChanged, true);
});

test('recording menu shows resolution and frame rate for both quality options', () => {
  const html = readFileSync(join(__dirname, '../pico-cast/toolbar.html'), 'utf8');
  assert.ok(html.includes('value="4k">4K（3840×2160） 30 帧</button>'));
  assert.ok(html.includes('value="2k">2K（2560×1440） 30 帧</button>'));
});
