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
 * Alarm (added 29 Dec 2026): it writes a mail when the capture is switched off, when no run has worked for 75 minutes, or when
 * GitHub does not let it start one twice in a row; again after 6 hours if that is still so; and once more when a run has worked
 * again. Setup (once):
 *   1. Project Settings > Script Properties > Add: ALERT_TO = the address the mail goes to. Never write it in this file.
 *   2. Choose testAlert in the function list, Run, and allow the permission to send mail. A test mail arrives.
 * Without ALERT_TO nothing is sent. A mail that fails never keeps a run from starting.
 *
 * Nightly sweep (added 21 Dec 2026): the first run after 02:00 India time each night re-reads the past 24 hours
 * (since_hours=24, max_pages=40) as a safety net. Every other run reads only what changed since the last run.
 */

var GH_REPO = 'ShubhashrayHousingIndia/zenrad-capture';
var GH_WORKFLOW = 'telecrm-capture.yml';
var GH_REF = 'main';
var TIMER_MINUTES = 30;
var SWEEP_HOUR_IST = 2;  // 02:00-02:59 India time
var QUIET_MINUTES = 75;   // no run has worked for so long: something is wrong
var REMIND_HOURS = 6;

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
  var props = PropertiesService.getScriptProperties();
  try {
    start_();
    props.deleteProperty('GH_FAILS');
  } catch (e) {
    var fails = Number(props.getProperty('GH_FAILS') || 0) + 1;   // one hiccup of GitHub is no trouble yet
    props.setProperty('GH_FAILS', String(fails));
    if (fails > 1) {
      var code = (/^GitHub answered (\d+)/.exec(e.message) || [])[1];
      problem_('github', 'The timer could not start the update at GitHub, twice in a row' + (code ? ' (answer ' + code + ')' : '') + '.'
        + (code === '401' ? ' The key GH_RUN_TOKEN has probably expired.' : ''));
    }
    throw e;
  }
}

function start_() {
  var token = PropertiesService.getScriptProperties().getProperty('GH_RUN_TOKEN');
  if (!token) throw new Error('Script Property GH_RUN_TOKEN is not set.');
  var base = 'https://api.github.com/repos/' + GH_REPO + '/actions/workflows/' + GH_WORKFLOW;

  var wf = gh_(token, 'get', base);
  if (wf.code !== 200) throw new Error('GitHub answered ' + wf.code + ' when reading the workflow.');
  if (wf.body.state !== 'active') {
    problem_('off', 'The update has switched itself off, or a person switched it off. It does not start again by itself.');
    Logger.log('Skipped: the workflow is ' + wf.body.state + '. A person must check TeleCRM and re-enable it.');
    return;
  }
  lookBack_(token, base);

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

/** The capture is switched on: has a run worked lately? Says nothing when GitHub does not tell. */
function lookBack_(token, base) {
  var r = gh_(token, 'get', base + '/runs?per_page=1&status=success');
  var last = r.code === 200 && r.body.workflow_runs && r.body.workflow_runs[0];
  if (!last) return;
  var worked = new Date(last.updated_at).getTime(), told = told_();
  if (told && worked > told.since) return fine_(told);
  // A person has just switched it on again: it gets its time, and is told anew if it switches itself off once more.
  if (told && told.kind === 'off') return tell_({ kind: 'on again', at: Date.now(), since: told.since, on: Date.now() });
  var from = Math.max(worked, (told && told.on) || 0);
  if (Date.now() - from > QUIET_MINUTES * 60000) {
    problem_('quiet', 'The update is switched on, but the last one that worked ended ' + when_(worked) + '.');
  }
}

function told_() { return JSON.parse(PropertiesService.getScriptProperties().getProperty('ALERTED') || 'null'); }
function tell_(told) { PropertiesService.getScriptProperties().setProperty('ALERTED', JSON.stringify(told)); }
function when_(ms) { return Utilities.formatDate(new Date(ms), 'Asia/Kolkata', "d MMM 'at' HH:mm") + ' India time'; }

/** One mail for each kind of trouble, and one more every REMIND_HOURS while it lasts. */
function problem_(kind, what) {
  try {
    var told = told_();
    if (told && told.kind === kind && Date.now() - told.at < REMIND_HOURS * 3600000) return;
    if (mail_('Zenrad: the TeleCRM update has stopped', what + '\n\nUntil it runs again, new leads and changes do not appear in Zenrad. Please work from TeleCRM. '
        + 'Nothing is lost: the next update that works brings everything since the last one.\n\nWhat to do: tell Claude "Zenrad is not syncing".\n\n'
        + 'https://github.com/' + GH_REPO + '/actions/workflows/' + GH_WORKFLOW)) {
      tell_({ kind: kind, at: Date.now(), since: told ? told.since : Date.now(), on: told ? told.on : 0 });
    }
  } catch (e) { Logger.log('The alarm could not be sent.'); }
}

/** A run has worked since the trouble was told: one mail that it is over. */
function fine_(told) {
  try {
    if (mail_('Zenrad: the TeleCRM update runs again', 'The trouble told on ' + when_(told.since) + ' is over: an update has worked since. There is nothing to do.')) {
      PropertiesService.getScriptProperties().deleteProperty('ALERTED');
    }
  } catch (e) { Logger.log('The all-clear could not be sent.'); }
}

/** Whether the mail went out. The address is only in the Script Properties. */
function mail_(subject, text) {
  var to = PropertiesService.getScriptProperties().getProperty('ALERT_TO');
  if (!to) { Logger.log('No mail: the Script Property ALERT_TO is not set.'); return false; }
  MailApp.sendEmail({ to: to.trim(), subject: subject, body: text, name: 'Zenrad' });
  return true;
}

/** Run once by hand: asks for the permission to send mail, and sends a test. */
function testAlert() {
  if (!mail_('Zenrad: test of the alarm', 'This is only a test. A mail like this comes when the update from TeleCRM stops. There is nothing to do.'))
    throw new Error('Please add the Script Property ALERT_TO first (Project Settings > Script Properties).');
  Logger.log('Test mail sent.');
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
