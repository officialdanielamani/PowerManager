/* Tab "Meter Info" of the Info page (templates/meters/_infolog_tab.html): filter, sort, multiple select, download, delete.
   The rows are in the page; everything happens in the browser, like the Sessions tab. */
(function () {
  var table = document.getElementById('ilTable');
  if (!table) return;
  var $ = function (id) { return document.getElementById(id); };
  var tbody = table.tBodies[0], rows = Array.prototype.slice.call(tbody.querySelectorAll('tr.pm-ilrow'));
  var heads = Array.prototype.slice.call(table.querySelectorAll('th.pm-ilsort')), sortKey = '', sortDir = 0;
  var tz = window.PM_TZ_OFFSET_S || 0;
  function epoch(v) { return v ? Date.parse(v + ':00Z') / 1000 - tz : null; }
  function num(v) { return v === '' || v == null ? null : +v; }

  function apply() {
    var src = $('ilSrc').value, ok = $('ilOk').value, rs = $('ilReset').value, f = epoch($('ilFrom').value), t = epoch($('ilTo').value),
        hmin = num($('ilHmin').value), hmax = num($('ilHmax').value), rmin = num($('ilRmin').value), rmax = num($('ilRmax').value), txt = $('ilText').value.trim().toLowerCase(), n = 0;
    rows.forEach(function (r) {
      var d = r.dataset, heap = d.hmin === '' ? null : +d.hmin / 1024, rssi = d.rssi === '' ? null : +d.rssi;
      var show = (src === '' || d.src === src) && (ok === '' || d.ok === ok) && (rs === '' || d.reset.indexOf(rs) >= 0) && (f === null || +d.ts >= f) && (t === null || +d.ts <= t) &&
        (hmin === null || (heap !== null && heap >= hmin)) && (hmax === null || (heap !== null && heap <= hmax)) &&
        (rmin === null || (rssi !== null && rssi >= rmin)) && (rmax === null || (rssi !== null && rssi <= rmax)) && (txt === '' || d.text.indexOf(txt) >= 0);
      r.classList.toggle('d-none', !show);
      var cb = r.querySelector('.pm-il'); if (cb && !show) cb.checked = false;
      if (show) n++;
    });
    $('ilCount').textContent = n + ' of ' + rows.length;
    refresh();
  }
  function shown() { return rows.filter(function (r) { return !r.classList.contains('d-none'); }); }
  function picked() { return shown().filter(function (r) { return r.querySelector('.pm-il').checked; }).map(function (r) { return +r.dataset.id; }); }
  function refresh() {
    var n = picked().length;
    $('ilSel').textContent = n;
    ['ilDlJson', 'ilDlCsv', 'ilDelete'].forEach(function (id) { $(id).disabled = !n; });
    $('ilDlAll').disabled = !shown().length;
  }
  function keyOf(r, key) {
    var v = r.dataset[key === 'up' ? 'up' : key];
    if (key === 'src' || key === 'fw' || key === 'reset') return v || '';
    return v === '' || v == null ? -Infinity : +v;
  }
  function sortRows() {
    var list = rows.slice().sort(function (a, b) {
      if (!sortKey || !sortDir) return (+b.dataset.ts - +a.dataset.ts) || (+b.dataset.id - +a.dataset.id);
      var x = keyOf(a, sortKey), y = keyOf(b, sortKey), c = x < y ? -1 : x > y ? 1 : 0;
      return (c * sortDir) || (+b.dataset.ts - +a.dataset.ts);
    });
    list.forEach(function (r) { tbody.appendChild(r); });
    heads.forEach(function (h) {
      var on = h.dataset.key === sortKey && sortDir, old = h.querySelector('.pm-arrow');
      if (old) old.remove();
      if (on) h.insertAdjacentHTML('beforeend', '<span class="pm-arrow ms-1">' + (sortDir > 0 ? '▲' : '▼') + '</span>');
    });
  }
  heads.forEach(function (h) {
    h.style.cursor = 'pointer'; h.title = 'Click to sort: ascending, descending, default';
    h.addEventListener('click', function () {
      if (sortKey !== h.dataset.key) { sortKey = h.dataset.key; sortDir = 1; } else if (sortDir === 1) sortDir = -1; else { sortDir = 0; sortKey = ''; }
      sortRows();
    });
  });
  var bar = $('ilFilter');
  bar.addEventListener('input', apply); bar.addEventListener('change', apply);
  $('ilClear').addEventListener('click', function () { bar.querySelectorAll('input,select').forEach(function (e) { e.value = ''; }); apply(); });
  rows.forEach(function (r) { r.querySelector('.pm-il').addEventListener('change', refresh); });
  $('ilAll').addEventListener('change', function (e) { shown().forEach(function (r) { r.querySelector('.pm-il').checked = e.target.checked; }); refresh(); });

  function download(ids, fmt) { window.location = table.dataset.url + '?fmt=' + fmt + (ids.length ? '&ids=' + ids.join(',') : ''); }
  $('ilDlJson').addEventListener('click', function () { download(picked(), 'json'); });
  $('ilDlCsv').addEventListener('click', function () { download(picked(), 'csv'); });
  $('ilDlAll').addEventListener('click', function () {
    var ids = shown().map(function (r) { return +r.dataset.id; });
    if (!ids.length) return;
    window.location = table.dataset.url + '?fmt=csv&ids=' + ids.join(',');   // (CSV for the table; the JSON of the selected rows has everything the meter sent)
  });
  $('ilDelete').addEventListener('click', function () {
    var ids = picked();
    if (!ids.length || !confirm('Delete ' + ids.length + ' saved Meter Info entr' + (ids.length === 1 ? 'y' : 'ies') + '? This cannot be undone.')) return;
    PM.post(table.dataset.del, {ids: ids}).then(function (r) {
      PM.toast(r.message || r.error, r.ok ? 'success' : 'danger');
      if (r.ok) setTimeout(function () { location.hash = 'infolog'; location.reload(); }, 600);
    });
  });
  tbody.addEventListener('click', function (e) {
    var b = e.target.closest('.pm-ildetail');
    if (!b) return;
    var body = $('ilModalBody');
    body.innerHTML = '<div class="text-center py-3"><span class="spinner-border"></span></div>';
    $('ilModalAt').textContent = '';
    bootstrap.Modal.getOrCreateInstance('#ilModal').show();
    fetch(table.dataset.one.replace(/\/0$/, '/' + b.dataset.id), {credentials: 'same-origin'}).then(function (x) { return x.json(); }).then(function (d) {
      $('ilModalAt').textContent = d.at_local || '';
      body.innerHTML = window.PM.infoTable ? window.PM.infoTable({info: d.info, at_local: d.at_local}) : '<pre class="small">' + PM.esc(JSON.stringify(d.info, null, 1)) + '</pre>';
    });
  });
  if (location.hash === '#infolog') {
    var t = $('infoLogTabBtn'); if (t && window.bootstrap) bootstrap.Tab.getOrCreateInstance(t).show();
  }
  sortRows(); apply();
})();
