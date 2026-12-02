// Loaded as a classic, blocking script in <head> so the remote's theme override is on <html>
// before the first paint (web-ui.md 7: no flash). No data-theme: follow the system.
(function () {
  try {
    var theme = window.localStorage.getItem("cp.theme");
    if (theme === "light" || theme === "dark") {
      document.documentElement.dataset.theme = theme;
    }
  } catch (e) {
    // storage blocked (private mode, policy): follow the system
  }
})();
