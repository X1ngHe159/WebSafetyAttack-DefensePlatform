(() => {
  const input = document.getElementById("market-query");
  const panel = document.getElementById("search-history");
  if (!input || !panel) {
    return;
  }
  const open = () => {
    panel.hidden = false;
    input.setAttribute("aria-expanded", "true");
  };
  const close = () => {
    panel.hidden = true;
    input.setAttribute("aria-expanded", "false");
  };
  input.addEventListener("focus", open);
  input.addEventListener("click", open);
  panel.addEventListener("mousedown", (event) => event.preventDefault());
  document.addEventListener("click", (event) => {
    if (!panel.contains(event.target) && event.target !== input) {
      close();
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") {
      close();
    }
  });
})();
