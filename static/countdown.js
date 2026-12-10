// 倒计时以服务端保存的截止时间（毫秒时间戳）为准，页面每秒钟刷新显示。
// 任何本地时钟偏差只影响显示；到期关闭与结算全部由服务端按截止时间执行。
const tickers = document.querySelectorAll("[data-countdown]");
let reloadQueued = false;

function formatRemaining(ms) {
  const total = Math.max(0, Math.floor(ms / 1000));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const seconds = total % 60;
  const pad = value => String(value).padStart(2, "0");
  return hours > 0 ? `${hours} 小时 ${pad(minutes)} 分` : `${pad(minutes)}:${pad(seconds)}`;
}

function tick() {
  const now = Date.now();
  for (const element of tickers) {
    const deadline = Number(element.dataset.countdown);
    if (!Number.isFinite(deadline)) continue;
    const remaining = deadline - now;
    if (remaining > 0) {
      element.textContent = `剩余 ${formatRemaining(remaining)}`;
    } else {
      element.textContent = "已到期";
      if (!reloadQueued) {
        reloadQueued = true;
        // 刷新一次页面：请求会触发服务端按截止时间结算，并更新状态与排名。
        window.setTimeout(() => location.reload(), 800);
      }
    }
  }
}

tick();
setInterval(tick, 1000);
