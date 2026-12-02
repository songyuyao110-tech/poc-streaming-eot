// Offline regression using production functions, fake sockets/media/fetch; no service or memory writes.
// Run: node tests/app/test_neixinxi_session_lifecycle.mjs
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const html = readFileSync(new URL('../../ui/neixinxi.html', import.meta.url), 'utf8');
function section(start, end) {
  const first = html.indexOf(start), last = html.indexOf(end, first);
  assert(first >= 0 && last > first, start);
  return html.slice(first, last);
}
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => { resolve = yes; reject = no; });
  return {promise, resolve, reject};
};
const response = body => ({ok: true, json: async () => body});
function harness() {
  const h = {requests: [], sockets: [], packets: [], paints: [], timeouts: [], timers: new Set(), counter: 0};
  const nodes = new Map();
  const get = id => {
    if (!nodes.has(id)) nodes.set(id, {
      value: '', textContent: '', style: {}, innerHTML: '', srcObject: null,
      videoWidth: 1280, videoHeight: 720, play: async () => {}, replaceChildren() {},
      classList: {add() {}, remove() {}, contains: () => false},
      addEventListener(name, callback) { this[name] = callback; },
    });
    return nodes.get(id);
  };
  h.node = get;
  const media = () => ({stops: 0, getTracks() { return [{stop: () => { this.stops += 1; }}]; }});
  h.media = media;
  h.state = {
    scheme: 'original', sessionId: null, turn: 0, phase: 'idle', running: false,
    text: {sessionId: null, opening: null, ws: {D: null, P: null}},
    mic: {D: null, P: null}, threshold: {D: -45, P: -45}, eotMode: 'real', primed: null,
    camera: {request: 0, on: false, stream: null, timer: null, count: 0},
    logWin: {open: false, sessionId: null, data: null, loading: false},
    final: {}, eot: {}, wait: {}, speaking: {}, quiet: {}, level: {}, wsRetry: {}, seed: {},
  };
  class Socket {
    static OPEN = 1;
    constructor(url) {
      this.url = url; this.readyState = 0; this.sent = []; h.sockets.push(this);
      queueMicrotask(() => {
        if (this.readyState === 3 || h.autoReady === false) return;
        this.readyState = 1; this.onopen?.();
        this.onmessage?.({data: JSON.stringify({kind: url.includes('/asr?') ? 'asr_ready' : 'ready', data: {}})});
      });
    }
    send(data) { this.sent.push(data); }
    close() { this.readyState = 3; this.onclose?.(); }
  }
  const noop = () => {};
  let remembered = 'old-acceptance-session';
  const c = {
    state: h.state, $: get, SEATS: ['D', 'P'], SEAT_NAME: {D: '主驾', P: '副驾'},
    WebSocket: Socket, location: {origin: 'http://offline.test'},
    CONNECT_TIMEOUT_MS: 8000, STAGE_CN: {}, MicRoute: {}, CAR_SPEECH_MS: 4200,
    setTimeout: callback => { h.timeouts.push(callback); return callback; }, clearTimeout: noop,
    setInterval: () => { const timer = {}; h.timers.add(timer); return timer; },
    clearInterval: timer => h.timers.delete(timer),
    performance: {now: () => 10},
    document: {createElement: () => ({getContext: () => ({drawImage: noop,
      getImageData: () => ({data: new Uint8ClampedArray(16)})}), toDataURL: () => 'data:image/jpeg;base64,AAAA'})},
    navigator: {mediaDevices: {getUserMedia: () => h.getMedia ? h.getMedia() : Promise.resolve(media())}},
    fetch: async (url, options) => {
      h.requests.push({url, body: options?.body ? JSON.parse(options.body) : null});
      const custom = h.onFetch?.(url, options);
      if (custom !== undefined) return custom;
      if (url === '/api/neixinxi/open') return response({session_id: `local-${++h.counter}`,
        model: 'offline', mind_engine: {}, thresholds: {D: -45, P: -45}, eot: {mode: 'real', label: 'offline test'}});
      if (url === '/api/neixinxi/reset' || url === '/api/neixinxi/say') return response({ok: true});
      throw new Error(`Unexpected request: ${url}`);
    },
    rememberLive: value => { remembered = value; }, rememberedLive: () => remembered,
    paintCarSpeech: noop, hideRecallCard: noop, paintSeat: noop, paintLevel: noop,
    paintTextLive: noop, lwPaintStatus: noop, paintStartButton: noop, paintMicMode: noop,
    paintMicName: noop, paintThreshold: noop, paintOpenInfo: noop, syncDeviceLabels: noop,
    clearNotice: noop, sendRouteClaim: noop, reconnectSeatSocket: () => h.paints.push('reconnect'),
    setNotice: noop, addError: text => h.paints.push(text), showError: text => h.paints.push(text),
    paintHubSeat: (...args) => h.paints.push(args), paintHubSource: noop,
    lwRender: data => h.paints.push(data), paintMemoryRecall: data => h.paints.push(data),
    handlePacket: (seat, packet) => h.packets.push({seat, packet}),
    activeSeats: () => ['D', 'P'], primeAudio: () => ({context: {close: noop}}),
    ensureSeatRoute: async () => ({}), closePrimedAudio: noop, describeError: error => error.message,
    openSeatAudio: async seat => { h.state.mic[seat] = {stream: media()}; return true; },
  };
  h.context = vm.createContext(c);
  vm.runInContext('let carHideTimer = null;', h.context);
  for (const [a, b] of [
    ['  function originalSessionId()', '  function paintTextLive()'],
    ['  function lwCurrentSessionId()', '  function lwMicSeats()'],
    ['  async function lwResolveSession()', '  function lwOpen()'],
    ['  async function endLiveSession(', '  // 写前快判断'],
    ['  async function loadHub()', '  // ---------- 设备枚举'],
    ['  function connectSeat(', '  // 浏览器这条 WS'],
    ['  function stopSeat(', '  function paintStartButton()'],
    ['  async function start()', '  // ---------- 方案开关'],
    ['  async function cameraOn()', '  // ---------- 文字验证'],
    ['  function connectTextSeat(', '  function paintOpenInfo('],
    ['  async function connectTextSeats(', "  $('textBtn').addEventListener"],
    ["  $('d-mem-go').addEventListener", '  // ---------- 抽屉'],
  ]) vm.runInContext(section(a, b), h.context);
  h.call = code => vm.runInContext(code, h.context);
  return h;
}
let count = 0;
async function test(name, fn) { await fn(); console.log(`PASS ${++count}: ${name}`); }

