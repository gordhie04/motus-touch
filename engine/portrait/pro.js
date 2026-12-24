/* Motus Touch: trained on ~14,500 professional retouches (FFHQR), see motus-train/.
   One network per face: returns the retouched face. Run once per face in
   the model worker and cached; the slider only scales the stored change, so it is instant. */
'use strict';

const MotusPro = (() => {
const TARGET = 460;                  // face-box width the network was trained at (FFHQ aligned faces at 1024 px)
const jobs = new Map();
const localAPI = '/api/warm-lama';
const localSize = 768;
let localAvailability;

function localAvailable() {
  if (!localAvailability) {
    localAvailability = ['127.0.0.1', 'localhost'].includes(location.hostname)
      ? fetch(localAPI).then(r => r.ok ? r.json() : null)
        .then(info => info?.available === true && info.size === localSize).catch(() => false)
      : Promise.resolve(false);
  }
  return localAvailability;
}

async function localFaceJob(src, W, H, x0, y0, cw, ch) {
  const size = localSize;
  const c = document.createElement('canvas'); c.width = c.height = size;
  const g = c.getContext('2d', { willReadFrequently: true });
  g.fillStyle = '#000'; g.fillRect(0, 0, size, size);
  const s = size / Math.max(cw, ch), dx = (size - cw * s) / 2, dy = (size - ch * s) / 2;
  g.imageSmoothingQuality = 'high';
  g.drawImage(src, x0, y0, cw, ch, dx, dy, cw * s, ch * s);
  const input = g.getImageData(0, 0, size, size).data;
  const blob = await new Promise(resolve => c.toBlob(resolve, 'image/png'));
  if (!blob) throw new Error('Could not encode the portrait crop');
  const response = await fetch(localAPI, { method: 'POST', body: blob });
  if (!response.ok) throw new Error('Warm + LaMa returned ' + response.status);
  const pixels = new Uint8Array(await response.arrayBuffer()), n = size * size;
  if (pixels.length !== n * 3) throw new Error('Warm + LaMa returned an invalid crop');
  const delta = new Float32Array(n * 3);
  for (let i = 0; i < n; i++) for (let channel = 0; channel < 3; channel++) {
    delta[channel * n + i] = (pixels[i * 3 + channel] - input[i * 4 + channel]) / 255;
  }
  return { x0: x0 - dx / s, y0: y0 - dy / s, sx: s, sy: s, PW: size, PH: size, delta, W, H, lama: true };
}

function planar(data, n) {
  const o = new Float32Array(3 * n);
  for (let i = 0; i < n; i++) { o[i] = data[i * 4] / 127.5 - 1; o[n + i] = data[i * 4 + 1] / 127.5 - 1; o[2 * n + i] = data[i * 4 + 2] / 127.5 - 1; }
  return o;
}

async function faceJob(src, W, H, face) {
  const fw = face.w * W, fh = face.h * H, L = 1.45 * Math.max(fw, fh), cx = face.x * W + fw / 2, cy = face.y * H + fh / 2;
  const x0 = Math.max(0, Math.floor(cx - L / 2)), y0 = Math.max(0, Math.floor(cy - L / 2));
  const cw = Math.min(W, Math.ceil(cx + L / 2)) - x0, ch = Math.min(H, Math.ceil(cy + L / 2)) - y0;
  if (cw < 32 || ch < 32) return null;
  if (await localAvailable()) {
    // Close-up square crops can go straight into the same pipeline as the local tool.
    const fullCrop = W === H && Math.max(fw, fh) >= .62 * W;
    try {
      return await (fullCrop ? localFaceJob(src, W, H, 0, 0, W, H)
                             : localFaceJob(src, W, H, x0, y0, cw, ch));
    } catch (error) {
      console.warn('Local Warm + LaMa failed; using browser retouching.', error);
    }
  }
  // bring the face to the training scale; the network needs sides that are multiples of 64
  const s = TARGET / Math.max(fw, 1), PW = Math.max(64, Math.round(cw * s / 64) * 64), PH = Math.max(64, Math.round(ch * s / 64) * 64);
  if (PW * PH > 1536 * 1536) return null;
  const c = document.createElement('canvas'); c.width = PW; c.height = PH;
  const g = c.getContext('2d', { willReadFrequently: true }); g.imageSmoothingQuality = 'high'; g.drawImage(src, x0, y0, cw, ch, 0, 0, PW, PH);
  const n = PW * PH, x = planar(g.getImageData(0, 0, PW, PH).data, n);
  const r = await MotusModels.run('motus_touch', { image: { type: 'float32', dims: [1, 3, PH, PW], data: x.slice() } }, ['retouched']);   // the worker takes ownership of what it is sent
  const out = r.retouched.data, delta = new Float32Array(3 * n);
  for (let i = 0; i < 3 * n; i++) delta[i] = (out[i] - x[i]) / 2;          // change in 0..1 units
  return { x0, y0, sx: PW / cw, sy: PH / ch, PW, PH, delta, W, H };
}

// the result for this image size, scaled from one computed at another size (same photo) if needed
function at(face, W, H) {
  const all = face.pro; if (!all) return undefined;
  const own = all[W + 'x' + H]; if (own !== undefined) return own;
  for (const e of Object.values(all)) {
    if (e === null) return null;
    if (!e.W) continue;
    const k = W / e.W; if (Math.abs(H / e.H - k) > .01) continue;
    return { ...e, x0: e.x0 * k, y0: e.y0 * k, sx: e.sx / k, sy: e.sy / k, W, H };
  }
  return undefined;
}
const key = (photo, img) => photo.id + '|' + img.width + 'x' + img.height + '|pro';
const ck = img => img.width + 'x' + img.height;
function ready(photo, img, a) { return a.faces.every(f => at(f, img.width, img.height) !== undefined); }
function busy(photo, img) { return jobs.has(key(photo, img)); }
function prepare(photo, img, a) {
  const k = key(photo, img); if (jobs.has(k)) return jobs.get(k);
  const src = img instanceof ImageData ? (() => { const c = document.createElement('canvas'); c.width = img.width; c.height = img.height; c.getContext('2d').putImageData(img, 0, 0); return c; })() : img;
  const p = (async () => {
    for (const f of a.faces) {
      f.pro = f.pro || {};
      if (f.pro[ck(img)] !== undefined) continue;
      const cached = at(f, img.width, img.height);
      f.pro[ck(img)] = cached?.lama ? cached : await faceJob(src, img.width, img.height, f);
    }
  })().finally(() => jobs.delete(k));
  jobs.set(k, p); return p;
}
function drop(a, img) { for (const f of a.faces) if (f.pro) delete f.pro[ck(img)]; }

// the learned change mapped onto a face region once (bilinear, faded at the crop border)
function regionMap(P, w, h, rx0, ry0) {
  const { x0, y0, sx, sy, PW, PH, delta } = P, N = PW * PH, n = w * h, d = new Float32Array(3 * n);
  for (let y = 0; y < h; y++) { const fy = (ry0 + y + .5 - y0) * sy - .5; if (fy < -.5 || fy > PH - .5) continue;
    for (let x = 0; x < w; x++) { const fx = (rx0 + x + .5 - x0) * sx - .5; if (fx < -.5 || fx > PW - .5) continue;
      const edge = Math.min(1, Math.min(fx + .5, PW - .5 - fx) / (PW * .05), Math.min(fy + .5, PH - .5 - fy) / (PH * .05)); if (edge <= 0) continue;
      const ax = Math.max(0, Math.min(PW - 1, Math.floor(fx))), ay = Math.max(0, Math.min(PH - 1, Math.floor(fy))), bx = Math.min(PW - 1, ax + 1), by = Math.min(PH - 1, ay + 1);
      const tx = Math.max(0, Math.min(1, fx - ax)), ty = Math.max(0, Math.min(1, fy - ay)), w00 = (1 - tx) * (1 - ty), w10 = tx * (1 - ty), w01 = (1 - tx) * ty, w11 = tx * ty, i = y * w + x;
      for (let c = 0; c < 3; c++) { const o = c * N; d[c * n + i] = (delta[o + ay * PW + ax] * w00 + delta[o + ay * PW + bx] * w10 + delta[o + by * PW + ax] * w01 + delta[o + by * PW + bx] * w11) * edge; } } }
  return d;
}
// add `amount` of the learned change inside `allow` (soft skin mask, region coordinates); C caches the mapping per face region
function apply(R, G, B, P, amount, allow, w, h, rx0, ry0, C) {
  const d = C && C.proMap && C.proMap.src === P.delta && C.proMap.w === w ? C.proMap.d : (() => { const d = regionMap(P, w, h, rx0, ry0); if (C) C.proMap = { src: P.delta, w, d }; return d; })();
  const n = w * h;
  for (let i = 0; i < n; i++) { const a = allow[i] * amount; if (a <= 0) continue; R[i] += d[i] * a; G[i] += d[n + i] * a; B[i] += d[2 * n + i] * a; }
}

// on by default; localStorage motus.retouchEngine = 'classic' switches back to the ABPN + spot tools
let enabled = true; try { enabled = localStorage.getItem('motus.retouchEngine') !== 'classic'; } catch (e) {}
return { prepare, ready, busy, drop, apply, at, get enabled() { return enabled && !!MotusModels.registry.motus_touch; } };
})();
