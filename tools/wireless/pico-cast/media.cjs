'use strict';
const { randomUUID } = require('node:crypto');
const { readFileSync } = require('node:fs');
const { link, mkdir, open, unlink } = require('node:fs/promises');
const { isAbsolute, join } = require('node:path');
const { setTimeout: delay } = require('node:timers/promises');

const source = readFileSync(join(__dirname, 'media-source.js'), 'utf8');
const PNG = Buffer.from('89504e470d0a1a0a', 'hex');
const maxChunk = 48 * 1024 * 1024;

async function remove(path) {
  await unlink(path).catch(() => {});
}

async function playableLength(file, length) {
  let offset = 0;
  let end = 0;
  let init = false;
  let fragment = false;
  const header = Buffer.alloc(16);
  while (offset + 8 <= length) {
    if ((await file.read(header, 0, 8, offset)).bytesRead !== 8) break;
    let size = header.readUInt32BE();
    const type = header.toString('ascii', 4, 8);
    let headerSize = 8;
    if (size === 1) {
      if (offset + 16 > length || (await file.read(header, 8, 8, offset + 8)).bytesRead !== 8) break;
      size = Number(header.readBigUInt64BE(8));
      headerSize = 16;
    }
    if (!Number.isSafeInteger(size) || size < headerSize || size > length - offset) break;
    if (offset === 0 && type !== 'ftyp') break;
    offset += size;
    if (type === 'moov') init = true;
    if (type === 'moof') fragment = init;
    if (type === 'mdat' && fragment) {
      end = offset;
      fragment = false;
    }
  }
  return end;
}

class CastMedia {
  constructor(browser, folder) {
    if (!folder || !isAbsolute(folder)) throw new Error('invalid capture folder');
    this.browser = browser;
    this.folder = folder;
  }

  call(operation, ...args) {
    return Promise.race([
      this.browser.executeJavaScriptInIsolatedWorld(47, [{
        code: source + '\n;globalThis.linkDeskVideoCapture[' + JSON.stringify(operation) + '](' + args.map(value => JSON.stringify(value)).join(',') + ');'
      }]),
      delay(operation === 'screenshot' ? 10000 : 3000, undefined, { ref: false }).then(() => {
        throw new Error('capture timed out');
      })
    ]);
  }

  async screenshot() {
    const encoded = await this.call('screenshot');
    if (typeof encoded !== 'string' || encoded.length > maxChunk * 4 / 3) throw new Error('invalid frame');
    const image = Buffer.from(encoded, 'base64');
    if (!image.subarray(0, 8).equals(PNG)) throw new Error('invalid frame');
    await mkdir(this.folder, { recursive: true, mode: 0o700 });
    const stamp = new Date().toISOString().slice(0, 19).replace(/[-:]/g, '').replace('T', '-');
    const filename = process.platform === 'win32'
      ? `截图-${stamp}-${randomUUID().slice(0, 8)}.png` : randomUUID() + '.png';
    const path = join(this.folder, filename);
    const temporary = path + '.partial';
    const file = await open(temporary, 'wx', 0o600);
    try {
      try { await file.writeFile(image); } finally { await file.close(); }
      await link(temporary, path);
    } finally {
      await remove(temporary);
    }
  }

  async begin(quality) {
    await mkdir(this.folder, { recursive: true, mode: 0o700 });
    const path = join(this.folder, randomUUID().replaceAll('-', '') + '.mp4');
    const temporary = path + '.partial';
    const file = await open(temporary, 'wx+', 0o600);
    try {
      const result = await this.call('start', quality);
      if (result?.insufficientResolution) {
        const error = new Error('source resolution too small');
        error.code = 'SOURCE_RESOLUTION';
        throw error;
      }
      this.recording = { path, temporary, file, size: 0, finished: false };
    } catch (error) {
      await file.close();
      await remove(temporary);
      await this.call('discard').catch(() => {});
      throw error;
    }
  }

  async take() {
    const recording = this.recording;
    if (recording.finished) return true;
    const result = await this.call('take');
    if (!Array.isArray(result?.chunks) || result.failed) throw new Error('recording failed');
    for (const chunk of result.chunks) {
      if (typeof chunk !== 'string' || chunk.length > maxChunk * 4 / 3) throw new Error('invalid recording chunk');
      const binary = Buffer.from(chunk, 'base64');
      await recording.file.writeFile(binary);
      recording.size += binary.length;
    }
    recording.finished = result.finished === true;
    recording.resolutionChanged = result.resolutionChanged === true;
    return recording.finished;
  }

  async end() {
    const recording = this.recording;
    if (!recording) return;
    let interrupted = false;
    try {
      if (!recording.finished) {
        try {
          await this.call('stop');
          const deadline = Date.now() + 5000;
          while (!await this.take()) {
            if (Date.now() >= deadline) throw new Error('recording did not finish');
            await delay(100);
          }
        } catch {
          interrupted = true;
        }
      }
      const length = await playableLength(recording.file, recording.size);
      if (!length) throw new Error('no complete video fragment');
      if (interrupted) await recording.file.truncate(length);
      await recording.file.close();
      await link(recording.temporary, recording.path);
      return { interrupted, resolutionChanged: recording.resolutionChanged };
    } finally {
      this.recording = undefined;
      await recording.file.close().catch(() => {});
      await remove(recording.temporary);
      if (!recording.finished) await this.call('discard').catch(() => {});
    }
  }
}
module.exports = { CastMedia };
