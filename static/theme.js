// Runs in <head> before the page paints, so the chosen theme never flashes.
(function () {
  var saved = null;
  try { saved = localStorage.getItem('smartdocs-theme'); } catch (e) { /* storage blocked */ }
  var dark = saved ? saved === 'dark' : window.matchMedia('(prefers-color-scheme: dark)').matches;
  document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light');
})();
