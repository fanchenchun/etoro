/**
 * eToro Portfolio Daily Tracker - Google Apps Script 外部準時排程觸發器
 *
 * 用途：
 * 徹底解決 GitHub Actions 內建 schedule (cron) 動輒延遲 6~16 小時或漏跑的問題。
 * 透過 Google Apps Script 雲端定時器，在每個美股交易日隔天 (台灣時間週二至週六)
 * 早上 11:00 ~ 12:00 之間，直接呼叫 GitHub REST API 觸發 workflow_dispatch。
 *
 * 雙重觸發與防重複保證：
 * - 主力排程：每日 11:15 (±15 分鐘，即 11:00 ~ 11:30) 觸發一次
 * - 備援排程：每日 11:45 (±15 分鐘，即 11:30 ~ 12:00) 觸發一次
 * - 觸發時帶入 force_notify: "false"、ignore_market_hours: "false"，
 *   若主力已成功執行並寄出通知信，備援會由 src/main.py 自動偵測並安全跳過，絕不重複寄信。
 *
 * 初次設定步驟：
 * 1. 前往 https://script.google.com/ 建立新專案，將此檔案完整貼上並儲存。
 * 2. 左側「專案設定 (齒輪圖示)」→「指令碼屬性」→ 新增屬性：
 *      屬性：GITHUB_TOKEN
 *      值：你的 GitHub Fine-grained Personal Access Token (僅需此 Repo 的 Actions: Read and write 權限)
 * 3. 在上方函式下拉選單選擇 `setupDailyTriggers`，按「執行」並完成 Google 授權。
 * 4. 可選：選擇 `testTriggerNow` 按「執行」，確認日誌顯示「HTTP 204 觸發成功」。
 */

const CONFIG = {
  OWNER: 'fanchenchun',
  REPO: 'etoro',
  WORKFLOW_FILE: 'daily_tracker.yml',
  BRANCH: 'main',
  TIMEZONE: 'Asia/Taipei',
  // ISO-8601 星期代碼：1=週一, 2=週二, 3=週三, 4=週四, 5=週五, 6=週六, 7=週日
  // 僅在台灣時間週二至週六執行 (對應美股週一至週五交易日隔日)
  ALLOWED_WEEKDAYS: [2, 3, 4, 5, 6],
  // 失敗告警信箱 (留空則自動寄給此 Apps Script 的擁有者信箱)
  ALERT_EMAIL: ''
};

/**
 * 排程主函式 (由 Google Apps Script 時間驅動觸發器自動呼叫)
 */
function triggerDailyTracker() {
  const now = new Date();
  const isoWeekday = Number(Utilities.formatDate(now, CONFIG.TIMEZONE, 'u'));
  const twTimeStr = Utilities.formatDate(now, CONFIG.TIMEZONE, 'yyyy-MM-dd HH:mm:ss');

  if (CONFIG.ALLOWED_WEEKDAYS.indexOf(isoWeekday) === -1) {
    Logger.log(`[跳過] 目前台灣時間 ${twTimeStr} (星期代碼 ${isoWeekday}) 非週二至週六，不觸發排程。`);
    return;
  }

  Logger.log(`[開始] 台灣時間 ${twTimeStr}，準備呼叫 GitHub Actions workflow_dispatch...`);
  dispatchWorkflow({
    force_notify: 'false',
    ignore_market_hours: 'false'
  });
}

/**
 * 手動驗證函式：立即測試 GitHub API 連線與權限
 * (帶入 force_notify: "false"，若今日已寄信不會重複發信)
 */
function testTriggerNow() {
  const twTimeStr = Utilities.formatDate(new Date(), CONFIG.TIMEZONE, 'yyyy-MM-dd HH:mm:ss');
  Logger.log(`[手動測試] 台灣時間 ${twTimeStr}，正在測試觸發 GitHub Actions...`);
  dispatchWorkflow({
    force_notify: 'false',
    ignore_market_hours: 'false'
  });
}

/**
 * 一鍵安裝每日 11:00 ~ 12:00 (台灣時間) 雙重觸發器
 * - 主力：11:15 (±15 分鐘，實際落於 11:00 ~ 11:30)
 * - 備援：11:45 (±15 分鐘，實際落於 11:30 ~ 12:00)
 * 可重複執行，會自動清除舊觸發器避免重複建立。
 */
