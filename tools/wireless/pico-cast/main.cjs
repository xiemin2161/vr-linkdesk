'use strict';
const { app, BaseWindow, WebContentsView, ipcMain, session } = require('electron');
const { createInterface } = require('node:readline');
const { readFileSync } = require('node:fs');
const { join } = require('node:path');
const { pathToFileURL } = require('node:url');
const { CastMedia } = require('./media.cjs');

let window;
let quitting = false;
let exitCode = 0;
let receiveState;
let beforeClose;
let requestClose = () => send('close');
let current = {};
const windows = process.platform === 'win32';
const control = windows ? require('node:net').createConnection({
  host: '127.0.0.1', port: Number(process.env.LINKDESK_CAST_PORT)
}) : null;
if (control) {
  control.on('error', () => quit(1));
  control.on('close', () => quit());
  control.write(process.env.LINKDESK_CAST_TOKEN + '\n');
  delete process.env.LINKDESK_CAST_TOKEN;
  delete process.env.LINKDESK_CAST_PORT;
}
const send = action => (control ?? process.stdout).write(action + '\n');

async function quit(code = 0) {
  if (quitting) return;
  quitting = true;
  exitCode = code;
  try {
    await beforeClose?.();
  } finally {
    if (window && !window.isDestroyed()) window.close();
    app.exit(code);
  }
}

function failStartup(error) {
  if (quitting) return;
  const detail = error instanceof Error ? error.name : 'Error';
  const location = error?.stack?.match(/main\.cjs:\d+:\d+/)?.[0] ?? '';
  const code = typeof error?.code === 'string' && /^[A-Z0-9_]+$/.test(error.code) ? error.code : '';
  console.error('LinkDeskCast startup failed: %s %s %s', detail, code, location);
  send('failure');
  quit(1);
}

function bringForward() {
  if (!window || window.isDestroyed()) return;
  if (window.isMinimized()) window.restore();
  window.show();
  if (process.platform === 'darwin') app.focus({ steal: true });
  window.focus();
}

process.on('uncaughtException', failStartup);
process.on('unhandledRejection', failStartup);
process.on('SIGTERM', () => quit());
app.on('before-quit', event => {
  if (!quitting && window && !window.isDestroyed()) {
    event.preventDefault();
    requestClose();
  }
});

const [target, profile, captures, fallback] = process.argv.slice(process.argv[2] === '--' ? 3 : 2);
function castAddress(value) {
  const address = new URL(value);
  const octets = address.hostname.split('.').map(Number);
  const isPrivate = octets.length === 4 && (
    octets[0] === 10 ||
    (octets[0] === 172 && octets[1] >= 16 && octets[1] <= 31) ||
    (octets[0] === 192 && octets[1] === 168));
  if (!isPrivate || !['http:', 'https:'].includes(address.protocol) || address.port !== '3342' ||
      address.pathname !== '/cast' || address.username || address.password || address.search || address.hash) {
    throw new Error('头显投屏地址无效。');
  }
  return address;
}
let routes = target === 'auto' ? [] : [castAddress(target)];
let routeReply;
function resolveRoutes() {
  return new Promise(resolve => {
    const timer = setTimeout(() => routeReply?.([]), 3000);
    routeReply = next => {
      clearTimeout(timer);
      routeReply = undefined;
      resolve(next);
    };
    send('cast-resolve');
  });
}
if (fallback && fallback !== target) routes.push(castAddress(fallback));
let address = routes[0];
app.setPath('userData', profile);
app.setPath('sessionData', profile);
app.setName('VR LinkDesk');
const controlsFile = join(__dirname, 'toolbar.html');
const controlsURL = pathToFileURL(controlsFile).href;
const releaseScript = readFileSync(join(__dirname, 'release-session.js'), 'utf8');

const input = createInterface({ input: control ?? process.stdin, crlfDelay: Infinity });
input.on('line', line => {
  let message;
  try {
    message = JSON.parse(line);
  } catch {
    console.error('LinkDeskCastBridge invalid message');
    return;
  }
  if (typeof message?.command === 'string' && message.command.startsWith('route:')) {
    if (routeReply) {
      const value = message.command.slice(6);
      try {
        routeReply(value === 'none' ? [] : value.split('|').slice(0, 2).map(castAddress));
      } catch { routeReply([]); }
    }
    return;
  }
  if (message.command === 'close') quit();
  else if (message.command === 'raise') bringForward();
  else {
    current = message;
    receiveState?.();
  }
});
input.on('close', () => quit());

