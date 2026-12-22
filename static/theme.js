// Runs in <head> before the page paints, so the chosen theme never flashes.
(function () {
  var root = document.documentElement;
  var saved = null;
  try { saved = localStorage.getItem('smartdocs-theme'); } catch (e) { /* storage blocked */ }
  // Paper (light) is the default look; a saved choice always wins.
  root.setAttribute('data-theme', saved === 'dark' ? 'dark' : 'light');
  // "js" lets the stylesheet hide content that the effects script will animate in.
  // If that script never loads, drop the class so nothing stays hidden.
  root.classList.add('js');
  setTimeout(function () { if (!window.__smartdocsFx) root.classList.remove('js'); }, 3000);
})();
