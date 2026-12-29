// Runs tools/run_timer.gs with stand-ins for Google and GitHub: no network, no mail. Started by tests/test_run_timer.py.
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const code = readFileSync(new URL('../tools/run_timer.gs', import.meta.url), 'utf8'), MIN = 60000;
function world(o = {}) {
  const w = { now: Date.parse('2026-12-29T11:34:00Z'), props: { GH_RUN_TOKEN: 'secret-token', ALERT_TO: ' a@example.com ', LAST_SWEEP: '' }, state: 'active', good: 5, code: 200, start: 204, busy: false, mails: [], started: [], logs: [], mailFails: false, ...o };
  class Now extends Date { constructor(...a) { super(...(a.length ? a : [w.now])); } static now() { return w.now; } }
  const answer = (c, body) => ({ getResponseCode: () => c, getContentText: () => (body ? JSON.stringify(body) : '') });
  const store = { getProperty: (k) => w.props[k] ?? null, setProperty: (k, v) => { w.props[k] = v; }, deleteProperty: (k) => { delete w.props[k]; } };
  const box = vm.createContext({
    Date: Now, Math, JSON, Number, String, Error, Logger: { log: (t) => w.logs.push(t) }, PropertiesService: { getScriptProperties: () => store },
    Utilities: { formatDate: (d, _, f) => { const t = new Date(d.getTime() + 330 * MIN).toISOString(); return f === 'H' ? String(Number(t.slice(11, 13))) : f === 'yyyy-MM-dd' ? t.slice(0, 10) : t.slice(11, 16); } },
    MailApp: { sendEmail: (m) => { if (w.mailFails) throw new Error('quota'); w.mails.push({ ...m }); } },
    UrlFetchApp: { fetch: (url, opts) => {
      assert.ok(url.startsWith('https://api.github.com/repos/'));
      if (w.down) throw new Error('Address unavailable: ' + url);
      if (url.endsWith('/dispatches')) { w.started.push(opts.payload); return answer(w.start); }
      if (url.includes('status=success')) return w.good === null ? answer(500) : answer(200, { workflow_runs: [{ updated_at: new Date(w.now - w.good * MIN).toISOString() }] });
      if (url.includes('/runs?')) return answer(200, { total_count: w.busy ? 1 : 0 });
      return answer(w.code, { state: w.state });
    } },
  });
  vm.runInContext(code, box);
  w.run = (f = 'startCapture') => vm.runInContext(`${f}()`, box); w.later = (m) => { w.now += m * MIN; };
  return w;
}
const subjects = (w) => w.mails.map((m) => m.subject.replace('Zenrad: ', ''));
const STOPPED = 'the TeleCRM update has stopped', AGAIN = 'the TeleCRM update runs again';

