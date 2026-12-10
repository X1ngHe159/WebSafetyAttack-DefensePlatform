const copyButton = document.querySelector("[data-copy-flag]");
if (copyButton) {
  copyButton.addEventListener("click", async () => {
    const code = document.getElementById("case-flag");
    const status = document.querySelector(".copy-status");
    try {
      await navigator.clipboard.writeText(code.textContent);
      status.textContent = "Flag 已复制。";
    } catch {
      const range = document.createRange();
      range.selectNodeContents(code);
      const selection = window.getSelection();
      selection.removeAllRanges();
      selection.addRange(range);
      status.textContent = "已选中 Flag。请使用浏览器的复制功能。";
    }
  });
}
