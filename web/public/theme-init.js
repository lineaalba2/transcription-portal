(function () {
  try {
    var mode = localStorage.getItem("mode-watcher-mode");
    var resolved =
      mode === "dark"
        ? "dark"
        : mode === "system"
          ? window.matchMedia && window.matchMedia("(prefers-color-scheme: light)").matches
            ? "light"
            : "dark"
          : "light";
    var root = document.documentElement;
    if (resolved === "dark") {
      root.classList.add("dark");
      root.style.colorScheme = "dark";
    } else {
      root.classList.remove("dark");
      root.style.colorScheme = "light";
    }
  } catch (_e) {
    /* ignore storage errors */
  }
})();
