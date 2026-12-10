const scorePanel = document.querySelector("[data-score-source]");
const statusText = document.querySelector("[data-score-status]");
const metrics = document.querySelectorAll("[data-score-metric]");
let inFlight = false;
let lastMarkup = null;

function showStatus(message) {
  if (statusText.textContent !== message) statusText.textContent = message;
}

async function refreshScores() {
  if (document.hidden || inFlight) return;
  inFlight = true;
  const controller = new AbortController();
  const deadline = setTimeout(() => controller.abort(), 5000);
  try {
    const response = await fetch(scorePanel.dataset.scoreSource, {
      cache: "no-store",
      credentials: "same-origin",
      signal: controller.signal,
    });
    if (!response.ok) throw new Error("scoreboard unavailable");
    const markup = await response.text();
    if (markup !== lastMarkup) {
      const page = new DOMParser().parseFromString(markup, "text/html");
      const incoming = page.querySelector("[data-score-content]");
      if (!incoming) throw new Error("missing scores");
      scorePanel.querySelector("[data-score-content]").replaceWith(incoming);
      for (const metric of metrics) {
        metric.textContent = incoming.dataset[metric.dataset.scoreMetric];
      }
      lastMarkup = markup;
    }
    showStatus("每秒更新");
  } catch {
    showStatus("连接中断，等待重试");
  } finally {
    clearTimeout(deadline);
    inFlight = false;
  }
}
setInterval(refreshScores, 1000);
document.addEventListener("visibilitychange", refreshScores);
window.addEventListener("pageshow", refreshScores);
