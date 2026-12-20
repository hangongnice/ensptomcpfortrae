/* Blocking first-paint theme bootstrap: defaults to sunny bright mode, prevents flash on night mode. */
(function () {
  var palette = { sunny: '#f4f4f4', night: '#141414' };
  var id = 'sunny';
  try {
    var saved = localStorage.getItem('ensp.theme');
    if (saved && Object.prototype.hasOwnProperty.call(palette, saved)) id = saved;
  } catch (_) {}
  document.documentElement.dataset.theme = id;
  document.documentElement.style.colorScheme = id === 'night' ? 'dark' : 'light';
  document.documentElement.style.backgroundColor = palette[id];
})();