function setupDailyTriggers() {
  removeAllTriggers();

  ScriptApp.newTrigger('triggerDailyTracker')
    .timeBased()
    .inTimezone(CONFIG.TIMEZONE)
    .everyDays(1)
    .atHour(11)
    .nearMinute(15)
    .create();

  ScriptApp.newTrigger('triggerDailyTracker')
    .timeBased()
    .inTimezone(CONFIG.TIMEZONE)
    .everyDays(1)
    .atHour(11)
    .nearMinute(45)
    .create();

  Logger.log('✅ 已成功建立每日台灣時間 11:00~11:30 (主力) 與 11:30~12:00 (備援) 觸發器！');
  Logger.log('ℹ️ 觸發器每日會檢查星期，僅在週二至週六實際呼叫 GitHub Actions。');
}

/**
 * 清除此腳本建立的所有 triggerDailyTracker 觸發器
 */
function removeAllTriggers() {
  const triggers = ScriptApp.getProjectTriggers();
  let removed = 0;
  triggers.forEach(function (trigger) {
    if (trigger.getHandlerFunction() === 'triggerDailyTracker') {
      ScriptApp.deleteTrigger(trigger);
      removed += 1;
    }
  });
  Logger.log(`已清理舊觸發器數量：${removed}`);
}

/**
 * 呼叫 GitHub REST API 觸發 workflow_dispatch (含一次自動重試與失敗告警)
 * @param {Object} inputs - 傳入 workflow_dispatch 的字串鍵值對
 */
function dispatchWorkflow(inputs) {
  const token = PropertiesService.getScriptProperties().getProperty('GITHUB_TOKEN');
  if (!token) {
    const errMsg = '找不到指令碼屬性 GITHUB_TOKEN！請至「專案設定 → 指令碼屬性」新增 GITHUB_TOKEN。';
    Logger.log('❌ ' + errMsg);
    sendAlertEmail('eToro 排程觸發設定缺失', errMsg);
    throw new Error(errMsg);
  }

  const url = `https://api.github.com/repos/${CONFIG.OWNER}/${CONFIG.REPO}/actions/workflows/${CONFIG.WORKFLOW_FILE}/dispatches`;
  const payload = {
    ref: CONFIG.BRANCH,
    inputs: inputs
  };

  const options = {
    method: 'post',
    contentType: 'application/json',
    headers: {
      Authorization: 'Bearer ' + token.trim(),
      Accept: 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28',
      'User-Agent': 'eToro-Tracker-GAS-Scheduler'
    },
    payload: JSON.stringify(payload),
    muteHttpExceptions: true
  };

  const maxAttempts = 2;
  let lastStatus = 0;
  let lastBody = '';

  for (let attempt = 1; attempt <= maxAttempts; attempt++) {
    try {
      const response = UrlFetchApp.fetch(url, options);
      lastStatus = response.getResponseCode();
      lastBody = response.getContentText();

      if (lastStatus === 204) {
        Logger.log(`✅ GitHub Actions 觸發成功 (HTTP 204，第 ${attempt} 次嘗試)！`);
        return;
      }

      Logger.log(`⚠️ 第 ${attempt} 次嘗試失敗 (HTTP ${lastStatus})：${lastBody}`);
    } catch (e) {
      lastStatus = -1;
      lastBody = String(e);
      Logger.log(`⚠️ 第 ${attempt} 次嘗試發生例外：${lastBody}`);
    }

    if (attempt < maxAttempts) {
      Utilities.sleep(10000);
    }
  }

  const failSummary =
    `無法觸發 GitHub Actions Workflow (${CONFIG.OWNER}/${CONFIG.REPO}/${CONFIG.WORKFLOW_FILE})。\n` +
    `HTTP 狀態碼：${lastStatus}\n` +
    `回應內容：${lastBody}\n\n` +
    `常見原因：GITHUB_TOKEN 已過期或權限不足 (需具備 Actions: Read and write)。`;
  Logger.log('❌ ' + failSummary);
  sendAlertEmail('⚠️ eToro 每日排程觸發失敗告警', failSummary);
  throw new Error(failSummary);
}

/**
 * 當外部排程觸發失敗 (例如 PAT 過期) 時寄送告警信
 */
function sendAlertEmail(subject, body) {
  try {
    const recipient = CONFIG.ALERT_EMAIL || Session.getEffectiveUser().getEmail();
    if (recipient) {
      MailApp.sendEmail(recipient, subject, body);
      Logger.log(`已發送告警信至：${recipient}`);
    }
  } catch (e) {
    Logger.log(`無法寄送告警信：${e}`);
  }
}
