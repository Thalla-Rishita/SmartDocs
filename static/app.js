// SmartDocs page behaviour. Everything here is an enhancement: every page also works without it.
(function () {
  'use strict';

  // ---- theme -------------------------------------------------------------
  function setTheme(theme) {
    document.documentElement.setAttribute('data-theme', theme);
    try { localStorage.setItem('smartdocs-theme', theme); } catch (e) { /* storage blocked */ }
    document.querySelectorAll('[data-set-theme]').forEach(function (button) {
      button.setAttribute('aria-pressed', String(button.dataset.setTheme === theme));
    });
  }
  // Where supported, the new theme spreads out in a circle from the control that was clicked.
  function switchTheme(theme, event) {
    var calm = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    if (!document.startViewTransition || calm || theme === document.documentElement.getAttribute('data-theme')) { setTheme(theme); return; }
    document.documentElement.style.setProperty('--vx', event.clientX + 'px');
    document.documentElement.style.setProperty('--vy', event.clientY + 'px');
    document.startViewTransition(function () { setTheme(theme); });
  }
  document.querySelectorAll('[data-toggle-theme]').forEach(function (button) {
    button.addEventListener('click', function (event) {
      switchTheme(document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark', event);
    });
  });
  document.querySelectorAll('[data-set-theme]').forEach(function (button) {
    button.addEventListener('click', function (event) { switchTheme(button.dataset.setTheme, event); });
  });
  setTheme(document.documentElement.getAttribute('data-theme') || 'light');

  // ---- toasts ------------------------------------------------------------
  document.querySelectorAll('.toast').forEach(function (toast) {
    function close() {
      toast.classList.add('leaving');
      setTimeout(function () { toast.remove(); }, 320);
    }
    var button = toast.querySelector('button');
    if (button) button.addEventListener('click', close);
    if (!toast.classList.contains('error')) setTimeout(close, 6000);
  });

  // ---- upload: drag and drop, chosen file name, busy state ----------------
  var dropzone = document.querySelector('[data-dropzone]');
  if (dropzone) {
    var input = dropzone.querySelector('input[type="file"]');
    var chosen = dropzone.querySelector('.chosen');
    var showFile = function () {
      var files = Array.prototype.slice.call(input.files || []);
      dropzone.classList.toggle('has-file', files.length > 0);
      if (!files.length) return;
      var size = files.reduce(function (sum, file) { return sum + file.size; }, 0);
      chosen.textContent = (files.length === 1 ? files[0].name : files.length + ' files selected') +
        ' · ' + (size / 1024 / 1024).toFixed(2) + ' MB';
    };
    input.addEventListener('change', showFile);
    ['dragenter', 'dragover'].forEach(function (name) {
      dropzone.addEventListener(name, function (event) { event.preventDefault(); dropzone.classList.add('over'); });
    });
    ['dragleave', 'drop'].forEach(function (name) {
      dropzone.addEventListener(name, function (event) { event.preventDefault(); dropzone.classList.remove('over'); });
    });
    dropzone.addEventListener('drop', function (event) {
      if (event.dataTransfer && event.dataTransfer.files.length) {
        input.files = event.dataTransfer.files;
        showFile();
      }
    });
    var form = dropzone.closest('form');
    form.addEventListener('submit', function () {
      form.classList.add('working');
      var submit = form.querySelector('button[type="submit"]');
      // Disable on the next tick so the button's own value is still submitted.
      setTimeout(function () { if (submit) submit.disabled = true; }, 0);
    });
  }

  // ---- documents: select all for bulk approve or reject --------------------
  var bulk = document.querySelector('[data-bulk]');
  if (bulk) {
    var all = bulk.querySelector('[data-check-all]');
    var boxes = Array.prototype.slice.call(bulk.querySelectorAll('input[name="ids"]'));
    all.addEventListener('change', function () {
      boxes.forEach(function (box) { box.checked = all.checked; });
    });
  }

  // ---- settings: live threshold read-out ---------------------------------
  document.querySelectorAll('input[type="range"][data-output]').forEach(function (range) {
    var output = document.getElementById(range.dataset.output);
    var show = function () { output.textContent = range.value + '%'; };
    range.addEventListener('input', show);
    show();
  });

  // ---- review workspace ---------------------------------------------------
  var workspace = document.querySelector('[data-review]');
  if (!workspace) return;

  // Document / text tabs
  var tabs = Array.prototype.slice.call(workspace.querySelectorAll('[data-pane-tab]'));
  function showPane(name) {
    tabs.forEach(function (tab) { tab.setAttribute('aria-selected', String(tab.dataset.paneTab === name)); });
    workspace.querySelectorAll('[data-pane]').forEach(function (pane) { pane.hidden = pane.dataset.pane !== name; });
  }
  tabs.forEach(function (tab) { tab.addEventListener('click', function () { showPane(tab.dataset.paneTab); }); });

  // If the preview picture cannot be loaded, fall back to the text.
  var picture = workspace.querySelector('[data-pane="document"] img');
  if (picture) picture.addEventListener('error', function () {
    showPane('text');
    var documentTab = workspace.querySelector('[data-pane-tab="document"]');
    if (documentTab) documentTab.hidden = true;
  });

  // Click a field to see where its value came from in the extracted text.
  var source = workspace.querySelector('.source');
  var original = source ? source.textContent : '';
  function highlight(value) {
    if (!source) return;
    source.textContent = original;
    value = (value || '').trim();
    if (value.length < 2) return;
    var index = original.toLowerCase().indexOf(value.toLowerCase());
    if (index === -1) return;
    source.textContent = '';
    source.appendChild(document.createTextNode(original.slice(0, index)));
    var mark = document.createElement('mark');
    mark.textContent = original.slice(index, index + value.length);
    source.appendChild(mark);
    source.appendChild(document.createTextNode(original.slice(index + value.length)));
    if (!workspace.querySelector('[data-pane="text"]').hidden) mark.scrollIntoView({ block: 'nearest' });
  }
  workspace.querySelectorAll('[data-field-input]').forEach(function (field) {
    field.addEventListener('focus', function () { highlight(field.value); });
    field.addEventListener('input', function () { highlight(field.value); });
  });
  workspace.querySelectorAll('[data-locate]').forEach(function (button) {
    button.addEventListener('click', function () {
      showPane('text');
      highlight(document.getElementById(button.dataset.locate).value);
    });
  });

  // Keyboard shortcuts, only when not typing in a field.
  document.addEventListener('keydown', function (event) {
    if (event.ctrlKey || event.metaKey || event.altKey) return;
    var tag = (event.target.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select') {
      if (event.key === 'Escape') event.target.blur();
      return;
    }
    var target = workspace.querySelector('[data-shortcut="' + event.key.toLowerCase() + '"]');
    if (target) { event.preventDefault(); target.click(); }
  });
})();