app.whenReady().then(() => {
  if (quitting) return;
  if (process.platform === 'darwin') app.setActivationPolicy('accessory');
  window = new BaseWindow({ title: '实时画面', width: 960, height: 640,
    minWidth: 480, minHeight: 330, autoHideMenuBar: true, show: false });
  const preferences = { sandbox: true, contextIsolation: true, nodeIntegration: false,
    devTools: false, webSecurity: true, webviewTag: false };
  const castSession = session.fromPartition('linkdesk-pico-cast');
  castSession.setPermissionCheckHandler(() => false);
  castSession.setPermissionRequestHandler((_, _permission, allow) => allow(false));
  castSession.on('will-download', (event) => event.preventDefault());
  // The validated private headset address is only reachable on the local network.
  const directRoute = castSession.setProxy({ mode: 'direct' }).then(() => true, () => false);
  const view = new WebContentsView({ webPreferences: {
    ...preferences, session: castSession, backgroundThrottling: false, autoplayPolicy: 'no-user-gesture-required'
  } });
  const toolbar = new WebContentsView({ webPreferences: {
    ...preferences, partition: 'linkdesk-cast-controls', preload: join(__dirname, 'toolbar-preload.cjs')
  } });
  const notice = new WebContentsView({ webPreferences: {
    ...preferences, partition: 'linkdesk-cast-controls', preload: join(__dirname, 'toolbar-preload.cjs')
  } });
  const browser = view.webContents;
  const controls = toolbar.webContents;
  const media = new CastMedia(browser, captures);
  let shooting = false;
  let screenshotWork;
  let recordMenuOpen = false;
  let recordingBusy = false;
  let recordingWork;
  let askingToClose = false;
  let recordingStarted = 0;
  let originalAllowed = false;
  let drain;
  let captureNotice = '';
  let captureError = false;
  browser.setAudioMuted(true);
  for (const contents of [browser, controls, notice.webContents]) {
    contents.setWindowOpenHandler(() => ({ action: 'deny' }));
    contents.on('will-attach-webview', event => event.preventDefault());
  }
  const check = details => {
    if (!address || URL.parse(details.url)?.origin !== address.origin) details.preventDefault();
  };
  browser.on('will-frame-navigate', check);
  browser.on('will-redirect', check);
  controls.on('will-navigate', event => event.preventDefault());
  controls.on('will-redirect', event => event.preventDefault());
  window.contentView.addChildView(view);
  window.contentView.addChildView(toolbar);
  window.contentView.addChildView(notice);
  toolbar.setBackgroundColor('#00000000');
  let covering = true;
  let castNotice = '正在连接头显画面…';
  let castError = false;
  notice.setBackgroundColor('#050505');
  notice.webContents.on('will-navigate', event => event.preventDefault());
  notice.webContents.on('will-redirect', event => event.preventDefault());
  const fit = () => {
    const [width, height] = window.getContentSize();
    const controlsHeight = 55;
    // The menu is rendered above the fixed toolbar in its own transparent view.
    const toolbarHeight = controlsHeight + (recordMenuOpen ? 120 : 0);
    view.setBounds({ x: 0, y: 0, width, height: height - controlsHeight });
    toolbar.setBounds({ x: 0, y: height - toolbarHeight, width, height: toolbarHeight });
    notice.setBounds(covering ? { x: 0, y: 0, width, height: height - controlsHeight }
      : { x: width - 330, y: 9, width: 320, height: 68 });
  };
  window.on('resize', fit);
  fit();
  let probe;
  window.on('close', event => {
    if (!quitting) {
      event.preventDefault();
      requestClose();
    }
  });
  window.on('closed', () => {
    clearInterval(probe);
    clearInterval(drain);
    for (const contents of [browser, controls, notice.webContents]) {
      if (!contents.isDestroyed()) contents.close();
    }
    app.exit(exitCode);
  });
  function refreshNotice() {
    if (window.isDestroyed()) return;
    if (!carriedVideo || recordingBusy || media.recording || askingToClose) recordMenuOpen = false;
    const message = { notice: captureNotice || current.notice || castNotice,
      failed: captureNotice ? captureError : current.notice ? current.failed : castError };
    notice.setVisible(covering || Boolean(message.notice));
    notice.setBackgroundColor(covering ? '#050505' : '#00000000');
    notice.webContents.send('linkdesk-cast-state', message);
    controls.send('linkdesk-cast-state', {
      videoLive: carriedVideo && !askingToClose, shooting, recording: Boolean(media.recording),
      stopping: recordingBusy || askingToClose, originalAllowed,
      retry: covering && !attemptInProgress && !recordingBusy && !media.recording && !askingToClose
    });
    fit();
  }
  function reportCapture(message, error = false) {
    captureNotice = message;
    captureError = error;
    refreshNotice();
    setTimeout(() => {
      if (captureNotice === message) {
        captureNotice = '';
        refreshNotice();
      }
    }, 4000);
  }
  async function shoot() {
    if (!carriedVideo || shooting || quitting || askingToClose) return;
    shooting = true;
    send('media-busy');
    send('screenshot-started');
    refreshNotice();
    try {
      await media.screenshot();
      send('screenshot-saved');
      reportCapture('截图已保存到本机。');
    } catch {
      send('screenshot-failed');
      reportCapture('无法保存当前画面，请检查投屏与本机存储空间。', true);
    } finally {
      shooting = false;
      if (!media.recording && !recordingBusy) send('media-idle');
      refreshNotice();
    }
  }
  async function stopRecording() {
    if (recordingBusy) return recordingWork;
    if (!media.recording) return;
    recordingBusy = true;
    send('recording-saving');
    refreshNotice();
    recordingWork = (async () => {
      try {
        const result = await media.end();
        send('recording-saved');
        reportCapture(result.resolutionChanged ? '投屏分辨率下降，已保存降档前的录屏片段。' :
          result.interrupted ? '投屏已中断，已保存可播放的录屏片段。' : '录屏已保存到本机。');
      } catch {
        send('recording-failed');
        reportCapture('录屏保存失败，请检查投屏与本机存储空间。', true);
      } finally {
        recordingBusy = false;
        recordingWork = undefined;
        if (!shooting) send('media-idle');
        refreshNotice();
      }
    })();
    return recordingWork;
  }
  async function record(quality) {
    if (quitting || recordingBusy || askingToClose) return;
    if (media.recording) {
      if (quality) return;
      await recordingWork?.catch(() => {});
      await stopRecording();
      return;
    }
    if (!carriedVideo || !quality || (quality === 'original' && !originalAllowed)) return;
    recordingBusy = true;
    send('media-busy');
    refreshNotice();
    recordingWork = (async () => {
      try {
        await media.begin(quality);
        send('recording-started');
        recordingStarted = Date.now();
      } catch (error) {
        send('recording-failed');
        if (!shooting) send('media-idle');
        reportCapture(error.code === 'SOURCE_RESOLUTION' ? '当前投屏分辨率不足 ' + quality.toUpperCase() + '，请选择可用画质。' :
          '无法开始录屏，请确认投屏画面正在播放。', true);
      } finally {
        recordingBusy = false;
        recordingWork = undefined;
        refreshNotice();
      }
    })();
    await recordingWork;
  }
  let closeWork;
  beforeClose = () => closeWork ??= (async () => {
    clearInterval(probe);
    clearInterval(drain);
    await recordingWork?.catch(() => {});
    await Promise.all([stopRecording(), screenshotWork]);
    if (sessionPlayed) {
      const result = await releaseSession();
      send(result === 'confirmed' ? 'cast-release-confirmed' : 'cast-release-unconfirmed:' + result);
    }
  })();
  requestClose = async () => {
    if (askingToClose) return;
    askingToClose = true;
    send('cast-closing');
    refreshNotice();
    try { await beforeClose(); } finally { send('close'); }
  };
  drain = setInterval(async () => {
    if (!media.recording || recordingBusy || recordingWork || quitting) return;
    if (Date.now() - recordingStarted >= 180000) {
      await stopRecording();
      return;
    }
    recordingWork = media.take();
    try {
      const finished = await recordingWork;
      recordingWork = undefined;
      if (finished) await stopRecording();
    } catch {
      recordingWork = undefined;
      await stopRecording();
    }
  }, 500);
  receiveState = refreshNotice;
  ipcMain.on('linkdesk-cast-action', (event, value) => {
    if (event.sender !== controls || event.senderFrame?.url !== controlsURL || askingToClose || quitting) return;
    if (value === 'record-menu:open' || value === 'record-menu:close') {
      recordMenuOpen = value === 'record-menu:open' && carriedVideo && !recordingBusy && !media.recording;
      fit();
      if (value === 'record-menu:open' && !recordMenuOpen) refreshNotice();
      return;
    }
    if (value === 'retry' && covering && !attemptInProgress && !recordingBusy && !media.recording) connect();
    if (value === 'shoot' && !screenshotWork) {
      screenshotWork = shoot().finally(() => { screenshotWork = undefined; });
    }
    if (value === 'record') void record();
    if (['record:4k', 'record:2k', 'record:original'].includes(value)) void record(value.slice(7));
    if (value === 'close') requestClose();
  });
  let attemptInProgress = false;
  let pressed = false;
  let probing = false;
  let lastStats = 0;
  let lastFrame = 0;
  let lastCount = 0;
  let lastTime = -1;
  window.on('restore', () => { lastFrame = Date.now(); });
  let opened = 0;
  let pageReady = false;
  const webCastHint = '如果画面打不开，请在头显端开启「投屏至网页」。';
  let carriedVideo = false;
  let sessionPlayed = false;
  let videoStyle;

  async function releaseSession() {
    covering = true;
    captureNotice = '';
    castNotice = '正在结束头显投屏…';
    castError = false;
    refreshNotice();
    let phase = 'page';
    let done = false;
    let deadline;
    const finish = async () => {
      if (videoStyle) await browser.removeInsertedCSS(videoStyle);
      phase = 'control';
      while (!done && !browser.isDestroyed()) {
        // Navigation can replace the JS context while the confirmation is in flight.
        // Keep the phase here so a fresh document never receives a second click.
        if (URL.parse(browser.getURL())?.origin !== address.origin) return 'page';
        try {
          phase = await browser.executeJavaScriptInIsolatedWorld(47, [{
            code: releaseScript + '(' + JSON.stringify(phase) + ')'
          }]);
          if (phase === 'confirmed') return phase;
        } catch {
          if (phase === 'control') return 'page';
          phase = 'receipt';
        }
        await new Promise(resolve => setTimeout(resolve, 120));
      }
      return 'page';
    };
    try {
      return await Promise.race([finish(), new Promise(resolve => {
        deadline = setTimeout(() => resolve(phase), 6500);
      })]);
    } catch {
      return 'page';
    } finally {
      done = true;
      clearTimeout(deadline);
    }
  }

  function failure(message) {
    covering = true;
    attemptInProgress = false;
    castNotice = message;
    castError = true;
    refreshNotice();
  }

  let lastRecovery = -Infinity;
  async function interrupt(message, reason = 'ERR_CAST_PAGE_FAILED') {
    if (askingToClose || quitting || window.isDestroyed() || (!carriedVideo && !attemptInProgress)) return;
    const recover = carriedVideo && reason === 'ERR_CAST_STALLED' && Date.now() - lastRecovery > 60000;
    const previous = opened;
    send(carriedVideo ? 'cast-interrupted' : 'cast-network:' + reason);
    carriedVideo = false;
    failure(recover ? webCastHint + '正在恢复连接…' : message);
    await recordingWork?.catch(() => {});
    await stopRecording();
    if (recover && !askingToClose && !quitting && !window.isDestroyed() && opened === previous) {
      lastRecovery = Date.now();
      void connect();
    }
  }

  async function connect() {
    covering = true;
    pressed = false;
    carriedVideo = false;
    originalAllowed = false;
    lastCount = 0;
    attemptInProgress = true;
    castError = false;
    castNotice = '正在连接头显画面…';
    pageReady = false;
    opened = Date.now();
    refreshNotice();
    if (videoStyle) {
      void browser.removeInsertedCSS(videoStyle).catch(() => {});
      videoStyle = undefined;
    }
    const attempt = opened;
    const active = () => !quitting && !askingToClose && !window.isDestroyed() &&
      attemptInProgress && opened === attempt;
    if (!await directRoute) {
      if (active()) {
        failure('无法建立局域网直连，请检查电脑网络设置。');
        send('cast-network:ERR_PROXY_CONFIGURATION_FAILED');
      }
      return;
    }
    let route = 0;
    let notified = false;
    const requestedHosts = new Set();
    let refreshRoutes = !routes.length || (windows && browser.getURL() !== '');
    const waitNotice = () => {
      if (!notified) send('cast-waiting');
      notified = true;
      castNotice = requestedHosts.size && Date.now() - opened < 9000 ? '正在尝试开启头显投屏…' : webCastHint + '正在自动重连…';
      refreshNotice();
    };
    while (active()) {
      if (refreshRoutes) {
        waitNotice();
        routes = await resolveRoutes();
        if (!active()) return;
        if (!routes.length) {
          if (Date.now() - opened >= 120000) {
            failure('未获取到头显地址，请连接头显并开启「投屏至网页」，然后重试。');
            send('cast-network:ERR_CAST_ADDRESS_UNAVAILABLE');
            return;
          }
          castNotice = '正在获取头显地址，请连接头显并开启「投屏至网页」。';
          refreshNotice();
          await new Promise(resolve => setTimeout(resolve, 3000));
          continue;
        }
        refreshRoutes = false;
        route = 0;
      }
      address = routes[route];
      let deadline;
      let timedOut = false;
      try {
        // Bound a stale route without a separate HTTP probe or duplicate cast request.
        deadline = setTimeout(() => {
          if (active() && !pressed) {
            timedOut = true;
            browser.stop();
          }
        }, routes.length > 1 ? 3500 : 6500);
        sessionPlayed = false;
        await browser.loadURL(address.href);
        if (active()) {
          pageReady = true;
          opened = Date.now();
          castNotice = '正在连接头显画面…';
          refreshNotice();
        }
        return;
      } catch (error) {
        if (!active() || pressed) return;
        const code = timedOut ? 'ERR_TIMED_OUT' :
          (/^ERR_[A-Z0-9_]+$/.test(error.code) ? error.code : 'ERR_FAILED');
        const temporary = ['ERR_CONNECTION_REFUSED', 'ERR_CONNECTION_RESET', 'ERR_CONNECTION_CLOSED',
          'ERR_CONNECTION_TIMED_OUT', 'ERR_ADDRESS_UNREACHABLE', 'ERR_NETWORK_CHANGED',
          'ERR_TIMED_OUT', 'ERR_EMPTY_RESPONSE', 'ERR_INTERNET_DISCONNECTED'].includes(code);
        if (!temporary || Date.now() - opened >= 120000) {
          const detail = code === 'ERR_CONNECTION_REFUSED' ? webCastHint + '开启后请重试。' :
            code.includes('TIMED_OUT') ? '连接超时，请开启「投屏至网页」并检查局域网隔离和防火墙。' :
            code === 'ERR_ADDRESS_UNREACHABLE' ? '无法访问头显地址，请检查电脑与头显是否在同一局域网。' :
            '网页投屏连接失败，请检查电脑网络设置。';
          failure(detail + '（' + code + '）');
          send('cast-network:' + code);
          return;
        }
        // Only a failed local connection may request startup, never a declined cast.
        if (!requestedHosts.has(address.hostname) && ['ERR_CONNECTION_REFUSED', 'ERR_CONNECTION_TIMED_OUT', 'ERR_TIMED_OUT'].includes(code)) {
          requestedHosts.add(address.hostname);
          send('cast-prepare:' + address.hostname);
        }
        route = (route + 1) % routes.length;
        refreshRoutes = windows && route === 0;
        waitNotice();
        await new Promise(resolve => setTimeout(resolve, route ? 100 : 3000));
      } finally {
        clearTimeout(deadline);
      }
    }
  }

  controls.on('did-finish-load', refreshNotice);
  notice.webContents.on('did-finish-load', refreshNotice);
  notice.webContents.loadFile(join(__dirname, 'notice.html')).catch(() => {});
  browser.on('did-start-navigation', details => {
    if (!askingToClose && !quitting && details.isMainFrame && !details.isSameDocument && carriedVideo) {
      void interrupt('投屏画面已中断，请重试。');
    }
  });
  browser.on('render-process-gone', () => {
    if (!askingToClose && !quitting) void interrupt('投屏画面已中断，请重试。');
  });
  controls.loadFile(controlsFile).then(() => {
    if (quitting) return;
    bringForward();
    send('ready');
    connect();
  }).catch(failStartup);
  const waitingTimedOut = '等待投屏画面超时。若头显出现确认提示，请选择允许；也可重试。';
  probe = setInterval(async () => {
    if (!pageReady || probing || askingToClose || quitting || browser.isDestroyed() || (!attemptInProgress && !carriedVideo)) return;
    probing = true;
    try {
      const observation = await browser.executeJavaScriptInIsolatedWorld(47, [{ code: `
        (() => {
          const v = document.querySelector('video');
          if (v?.videoWidth && v.readyState >= 2 && !v.paused) {
            const q = v.getVideoPlaybackQuality();
            if (q.totalVideoFrames > 0 || v.currentTime > 0) {
              return { video: [v.videoWidth, v.videoHeight, v.currentTime, q.totalVideoFrames, q.droppedVideoFrames] };
            }
          }
          const text = document.body?.innerText ?? '';
          if (text.includes('该 PICO 设备不接受投屏')) return { declined: true };
          if (!${pressed} && ${attemptInProgress}) {
            const start = Array.from(document.querySelectorAll('button,[role="button"]')).find(
              button => (button.innerText || button.textContent).trim() === '建立投屏' && !button.disabled &&
                        button.getAttribute('aria-disabled') !== 'true' && button.getClientRects().length &&
                        getComputedStyle(button).visibility === 'visible');
            if (start) {
              start.click();
              return { requested: true };
            }
          }
          return {};
        })()` }]);
      if (window.isDestroyed() || askingToClose || quitting) return;
      if (observation?.video) {
        const [width, height] = observation.video;
        const allowOriginal = width < 2560 || height < 1440;
        if (originalAllowed !== allowOriginal) {
          originalAllowed = allowOriginal;
          refreshNotice();
        }
        if (pressed) sessionPlayed = true;
        const frameCount = observation.video[3];
        if (frameCount !== lastCount || (frameCount === 0 && observation.video[2] !== lastTime) || covering) {
          lastFrame = Date.now();
          lastCount = frameCount;
          lastTime = observation.video[2];
        }
        if (covering) {
          videoStyle = await browser.insertCSS(
            'html,body{background:#050505!important}body *{visibility:hidden!important}video{' +
            'visibility:visible!important;position:fixed!important;inset:0!important;width:100%!important;' +
            'height:100%!important;object-fit:contain!important;z-index:2147483647!important}'
          );
          if (askingToClose || quitting || window.isDestroyed() || !attemptInProgress) return;
          covering = false;
          carriedVideo = true;
          send('cast-playing');
          attemptInProgress = false;
          castNotice = '';
          castError = false;
          refreshNotice();
        }
        if (Date.now() - lastFrame > 12000) {
          await interrupt('投屏画面已停止更新，请重试。', 'ERR_CAST_STALLED');
          return;
        }
        if (Date.now() - lastStats >= 5000) {
          lastStats = Date.now();
          console.error('LinkDeskCastPlayback px=%s×%s seconds=%s frames=%s dropped=%s', ...observation.video);
        }
      } else if (observation?.declined) {
        await interrupt('头显未接受投屏。请重试，若头显出现确认提示，再选择允许。', 'ERR_CAST_DECLINED');
      } else if (observation?.requested && !pressed) {
        pressed = true;
        castNotice = '正在等待头显画面…';
        refreshNotice();
      } else if (attemptInProgress && Date.now() - opened > 45000) {
        await interrupt(waitingTimedOut, 'ERR_CAST_VIDEO_TIMEOUT');
      } else if (carriedVideo && Date.now() - lastFrame > 12000) {
        await interrupt('投屏画面已中断，请重试。', 'ERR_CAST_STALLED');
      }
    } catch {
      if (!window.isDestroyed() && attemptInProgress && Date.now() - opened > 45000) {
        await interrupt(waitingTimedOut, 'ERR_CAST_VIDEO_TIMEOUT');
      }
    } finally {
      probing = false;
    }
  }, 750);
}).catch(failStartup);
