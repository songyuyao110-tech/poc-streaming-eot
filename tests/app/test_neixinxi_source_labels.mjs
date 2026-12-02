// Offline display-only regression: node tests/app/test_neixinxi_source_labels.mjs
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';

const html = readFileSync(new URL('../../ui/neixinxi.html', import.meta.url), 'utf8');
function section(start, end) {
  const first = html.indexOf(start);
  const last = html.indexOf(end, first);
  assert(first >= 0 && last > first, `Missing production section: ${start}`);
  return html.slice(first, last);
}
function element() {
  const classes = new Set();
  return {
    textContent: '', style: {}, children: [], clientWidth: 1200,
    classList: {add: value => classes.add(value), remove: value => classes.delete(value),
      contains: value => classes.has(value)},
    appendChild(child) { this.children.push(child); },
    getBoundingClientRect: () => ({width: 300}),
  };
}
const nodes = new Map();
const get = id => {
  if (!nodes.has(id)) nodes.set(id, element());
  return nodes.get(id);
};
const state = {lastNarration: '', carLog: []};
const context = vm.createContext({
  state, $: get, document: {createElement: element}, window: {innerHeight: 900},
  setTimeout: () => 1, clearTimeout: () => {},
  setCarSpeaking: on => { state.carSpeaking = on; },
  SEAT_NAME: {D: '主驾', P: '副驾'},
});
vm.runInContext(section('  function shortenNarration(text) {', '  // ---------- 中间大字'), context);
vm.runInContext(section('  const CAR_SPEECH_MS =', '  function setCarSpeaking(on) {'), context);
vm.runInContext(section('  function seedLogText(name, d) {', '  function lwLiveEndHTML() {'), context);

vm.runInContext("mindLine('这是一次读心场景，后半句维持原来的截断行为。')", context);
assert.equal(get('mindLayer').children[0].textContent, '读心：这是一次读心场景');
assert.equal(get('d-scene').textContent, '读心：这是一次读心场景');
assert.equal(state.lastNarration, '这是一次读心场景');
vm.runInContext("mindLine('这是一次读心场景，后半句维持原来的截断行为。')", context);
assert.equal(get('mindLayer').children.length, 1, 'Display prefix must not change deduplication');

for (const kind of ['done', 'ask_user']) {
  context.reply = {slot: 'formal', kind, text: '这是正式回复'};
  vm.runInContext('paintCarSpeech(reply)', context);
  assert.equal(get('carText').textContent, 'MVA：这是正式回复');
  assert.equal(state.carLog[0].text, '这是正式回复', 'Keep original payload/log text');
  assert.equal(context.reply.text, '这是正式回复');
}
for (const slot of ['ack', 'cushion', 'quiet', 'seed', '']) {
  context.reply = {slot, text: '不是正式 Agent 回复'};
  vm.runInContext('paintCarSpeech(reply)', context);
  assert.equal(get('carText').textContent, '不是正式 Agent 回复', `Do not mislabel ${slot}`);
}
vm.runInContext("paintCarSpeech({slot: 'formal', text: '  '})", context);
assert.equal(get('carSpeech').classList.contains('show'), false, 'Empty output must remain hidden');

context.events = [
  {kind: 'utterance', at: 1, seq: 1, payload: {seat: 'D', text: '用户原话'}},
  {kind: 'mind', at: 2, seq: 2, payload: {summary: '完整读心结果', revision: 2}},
  {kind: 'main', at: 3, seq: 3, payload: {name: 'au_executed', seat: 'D', run_id: 'reply',
    data: {kind: 'tool_call', spoken: '办理回执'}}},
  {kind: 'main', at: 4, seq: 4, payload: {name: 'au_executed', seat: 'D', run_id: 'ask',
    data: {kind: 'ask_user', arguments: {question: '正式回问'}}}},
  {kind: 'seed', at: 5, seq: 5, payload: {name: 'reply', data: {text: 'Seed 回复'}}},
];
const before = JSON.stringify(context.events);
const items = vm.runInContext('lwBuildItems(events)', context);
assert.equal(items.find(item => item.kind === 'speech').text, '用户原话');
assert.equal(items.find(item => item.kind === 'mind').text, '读心：完整读心结果');
assert.deepEqual(Array.from(items.filter(item => item.kind === 'agent'), item => item.text),
  ['MVA：办理回执', 'MVA：正式回问']);
assert.equal(items.find(item => item.kind === 'seed').text, '回复：Seed 回复');
assert.equal(JSON.stringify(context.events), before, 'Do not modify recorded source events');
console.log('PASS: live narration, formal replies/questions, history labels; non-Agent/empty output, raw data and dedup unchanged.');