await test('cold page and log panel never select remembered/global live sessions', async () => {
  assert(!html.includes('/api/neixinxi/live'));
  assert(!html.includes('resumeLiveSession'));
  const h = harness();
  assert.equal(await h.call('lwResolveSession()'), '');
  h.state.logWin.open = true;
  await h.call('lwRefresh(true)');
  assert.equal(h.requests.length, 0);
});
await test('explicit text/camera requests share one fresh local session and accept current quiet speech', async () => {
  const h = harness();
  const [a, b] = await Promise.all([h.call('ensureTextSession()'), h.call('ensureTextSession()')]);
  assert.equal(a, b); assert.equal(h.requests.filter(x => x.url.endsWith('/open')).length, 1);
  assert.equal(h.sockets.length, 2);
  assert.equal(h.call('frameSocket().nxSessionId'), a);
  h.state.text.ws.D.onmessage({data: JSON.stringify({kind: 'event', data: {event: 'car_speech', slot: 'quiet'}})});
  assert.equal(h.packets.at(-1).packet.data.slot, 'quiet', 'Keep current-session quiet speech enabled');
});
await test('stop is immediate even while remote reset hangs, with no camera fallback to old text', async () => {
  const h = harness(); await h.call('cameraOn()');
  const old = h.state.text.sessionId, stream = h.state.camera.stream;
  const reset = deferred(); h.onFetch = url => url.endsWith('/reset') ? reset.promise : undefined;
  h.call('stop()');
  assert.equal(h.state.text.sessionId, null); assert.equal(h.state.sessionId, null);
  assert.equal(h.call('frameSocket()'), null); assert.equal(h.state.camera.on, false);
  assert.equal(h.timers.size, 0); assert(stream.stops > 0);
  assert(h.sockets.every(x => x.readyState === 3));
  const current = await h.call('ensureTextSession()'); assert.notEqual(current, old);
  reset.resolve(response({ok: true})); await Promise.resolve();
  assert.equal(h.state.text.sessionId, current, 'Late reset must not clear a new session');
});
await test('old text events and onclose cannot overwrite a replacement socket, even in the same turn', async () => {
  const h = harness(); await h.call('ensureTextSession()');
  const old = h.state.text.ws.D; old.readyState = 3;
  await h.call('connectTextSeat("D", state.text.sessionId)');
  const current = h.state.text.ws.D, before = h.packets.length;
  old.onmessage({data: JSON.stringify({kind: 'event', data: {event: 'car_speech', text: 'old'}})});
  old.onclose(); assert.equal(h.state.text.ws.D, current); assert.equal(h.packets.length, before);
});
await test('late open cannot resurrect a stopped session or clear a newer opening request', async () => {
  const h = harness(), late = deferred(); let opens = 0;
  h.onFetch = url => url.endsWith('/open') && ++opens === 1 ? late.promise : undefined;
  const old = h.call('ensureTextSession()'); const oldResult = Promise.allSettled([old]);
  h.call('stop()');
  const current = await h.call('ensureTextSession()');
  late.resolve(response({session_id: 'orphan-old'}));
  assert.equal((await oldResult)[0].status, 'rejected');
  assert.equal(h.state.text.sessionId, current); assert.equal(h.state.text.opening, null);
  assert(h.requests.some(x => x.url.endsWith('/reset') && x.body.session_id === 'orphan-old'));
});
await test('late hub, log and memory responses never update a new session', async () => {
  const h = harness(); await h.call('ensureTextSession()');
  const hub = deferred(), log = deferred(), memory = deferred();
  h.onFetch = url => url.includes('/hub?') ? hub.promise : url.includes('/log/') ? log.promise
    : url.includes('/memory?') ? memory.promise : undefined;
  h.state.logWin.open = true; h.node('d-mem-query').value = 'offline query';
  const requests = [h.call('loadHub()'), h.call('lwRefresh(true)'), h.node('d-mem-go').click()];
  await Promise.resolve(); await Promise.resolve();
  h.call('stop()'); h.state.logWin.open = false;
  const next = await h.call('ensureTextSession()'); const before = h.paints.length;
  hub.resolve(response({hub: {D: {old: true}}}));
  log.resolve(response({session: {session_id: 'old'}, events: []}));
  memory.resolve(response({query: {items: ['old-memory']}}));
  await Promise.all(requests);
  assert.equal(h.paints.length, before); assert.equal(h.state.text.sessionId, next);
});
await test('mic text uses same-session HTTP without replacing ASR, and old mic callbacks are ignored', async () => {
  const h = harness(); await h.call('start()');
  assert.equal(h.state.phase, 'listening'); assert.equal(h.sockets.length, 2);
  assert(h.sockets.every(x => x.url.includes('/asr?')));
  const sid = h.state.sessionId;
  h.node('textInput-D').value = 'current text'; await h.call('sendText("D")');
  assert(h.requests.some(x => x.url.endsWith('/say') && x.body.session_id === sid));
  assert.equal(h.sockets.length, 2);
  const old = h.state.mic.D.socket;
  await h.call('connectSeat("D", state.sessionId, state.turn, true)');
  const replacement = h.state.mic.D.socket, before = h.packets.length;
  old.onmessage({data: JSON.stringify({kind: 'event', data: {event: 'car_speech', text: 'old'}})});
  old.onerror(); old.onclose(); assert.equal(h.state.mic.D.socket, replacement);
  assert.equal(h.packets.length, before);
});
await test('camera-only sends real frame commands to a fresh local session; starting mic changes only to its new scene', async () => {
  const h = harness(); await h.call('cameraOn()');
  const old = h.state.text.sessionId;
  h.call('sendFrame()');
  assert(h.sockets.some(x => x.sent.some(value => JSON.parse(value).cmd === 'frame')));
  await h.call('start()');
  assert.notEqual(h.state.sessionId, old);
  assert.equal(h.call('frameSocket().nxSessionId'), h.state.sessionId);
  assert(h.sockets.filter(x => x.nxSessionId === old).every(x => x.readyState === 3));
});
await test('camera permission returning after cameraOff does not restart media or create a session', async () => {
  const h = harness(), permission = deferred(), stream = h.media();
  h.getMedia = () => permission.promise;
  const camera = h.call('cameraOn()'); h.call('cameraOff()');
  permission.resolve(stream); await camera;
  assert(stream.stops > 0); assert.equal(h.state.camera.on, false);
  assert.equal(h.requests.length, 0); assert.equal(h.timers.size, 0);
});
await test('late failed mic start cannot abort a newer live session', async () => {
  const h = harness(), late = deferred(); let opens = 0;
  h.onFetch = url => url.endsWith('/open') && ++opens === 1 ? late.promise : undefined;
  const old = h.call('start()');
  for (let i = 0; i < 10; i += 1) await Promise.resolve();
  assert(h.requests.some(x => x.url.endsWith('/open')));
  h.call('stop()'); await h.call('start()'); const current = h.state.sessionId;
  late.reject(new Error('old network failure')); await old;
  assert.equal(h.state.sessionId, current); assert.equal(h.state.phase, 'listening');
});
await test('concurrent same-session text reconnects share sockets instead of replacing CONNECTING ones', async () => {
  const h = harness(); await h.call('ensureTextSession()');
  h.state.text.ws.D.close(); h.state.text.ws.P.close();
  h.autoReady = false;
  const before = h.sockets.length;
  const a = h.call('ensureTextSession()'), b = h.call('ensureTextSession()');
  assert.equal(h.sockets.length - before, 2);
  for (const socket of h.sockets.slice(before)) {
    socket.readyState = 1; socket.onopen();
    socket.onmessage({data: JSON.stringify({kind: 'ready', data: {}})});
  }
  assert.equal(await a, await b);
});
await test('camera can open while microphone handshakes are pending without starting another session', async () => {
  const h = harness(); h.state.phase = 'connecting';
  await h.call('cameraOn()');
  assert.equal(h.state.camera.on, true); assert.equal(h.requests.length, 0);
  assert.equal(h.call('frameSocket()'), null);
});
await test('late microphone permission never overwrites a newer microphone reference', async () => {
  const h = harness(), permission = deferred(), stream = h.media();
  h.getMedia = () => permission.promise;
  vm.runInContext(section('  async function openSeatAudio(', '  // 告诉服务端'), h.context);
  h.context.audio = {context: {}, resumed: Promise.resolve(true)};
  const opening = h.call('openSeatAudio("D", state.turn, audio, {deviceId: "mic", label: "test"})');
  h.state.turn += 1;
  const current = {stream: h.media()}; h.state.mic.D = current;
  permission.resolve(stream);
  assert.equal(await opening, false); assert.equal(h.state.mic.D, current);
  assert(stream.stops > 0); assert.equal(current.stream.stops, 0);
});
await test('late audio-context resumption only clears its own mic, not its replacement', async () => {
  const h = harness(), resumed = deferred(), stream = h.media();
  stream.getAudioTracks = () => [{getSettings: () => ({})}];
  h.getMedia = async () => stream;
  h.context.MicRoute.grant = () => ({known: true, ok: true});
  vm.runInContext(section('  async function openSeatAudio(', '  // 告诉服务端'), h.context);
  h.context.audio = {context: {}, resumed: resumed.promise};
  const opening = h.call('openSeatAudio("D", state.turn, audio, {deviceId: "mic", label: "test"})');
  await Promise.resolve(); await Promise.resolve();
  const current = {stream: h.media()}; h.state.mic.D = current; h.state.turn += 1;
  resumed.resolve(true);
  assert.equal(await opening, false); assert.equal(h.state.mic.D, current); assert(stream.stops > 0);
});
await test('stale microphone reconnect neither reports errors nor changes retry counters in the new session', async () => {
  const h = harness(); await h.call('start()');
  vm.runInContext(section('  function reconnectSeatSocket(', '  function stopSeat('), h.context);
  const oldTurn = h.state.turn;
  h.autoReady = false;
  h.call('reconnectSeatSocket("D", state.turn)');
  h.timeouts.at(-1)();
  h.call('stop()'); h.autoReady = true; await h.call('start()');
  const before = h.paints.length, retry = h.state.wsRetry.D;
  h.context.oldTurn = oldTurn;
  h.call('reconnectSeatSocket("D", oldTurn)'); await Promise.resolve();
  assert.equal(h.paints.length, before); assert.equal(h.state.wsRetry.D, retry);
});
console.log(`All ${count} lifecycle regressions passed; no actual devices, network or memory writes.`);
