/**
 * Starts the "TeleCRM capture" GitHub workflow every 30 minutes.
 *
 * Why: GitHub runs scheduled workflows late (often hours apart). Asking GitHub to start a run now
 * (workflow_dispatch) starts it within about a minute.
 *
 * Setup (once), in the same Apps Script project as the Sheet receiver, or a new one:
 *   1. Paste this file as a new script file (File > New > Script file, name it run_timer).
 *   2. Project Settings > Script Properties > Add: GH_RUN_TOKEN = a GitHub fine-grained token with
 *      only the repository zenrad-capture and only "Actions: Read and write". Paste it there yourself;
 *      never in a chat or a file.
 *   3. Run installTimer once (choose it in the function list, then Run) and allow the permissions.
 *   Undo: run removeTimer.
 *
 * Safety:
 *   - It never turns the workflow back on. If the capture stopped itself (CAPTCHA, OTP, failed login,
 *     changed page), the workflow is disabled and this timer only skips until a person re-enables it.
 *   - It skips when a run is already queued or running, so runs never pile up.
 *   - The token is never logged or shown in an error message.
 *
 * Nightly sweep (added 21 Dec 2026): the first run after 02:00 India time each night re-reads the past 24 hours
 * (since_hours=24, max_pages=40) as a safety net. Every other run reads only what changed since the last run.
 */

var GH_REPO = 'ShubhashrayHousingIndia/zenrad-capture';
var GH_WORKFLOW = 'telecrm-capture.yml';
var GH_REF = 'main';
var TIMER_MINUTES = 30;
var SWEEP_HOUR_IST = 2;  // 02:00-02:59 India time

function installTimer() {
  removeTimer();
  ScriptApp.newTrigger('startCapture').timeBased().everyMinutes(TIMER_MINUTES).create();
  Logger.log('Timer set: startCapture every ' + TIMER_MINUTES + ' minutes.');
  startCapture();
}

function removeTimer() {
  ScriptApp.getProjectTriggers().forEach(function (t) {
    if (t.getHandlerFunction() === 'startCapture') ScriptApp.deleteTrigger(t);
  });
}

function startCapture() {
  var token = PropertiesService.getScriptProperties().getProperty('GH_RUN_TOKEN');
  if (!token) throw new Error('Script Property GH_RUN_TOKEN is not set.');
  var base = 'https://api.github.com/repos/' + GH_REPO + '/actions/workflows/' + GH_WORKFLOW;

  var wf = gh_(token, 'get', base);
  if (wf.code !== 200) throw new Error('GitHub answered ' + wf.code + ' when reading the workflow.');
  if (wf.body.state !== 'active') {
    Logger.log('Skipped: the workflow is ' + wf.body.state + '. A person must check TeleCRM and re-enable it.');
    return;
  }

  var busy = ['queued', 'in_progress', 'waiting', 'pending'].some(function (s) {
    var r = gh_(token, 'get', base + '/runs?per_page=1&status=' + s);
    return r.code === 200 && r.body.total_count > 0;
  });
  if (busy) {
    Logger.log('Skipped: a capture run is already queued or running.');
    return;
  }

  var props = PropertiesService.getScriptProperties();
  var today = Utilities.formatDate(new Date(), 'Asia/Kolkata', 'yyyy-MM-dd');
  var hour = Number(Utilities.formatDate(new Date(), 'Asia/Kolkata', 'H'));
  var sweep = hour === SWEEP_HOUR_IST && props.getProperty('LAST_SWEEP') !== today;
  var payload = { ref: GH_REF };
  if (sweep) payload.inputs = { since_hours: '24', max_pages: '40' };

  var res = gh_(token, 'post', base + '/dispatches', payload);
  if (res.code !== 204) throw new Error('GitHub answered ' + res.code + ' when starting the run.');
  if (sweep) props.setProperty('LAST_SWEEP', today);
  Logger.log(sweep ? 'Nightly 24-hour sweep started.' : 'Capture run started.');
}

function gh_(token, method, url, payload) {
  var opts = {
    method: method,
    muteHttpExceptions: true,
    headers: {
      Authorization: 'Bearer ' + token,
      Accept: 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28'
    }
  };
  if (payload) {
    opts.contentType = 'application/json';
    opts.payload = JSON.stringify(payload);
  }
  var r = UrlFetchApp.fetch(url, opts);
  var text = r.getContentText();
  var body = {};
  try { body = text ? JSON.parse(text) : {}; } catch (e) { body = {}; }
  return { code: r.getResponseCode(), body: body };
}
