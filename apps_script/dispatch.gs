/**
 * market-tracker 실행용 Google Apps Script (평일만 실행, 휴장일 건너뜀)
 * 1) 프로젝트 설정 → 스크립트 속성에 GH_TOKEN 추가(GitHub fine-grained 토큰: market-tracker 저장소 Actions Read/Write)
 * 2) 아래 setupTriggers() 를 한 번 실행하면 트리거 2개가 생깁니다.
 *    - runPremarket : 매일 06시대(Apps Script 특성상 06:00±15분) → mode=premarket
 *    - runTrack     : 매일 08시대 45분 무렵 → 장 초반 추적(기존 트리거가 있으면 중복되지 않게 기존 것을 지우세요)
 * 시각 트리거는 분 단위가 정확하지 않으므로 06:00 근처로 잡고, 장전 리포트(06:40)는 파일이 없으면 기존 방식으로 대체합니다.
 */
const OWNER = 'dhlee13147-lang';
const REPO = 'market-tracker';
const WORKFLOW = 'track.yml';
const HOLIDAYS = ['2026-12-25', '2026-12-31', '2027-01-01', '2027-02-08', '2027-02-09', '2027-03-01', '2027-05-03',
  '2027-05-05', '2027-05-13', '2027-07-19', '2027-08-16', '2027-09-14', '2027-09-15', '2027-09-16', '2027-10-04',
  '2027-10-11', '2027-12-27', '2027-12-31'];

function isTradingDay_() {
  const d = new Date();
  const day = Number(Utilities.formatDate(d, 'Asia/Seoul', 'u'));   // 1=월 … 7=일
  const ymd = Utilities.formatDate(d, 'Asia/Seoul', 'yyyy-MM-dd');
  return day <= 5 && HOLIDAYS.indexOf(ymd) < 0;
}

function dispatch_(inputs) {
  const token = PropertiesService.getScriptProperties().getProperty('GH_TOKEN');
  const url = `https://api.github.com/repos/${OWNER}/${REPO}/actions/workflows/${WORKFLOW}/dispatches`;
  const res = UrlFetchApp.fetch(url, {
    method: 'post', contentType: 'application/json', muteHttpExceptions: true,
    headers: {Authorization: 'Bearer ' + token, Accept: 'application/vnd.github+json'},
    payload: JSON.stringify({ref: 'main', inputs: inputs || {}})
  });
  Logger.log(res.getResponseCode() + ' ' + res.getContentText());   // 204면 성공
}

function runPremarket() { if (isTradingDay_()) dispatch_({mode: 'premarket'}); }
function runTrack() { if (isTradingDay_()) dispatch_({}); }

function setupTriggers() {
  ScriptApp.getProjectTriggers()
    .filter(t => ['runPremarket', 'runTrack'].indexOf(t.getHandlerFunction()) >= 0)
    .forEach(t => ScriptApp.deleteTrigger(t));
  ScriptApp.newTrigger('runPremarket').timeBased().atHour(6).nearMinute(0).everyDays(1).inTimezone('Asia/Seoul').create();
  ScriptApp.newTrigger('runTrack').timeBased().atHour(8).nearMinute(45).everyDays(1).inTimezone('Asia/Seoul').create();
}
