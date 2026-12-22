// SmartDocs motion: the 3D paper stack, the scroll-driven pipeline, reveals, tilt, counters, the stamp.
// Purely decorative. Nothing here is needed to use the app, and it all switches off
// when the visitor has asked their system to reduce motion.
(function () {
  'use strict';

  var root = document.documentElement;
  window.__smartdocsFx = true;  // tells theme.js the effects loaded, so hidden-until-revealed content will appear
  var reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  var fine = window.matchMedia('(hover: hover) and (pointer: fine)').matches;
  function all(selector, scope) { return Array.prototype.slice.call((scope || document).querySelectorAll(selector)); }
  function clamp(value, low, high) { return Math.min(high, Math.max(low, value)); }

  // ---- scroll position as CSS variables ------------------------------------
  var pipeline = document.querySelector('[data-pipeline]');
  var hero = document.querySelector('[data-hero]');
  var ticking = false;
  function onScroll() {
    ticking = false;
    var max = root.scrollHeight - window.innerHeight;
    root.style.setProperty('--scroll', max > 0 ? (window.scrollY / max).toFixed(4) : '0');
    root.style.setProperty('--scroll-px', String(Math.round(window.scrollY)));
    // how far the hero has been scrolled away: drives the paper stack fanning apart
    if (hero && !reduce) hero.style.setProperty('--hero', clamp(window.scrollY / (window.innerHeight * 0.8), 0, 1).toFixed(3));
    if (pipeline && !reduce) {
      var box = pipeline.getBoundingClientRect();
      var travel = box.height - window.innerHeight;
      var p = travel > 0 ? clamp(-box.top / travel, 0, 1) : 0;
      pipeline.style.setProperty('--p', p.toFixed(4));
      pipeline.dataset.step = String(Math.min(3, Math.floor(p * 4)));
    }
  }
  window.addEventListener('scroll', function () {
    if (!ticking) { ticking = true; requestAnimationFrame(onScroll); }
  }, { passive: true });
  window.addEventListener('resize', onScroll);
  onScroll();

  // ---- number counters -------------------------------------------------------
  function countUp(node) {
    var text = node.textContent.trim();
    var match = text.match(/^([^\d-]*)(-?[\d,]*\.?\d+)(.*)$/);
    if (!match || reduce) return;
    var target = parseFloat(match[2].replace(/,/g, ''));
    var decimals = (match[2].split('.')[1] || '').length;
    var commas = match[2].indexOf(',') !== -1 || target >= 1000;
    var start = performance.now();
    var duration = 1100 + Math.min(900, target * 4);
    function frame(now) {
      var t = clamp((now - start) / duration, 0, 1);
      var eased = 1 - Math.pow(1 - t, 4);
      var value = (target * eased).toFixed(decimals);
      if (commas) value = Number(value).toLocaleString('en-US', { minimumFractionDigits: decimals, maximumFractionDigits: decimals });
      node.textContent = match[1] + value + match[3];
      if (t < 1) requestAnimationFrame(frame); else node.textContent = text;
    }
    requestAnimationFrame(frame);
  }

  // ---- reveal on scroll --------------------------------------------------------
  // The same list as the reveal rule in fx.css.
  var targets = all('.pagehead, .card, .tabs, .section-title, .notice, .verdict, .fx-section > h2, .fx-section > p.sub, .numbers > div, .fx-cta, .marquee, .feature');
  targets.forEach(function (node) {
    var siblings = node.parentElement ? all(':scope > *', node.parentElement).filter(function (el) { return targets.indexOf(el) !== -1; }) : [node];
    node.style.setProperty('--delay', Math.min(siblings.indexOf(node), 6) * 70 + 'ms');
  });
  function reveal(node) {
    node.classList.add('in');
    setTimeout(function () { node.classList.add('done'); node.style.setProperty('--delay', '0ms'); }, 1400);
    all('.stat .value, .n', node).forEach(function (value) {
      if (!value.dataset.counted) { value.dataset.counted = '1'; countUp(value); }
    });
  }
  if ('IntersectionObserver' in window && !reduce) {
    var observer = new IntersectionObserver(function (entries) {
      entries.forEach(function (entry) {
        if (entry.isIntersecting) { reveal(entry.target); observer.unobserve(entry.target); }
      });
    }, { threshold: 0.12, rootMargin: '0px 0px -6% 0px' });
    targets.forEach(function (node) { observer.observe(node); });
    // Belt and braces: observers can stall (background tabs, odd browsers), and content must never
    // stay hidden. Reveal anything already on screen shortly after load and again on every scroll.
    var sweep = function () {
      targets.forEach(function (node) {
        if (!node.classList.contains('in') && node.getBoundingClientRect().top < window.innerHeight * 0.96) reveal(node);
      });
    };
    setTimeout(sweep, 500);
    window.addEventListener('scroll', sweep, { passive: true });
    document.addEventListener('visibilitychange', sweep);
  } else {
    targets.forEach(function (node) { node.classList.add('in', 'done'); });
  }

  // stagger the fields in the review workspace and the words of the hero headline
  all('.field-row').forEach(function (row, i) { row.style.setProperty('--i', String(i)); });
  all('.fx-hero h1 .w').forEach(function (word, i) { word.style.setProperty('--i', String(i)); });
  all('[data-n]').forEach(function (node) { node.style.setProperty('--n', node.dataset.n); });

  // ---- spotlight and 3D tilt on cards -------------------------------------------
  if (fine && !reduce) {
    all('.card').forEach(function (card) {
      var tilts = card.matches('.stat');
      card.addEventListener('pointermove', function (event) {
        var box = card.getBoundingClientRect();
        var x = (event.clientX - box.left) / box.width;
        var y = (event.clientY - box.top) / box.height;
        card.style.setProperty('--mx', (x * 100).toFixed(1) + '%');
        card.style.setProperty('--my', (y * 100).toFixed(1) + '%');
        if (tilts) {
          card.style.setProperty('--ry', ((x - 0.5) * 7).toFixed(2) + 'deg');
          card.style.setProperty('--rx', ((0.5 - y) * 7).toFixed(2) + 'deg');
        }
      });
      card.addEventListener('pointerleave', function () {
        card.style.setProperty('--rx', '0deg');
        card.style.setProperty('--ry', '0deg');
      });
    });

    // buttons that lean toward the pointer
    all('[data-magnetic]').forEach(function (button) {
      button.addEventListener('pointermove', function (event) {
        var box = button.getBoundingClientRect();
        button.style.setProperty('--tx', ((event.clientX - box.left - box.width / 2) * 0.25).toFixed(1) + 'px');
        button.style.setProperty('--ty', ((event.clientY - box.top - box.height / 2) * 0.35).toFixed(1) + 'px');
      });
      button.addEventListener('pointerleave', function () {
        button.style.setProperty('--tx', '0px');
        button.style.setProperty('--ty', '0px');
      });
    });

    // the hero document stack follows the pointer
    var stack = document.querySelector('.fx-hero .doc-stack');
    if (stack) {
      window.addEventListener('pointermove', function (event) {
        stack.style.setProperty('--tilt-y', ((event.clientX / window.innerWidth - 0.5) * 22).toFixed(2) + 'deg');
        stack.style.setProperty('--tilt-x', ((0.5 - event.clientY / window.innerHeight) * 14).toFixed(2) + 'deg');
      }, { passive: true });
    }
  }

  // ---- full-screen scanner while an upload is being read -------------------------------
  all('form.upload-form').forEach(function (form) {
    form.addEventListener('submit', function () { document.body.classList.add('working-page'); });
  });
  window.addEventListener('pageshow', function () { document.body.classList.remove('working-page'); });

  // ---- an ink stamp for decisions --------------------------------------------------------
  var verdict = all('.toast').map(function (toast) {
    var text = toast.textContent;
    if (/^\s*Approved\./.test(text)) return ['Approved', false];
    if (/^\s*Rejected\./.test(text)) return ['Rejected', true];
    if (/^\s*Auto-accepted:/.test(text)) return ['Auto-accepted', false];
    return null;
  }).filter(Boolean)[0];
  if (verdict && !reduce) {
    var layer = document.createElement('div');
    layer.className = 'fx-stamp';
    var mark = document.createElement('div');
    mark.className = 'stamp' + (verdict[1] ? ' rejected' : '');
    mark.textContent = verdict[0];
    layer.appendChild(mark);
    document.body.appendChild(layer);
    setTimeout(function () { layer.remove(); }, 1800);
  }
})();
