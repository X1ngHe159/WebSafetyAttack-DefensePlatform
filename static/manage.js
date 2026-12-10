const confirmText = {
  "close-instance": "关闭这个实例？关闭后将停止接收提交，并保留历史得分。",
  "delete-instance": "删除这个实例？该实例的提交、扣分、结算和业务数据都会被永久删除，无法恢复。",
  "clear-archived": "清空全部历史实例？所有已归档实例的记录会被永久删除，无法恢复。"
};

for (const [className, message] of Object.entries(confirmText)) {
  for (const button of document.querySelectorAll("." + className)) {
    button.addEventListener("click", (event) => {
      if (!window.confirm(message)) {
        event.preventDefault();
      }
    });
  }
}
