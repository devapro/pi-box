(function () {
  var root = document.documentElement;
  var desc = document.querySelector('meta[name=description]');
  var T = {
    en: { title: document.title, desc: desc.content, copy: 'Copy', done: 'Copied', fail: 'Copy it manually' },
    ru: { title: 'pi-box: голосовой помощник на Raspberry Pi 4',
      desc: 'Голосовой помощник на Raspberry Pi 4: слово активации или кнопка, Hermes Agent, OpenAI, OpenRouter или голос Яндекса, радио, камера и умный дом Tuya.',
      copy: 'Копировать', done: 'Скопировано', fail: 'Скопируйте вручную' }
  };

  function apply(lang) {
    root.lang = lang;
    document.title = T[lang].title;
    desc.content = T[lang].desc;
    document.querySelectorAll('.lang a').forEach(function (a) {
      if (a.hreflang === lang) a.setAttribute('aria-current', 'true'); else a.removeAttribute('aria-current');
    });
  }

  document.querySelectorAll('.lang a').forEach(function (a) {
    a.addEventListener('click', function (e) {
      e.preventDefault();
      apply(a.hreflang);
      try { localStorage.setItem('pibox-lang', a.hreflang); } catch (err) { /* storage is off */ }
      history.replaceState(null, '', '#' + a.hreflang);
    });
  });

  window.addEventListener('hashchange', function () {
    var m = location.hash.match(/^#(en|ru)(-|$)/);
    if (m && m[1] !== root.lang) {
      apply(m[1]);
      var el = document.getElementById(location.hash.slice(1));
      if (el) el.scrollIntoView();
    }
  });

  document.querySelectorAll('.cmd').forEach(function (box) {
    var t = T[box.closest('[data-l]').dataset.l], b = document.createElement('button'), timer;
    b.type = 'button';
    b.className = 'copy';
    b.textContent = t.copy;
    b.setAttribute('aria-live', 'polite');
    function show(s) {
      b.textContent = s;
      clearTimeout(timer);
      timer = setTimeout(function () { b.textContent = t.copy; }, 2000);
    }
    b.addEventListener('click', function () {
      if (!navigator.clipboard) return show(t.fail);
      navigator.clipboard.writeText(box.querySelector('code').textContent)
        .then(function () { show(t.done); }, function () { show(t.fail); });
    });
    box.appendChild(b);
  });

  apply(root.lang);
})();