const good = (w, minutesAgo) => { w.good = minutesAgo; };
{ const w = world(); w.run(); assert.deepEqual([w.started.length, w.mails.length], [1, 0], 'all is well: it starts a run and writes nothing'); }
{ // switched off: one mail, a reminder after six hours, time to recover, and the all-clear only after a run that worked
  const w = world({ state: 'disabled_manually', good: 20 }), tick = (m = 30) => { w.later(m); w.good += m; w.run(); }; w.run();
  assert.deepEqual([subjects(w), w.mails[0].to, w.started.length], [[STOPPED], 'a@example.com', 0]);
  assert.match(w.mails[0].body, /switched itself off/); assert.match(w.mails[0].body, /Zenrad is not syncing/);
  for (let i = 0; i < 11; i++) tick(); assert.equal(w.mails.length, 1, 'no mail every half hour');
  tick(); assert.equal(w.mails.length, 2, 'a reminder after six hours');
  w.state = 'active'; tick(); tick(); assert.deepEqual([w.mails.length, w.started.length], [2, 2], 'on again: no new alarm yet, and no all-clear before a run has worked');
  good(w, 3); w.later(30); w.run(); w.later(30); w.run(); assert.deepEqual(subjects(w), [STOPPED, STOPPED, AGAIN], 'one all-clear'); assert.match(w.mails[2].body, /17:04/, 'since when, in India');
}
{ // switched on by a person soon after, with a good run from before the stop: that is no all-clear; and it stops again
  const w = world({ state: 'disabled_manually', good: 20 }); w.run(); w.state = 'active'; w.later(30); good(w, 50); w.run(); assert.equal(w.mails.length, 1, 'no all-clear from an old run');
  w.state = 'disabled_manually'; w.later(30); good(w, 80); w.run(); assert.deepEqual(subjects(w), [STOPPED, STOPPED], 'stopped once more: told at once');
}
{ // on again, but nothing works
  const w = world({ state: 'disabled_manually', good: 300 }); w.run(); w.state = 'active';
  for (const m of [30, 30, 30]) { w.later(m); w.good += m; w.run(); } assert.equal(w.mails.length, 1); w.later(30); w.good += 30; w.run(); assert.equal(w.mails.length, 2); assert.match(w.mails[1].body, /switched on, but/);
}
{ const w = world({ good: 76 }); w.run(); assert.deepEqual([subjects(w), w.started.length], [[STOPPED], 1], 'nothing has worked for long: told, and tried all the same'); }
{ const w = world({ good: 75 }); w.run(); assert.equal(w.mails.length, 0, 'the night export takes its time'); }
{ const w = world({ good: null }); w.run(); assert.deepEqual([w.mails.length, w.started.length], [0, 1], 'GitHub does not say when: nothing is claimed'); }
{ const w = world({ code: 401 }); assert.throws(() => w.run(), /401/); assert.equal(w.mails.length, 0); w.later(30); assert.throws(() => w.run(), /401/); assert.match(w.mails[0].body, /GH_RUN_TOKEN has probably expired/); }
{ const w = world({ code: 502 }); assert.throws(() => w.run(), /502/); w.code = 200; w.later(30); w.run(); w.code = 502; w.later(30); assert.throws(() => w.run(), /502/); assert.equal(w.mails.length, 0, 'a hiccup now and then is no trouble'); }
{ const w = world({ down: true }); for (const _ of [1, 2]) assert.throws(() => w.run(), /Address unavailable/); assert.equal(w.mails.length, 1); assert.ok(!w.mails[0].body.includes('Address unavailable'), 'only our own words'); }
{ const w = world({ start: 422 }); assert.throws(() => w.run(), /422/); assert.throws(() => w.run(), /422/); assert.equal(w.mails.length, 1); assert.ok(!w.mails[0].body.includes('expired')); }
{ const w = world({ good: 200, mailFails: true }); w.run(); assert.deepEqual([w.started.length, w.props.ALERTED], [1, undefined], 'a mail that fails keeps nothing from starting, and is tried again'); w.mailFails = false; w.later(30); w.run(); assert.equal(w.mails.length, 1); }
{ const w = world({ state: 'disabled_manually' }); delete w.props.ALERT_TO; w.run(); assert.deepEqual([w.mails.length, w.props.ALERTED], [0, undefined], 'no address: nothing is sent'); assert.throws(() => w.run('testAlert'), /ALERT_TO/); }
{ const w = world(); w.run('testAlert'); assert.deepEqual(subjects(w), ['test of the alarm']); }
{ const w = world({ now: Date.parse('2026-12-28T20:35:00Z') }); w.run(); w.later(30); w.run(); assert.deepEqual(w.started.map((p) => JSON.parse(p).inputs?.since_hours), ['24', undefined], 'the nightly sweep as before'); }
{ const w = world({ busy: true }); w.run(); assert.equal(w.started.length, 0, 'never two at once'); }
{ const w = world({ state: 'disabled_manually' }); w.run(); assert.ok(![...w.logs, ...w.mails.map((m) => m.body + m.subject)].some((t) => t.includes('secret-token')), 'the key is never told'); }
console.log('ok');
