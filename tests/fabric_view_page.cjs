// Runs the live view's page script without a browser: node fabric_view_page.cjs PAGE IDLE_S ENDED
// Prints the header pill, the one viewer's state and the video's, with the data that many seconds old.
const fs = require('fs'), vm = require('vm');
const [page, idle, ended] = process.argv.slice(2);
const script = fs.readFileSync(page, 'utf8').match(/<script>([\s\S]*)<\/script>/)[1];
const els = {};
const el = id => els[id] ||= { dataset: {}, style: {}, setAttribute() {}, querySelectorAll: () => [], appendChild() {} };
let now = 1000;
const rows = [{ k: 'sub', name: 'sub-c', node: 'c', t: 101, last_t: 100.9, n: 30, lost: 0, gap_ms: 34, g: 1, o: 1, seq: 1 },
  { k: 'tracks', node: 'c', t: 101, seq: 2, tracks: { h: { namespace: 'v', name: 'video', viewers: 1, per_s: 31, come: [], origin: true } } }];
const view = { order: ['c'], links: [], adapters: {}, named: {}, publisher: 'c', video_namespace: 'v', ended: ended === 'ended' ? 101 : null };
const ctx = vm.createContext({
  document: { getElementById: el, addEventListener() {}, documentElement: { dataset: {} } },
  performance: { now: () => now }, localStorage: { getItem: () => null, setItem() {} }, location: { search: '' },
  fetch: async () => ({ json: async () => ({ mode: 'live', epoch: 1, idle_s: 0, view, rows }) }),
  EventSource: class { close() {} }, URLSearchParams, setInterval() {}, setTimeout() {}, console, window: {},
});
vm.runInContext(script, ctx);
setImmediate(() => {
  now += idle * 1000;
  vm.runInContext('drawHeader(S.tmax)', ctx);
  console.log(JSON.stringify([els.mode.textContent, vm.runInContext("viewerState('sub-c', S.tmax).word", ctx),
    vm.runInContext('videoViewers(S.tmax)[0].word', ctx)]));
});
