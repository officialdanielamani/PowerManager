/* The Historical data card of a meter (templates/meters/_history_card.html): the Meter page and the Full View page use it.
   Options (range, series, channels, colours, hidden cards / table columns) can be saved in this browser: localStorage "pm-hist-<meter>". */
PM.historyCard = function (opt, taredFn) {
  var SRC_NAME = {raw: 'all readings', h: 'hourly summary', d: 'daily summary'};   // which stored data the graph uses (not the Raw / Tared view)
  var esc = PM.esc, toast = PM.toast;
  function fmt(v, d) { return v == null ? '–' : Number(v).toFixed(d); }
  function $(id) { return document.getElementById(id); }
  var full = !!opt.full, KEY = 'pm-hist-' + (opt.key || '0');
  var chColors = ['#0d6efd', '#fd7e14', '#198754', '#dc3545', '#6f42c1', '#20c997', '#d63384', '#6c757d', '#0dcaf0', '#ffc107', '#6610f2', '#795548', '#009688', '#e83e8c', '#17a2b8', '#343a40'];
  var colors = {w: '#0d6efd', a: '#fd7e14', v: '#198754', hz: '#d63384', pf: '#20c997', kwh: '#6f42c1'};
  var units = {w: 'W', a: 'A', v: 'V', hz: 'Hz', pf: 'PF', kwh: 'kWh'};
  var seriesName = {w: 'Power (W)', a: 'Current (A)', v: 'Voltage (V)', hz: 'Frequency (Hz)', pf: 'Power factor', kwh: 'Energy (kWh)', temp: 'Temperature (°C)', hum: 'Humidity (%RH)', wifi: 'Wi-Fi signal (dBm)', relaych: 'Relay (Channel)', relayaux: 'Relay (AUX)'};
  var UNIT_SEC = {day: 86400, hour: 3600, minute: 60, second: 1};
  var DEF_RANGES = [{on: true, n: 1, unit: 'hour'}, {on: true, n: 1, unit: 'day'}, {on: true, n: 7, unit: 'day'}, {on: true, n: 30, unit: 'day'}, {on: false, n: 1, unit: 'day'}];   // the five buttons of the gear
  var ranges = DEF_RANGES.map(function (r) { return Object.assign({}, r); });
  function rangeSecs(r) { return Math.max(10, Math.min(3650 * 86400, r.n * UNIT_SEC[r.unit])); }
  function rangeLabel(r) {
    if (r.unit === 'day' && r.n % 7 === 0) { var w = r.n / 7; return w + (w === 1 ? ' Week' : ' Weeks'); }
    var u = r.unit.charAt(0).toUpperCase() + r.unit.slice(1);
    return r.n + ' ' + u + (r.n === 1 ? '' : 's');
  }
  function presetIdx(k) { return /^p[0-4]$/.test(k || '') ? +k.charAt(1) : -1; }
  var DEF_SHORT = ['w', 'a', 'v'];   // the graph buttons of the Meter page (Full View: [Shortcut option])
  var tempColors = ['#dc3545', '#20c997', '#6610f2', '#fd7e14', '#0dcaf0', '#d63384', '#6c757d', '#198754'];
  var chPick = $('chPick'), cbs = chPick ? chPick.querySelectorAll('.ch-cb') : [], tmodes = chPick ? chPick.querySelectorAll('[name=chMode]') : [];
  var firstCh = cbs.length ? +cbs[0].value : 0;

  var state = {range: 'p1', series: 'w', from: '', to: '', chs: [firstCh], total: false, tmode: 'sel', over: [], rel: null, short: DEF_SHORT.slice()};   // over: overlay keys (Full View); rel: relay numbers shown (null = all); short: the Meter page's graph buttons
  var custom = {};   // saved with "Save Option": line colours {key: '#rrggbb'} and hidden cards / columns {key: true}
  custom.colors = {}; custom.hide = {};
  var chart = null, last = null;
  var lineInfo = [], statItems = [];   // what the colour pickers / the show-hide menu list (filled by every draw)
  var pick = {on: false, a: null, b: null}, curTimes = [], keepColorPanel = false;

  // ------------------------------------------------------------ saved options
  function readSaved() { try { return JSON.parse(localStorage.getItem(KEY) || 'null'); } catch (e) { return null; } }
  function validChs(list) {
    var ok = Array.prototype.map.call(cbs, function (c) { return +c.value; });
    if (!ok.length) return [0];
    var v = (list || []).filter(function (x) { return ok.indexOf(x) >= 0; });
    return v.length ? v : [ok[0]];
  }
  function applySaved(o) {
    if (!o || typeof o !== 'object') return;
    if (Array.isArray(o.ranges)) o.ranges.slice(0, 5).forEach(function (r, i) {
      if (r && typeof r === 'object' && UNIT_SEC[r.unit] && +r.n >= 1 && +r.n <= 99999) ranges[i] = {on: !!r.on, n: Math.floor(+r.n), unit: r.unit};
    });
    var oldMap = {'1h': 'p0', '1d': 'p1', '1w': 'p2', '1m': 'p3'};
    if (oldMap[o.range]) o.range = oldMap[o.range];
    if (o.range === 'all' || (presetIdx(o.range) >= 0 && ranges[presetIdx(o.range)].on)) state.range = o.range;
    if (o.series && document.querySelector('#seriesBtns [data-series="' + o.series + '"]')) state.series = o.series;   // (a relay series is checked again once the data is there)
    if (Array.isArray(o.chs)) state.chs = validChs(o.chs);
    setMode(['sel', 'both', 'only'].indexOf(o.tmode) >= 0 ? o.tmode : (o.total ? 'both' : 'sel'));
    state.rel = Array.isArray(o.rel) ? o.rel.filter(function (n) { return typeof n === 'number'; }).slice(0, 64) : null;
    if (Array.isArray(o.short)) { var sh = o.short.filter(function (k) { return typeof k === 'string'; }).slice(0, 20); if (sh.length) state.short = sh; }
    state.over = Array.isArray(o.over) ? o.over.filter(function (k) { return typeof k === 'string'; }).slice(0, 12) : [];
    custom.colors = (o.colors && typeof o.colors === 'object') ? o.colors : {};
    custom.hide = (o.hide && typeof o.hide === 'object') ? o.hide : {};
  }
  function syncUi() {   // the buttons show the state
    document.querySelectorAll('#rangeBtns .active').forEach(function (x) { x.classList.remove('active'); });
    syncRangeBtns();
    var rb = document.querySelector('#rangeBtns [data-range="' + state.range + '"]');
    if (rb) rb.classList.add('active');
    var cr = $('customRange');
    cr.classList.toggle('d-none', state.range !== 'custom'); cr.classList.toggle('d-flex', state.range === 'custom');
    document.querySelectorAll('#seriesBtns .active').forEach(function (x) { x.classList.remove('active'); });
    var sb = document.querySelector('#seriesBtns [data-series="' + state.series + '"]');
    if (sb) sb.classList.add('active');
    cbs.forEach(function (c) { c.checked = state.chs.indexOf(+c.value) >= 0; });
    Array.prototype.forEach.call(tmodes, function (r) { r.checked = r.value === state.tmode; });
    chLabel();
  }
  function syncRangeBtns() {   // the five buttons of the gear: label, shown or not
    document.querySelectorAll('#rangeBtns [data-range^="p"]').forEach(function (b) {
      var i = presetIdx(b.dataset.range);
      if (i < 0) return;
      b.textContent = rangeLabel(ranges[i]);
      b.classList.toggle('d-none', !ranges[i].on);
    });
    var pi = presetIdx(state.range);
    if (pi >= 0 && !ranges[pi].on) {   // the chosen button was switched off: the first one that is on (else All time)
      var f = ranges.findIndex(function (r) { return r.on; });
      state.range = f >= 0 ? 'p' + f : 'all';
    }
  }
  function renderRangeMenu() {
    var m = $('rangeMenu');
    if (!m) return;
    m.innerHTML = '<div class="small text-body-secondary px-1 pb-1">Duration past of (a button each; kept in this browser at once, [Reset Option] brings back the default)</div>' + ranges.map(function (r, i) {
      return '<div class="d-flex align-items-center gap-1 mb-1"><input type="checkbox" class="form-check-input mt-0" data-ri="' + i + '" data-f="on"' + (r.on ? ' checked' : '') + '>' +
        '<input type="number" min="1" max="99999" class="form-control form-control-sm" style="width:80px" data-ri="' + i + '" data-f="n" value="' + r.n + '">' +
        '<select class="form-select form-select-sm w-auto" data-ri="' + i + '" data-f="unit">' + ['day', 'hour', 'minute', 'second'].map(function (u) {
          return '<option value="' + u + '"' + (r.unit === u ? ' selected' : '') + '>' + u + 's</option>'; }).join('') + '</select></div>';
    }).join('');
  }
  function keepRanges() {
    try { var sv = readSaved() || {}; sv.ranges = ranges; localStorage.setItem(KEY, JSON.stringify(sv)); } catch (e) {}
  }
  function setMode(m) {   // channel selection: 'sel' = the selected channels, 'both' = them + their total, 'only' = just the total
    state.tmode = tmodes.length ? m : 'sel';
    state.total = state.tmode !== 'sel';
  }
  function chLabel() {
    if (!chPick) return;
    var names = Array.prototype.filter.call(cbs, function (c) { return c.checked; }).map(function (c) { return c.parentNode.textContent.trim(); });
    $('chPickBtn').textContent = (state.tmode === 'only' ? 'Total of ' : '') + (names.length > 2 ? names.length + ' channels' : names.join(', ')) + (state.tmode === 'both' ? ' + total' : '');
  }
  function saveOptions() {
    try {
      localStorage.setItem(KEY, JSON.stringify({range: state.range === 'custom' ? 'p1' : state.range, ranges: ranges, series: state.series, chs: state.chs, total: state.total, tmode: state.tmode, over: full ? state.over : [], rel: state.rel, short: state.short,
                                                colors: custom.colors, hide: custom.hide}));
      toast('Options saved in this browser: they are used the next time this meter\'s Historical data opens.', 'success');
    } catch (e) { toast('This browser does not allow saving (private mode?).', 'danger'); }
  }
  function resetOptions() {
    try { localStorage.removeItem(KEY); } catch (e) {}
    state = {range: 'p1', series: 'w', from: '', to: '', chs: [firstCh], total: false, tmode: 'sel', over: [], rel: null, short: DEF_SHORT.slice()};
    ranges = DEF_RANGES.map(function (r) { return Object.assign({}, r); }); renderRangeMenu();
    custom.colors = {}; custom.hide = {};
    resetPick();
    syncUi(); load();
    toast('Options reset to the default view.', 'info');
  }

  // ------------------------------------------------------------ data
  function query() {
    var pi = presetIdx(state.range), q = 'range=' + (pi >= 0 ? 'last&secs=' + rangeSecs(ranges[pi]) : state.range) + '&ch=' + state.chs.join(',') + (state.total ? '&total=1' : '') + (taredFn() ? '&tared=1' : '');
    if (state.range === 'custom') {
      q += '&from=' + encodeURIComponent(state.from) + '&to=' + encodeURIComponent(state.to);
      if (state.startTs && state.endTs) q += '&start_ts=' + state.startTs + '&end_ts=' + state.endTs;
    }
    return q;
  }
  function localInput(ts) {  // epoch -> "YYYY-MM-DDTHH:MM" in the server's display time zone
    return new Date((ts + (last ? last.tz_offset_s : 0)) * 1000).toISOString().slice(0, 16);
  }
  function showCustom(on) {
    var cr = $('customRange');
    cr.classList.toggle('d-none', !on); cr.classList.toggle('d-flex', on);
    document.querySelectorAll('#rangeBtns .active').forEach(function (x) { x.classList.remove('active'); });
    document.querySelector('#rangeBtns [data-range="' + (on ? 'custom' : state.range) + '"]').classList.add('active');
  }
  // "Historical" on a session row (Meter page): show exactly that session's time range.
  document.querySelectorAll('[data-hist-from]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      state.range = 'custom';
      state.startTs = +btn.dataset.histFrom; state.endTs = +btn.dataset.histTo;
      state.from = localInput(state.startTs); state.to = localInput(state.endTs + 59);
      $('fromIn').value = state.from;
      $('toIn').value = state.to;
      showCustom(true);
      load();
      $('historyCard').scrollIntoView({behavior: 'smooth', block: 'start'});
      toast(btn.dataset.histLabel + ' shown in Historical data', 'info');
    });
  });
  function label(t, span, off) {
    var d = new Date((t + off) * 1000), p = function (n) { return String(n).padStart(2, '0'); };
    var hm = p(d.getUTCHours()) + ':' + p(d.getUTCMinutes());
    var md = p(d.getUTCDate()) + '/' + p(d.getUTCMonth() + 1);
    return span <= 86400 ? hm : (span <= 7 * 86400 ? md + ' ' + hm : md + '/' + d.getUTCFullYear());
  }
  function stamp(t) { return new Date((t + last.tz_offset_s) * 1000).toISOString().slice(0, 16).replace('T', ' '); }
  function pickColor(key, def) { var c = custom.colors[key]; return /^#[0-9a-f]{6}$/i.test(c || '') ? c : def; }
  function addLine(key, name, def) { var c = pickColor(key, def); lineInfo.push({key: key, name: name, color: c}); return c; }
  function item(key, labelText) { statItems.push({key: key, label: labelText}); return !custom.hide[key]; }

  // ------------------------------------------------------------ the two-point picker (Full View)
  var pickPlugin = {
    id: 'pmPick',
    afterDatasetsDraw: function (c) {
      if (!pick.on || pick.a == null) return;
      var x = c.scales.x, area = c.chartArea, ctx = c.ctx;
      var xa = x.getPixelForValue(pick.a), xb = pick.b == null ? null : x.getPixelForValue(pick.b);
      ctx.save();
      if (xb != null) { ctx.fillStyle = 'rgba(255,193,7,.18)'; ctx.fillRect(Math.min(xa, xb), area.top, Math.abs(xb - xa), area.bottom - area.top); }
      ctx.strokeStyle = '#ffc107'; ctx.lineWidth = 2; ctx.setLineDash([6, 4]);
      [xa, xb].forEach(function (px, i) {
        if (px == null) return;
        ctx.beginPath(); ctx.moveTo(px, area.top); ctx.lineTo(px, area.bottom); ctx.stroke();
        ctx.setLineDash([]); ctx.fillStyle = '#ffc107'; ctx.font = 'bold 12px sans-serif';
        ctx.fillText(i ? 'B' : 'A', px + 4, area.top + 12); ctx.setLineDash([6, 4]);
      });
      ctx.restore();
    }
  };
  function resetPick() { pick.a = pick.b = null; if (chart) chart.update('none'); renderPick(); }
  function dur(sec) {
    sec = Math.max(0, Math.round(sec));
    var d = Math.floor(sec / 86400), h = Math.floor(sec % 86400 / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
    return (d ? d + ' d ' : '') + (h || d ? h + ' h ' : '') + (m || h || d ? m + ' min' : '') + (!d && !h && !m ? s + ' s' : (!d && !h && s ? ' ' + s + ' s' : ''));
  }
  function renderPick() {
    var out = $('pickOut');
    if (!out) return;
    if (!pick.on) { out.innerHTML = ''; return; }
    if (pick.a == null) { out.innerHTML = '<div class="small text-body-secondary pm-nocap">Click the first point on the graph.</div>'; return; }
    if (pick.b == null) { out.innerHTML = '<div class="small text-body-secondary pm-nocap">Point A: <b>' + esc(stamp(curTimes[pick.a])) + '</b>. Click the second point.</div>'; return; }
    var lo = Math.min(pick.a, pick.b), hi = Math.max(pick.a, pick.b);
    var rows = '';
    chart.data.datasets.forEach(function (ds, i) {
      if (ds.pmSkip || !chart.isDatasetVisible(i)) return;
      var v = ds.data.slice(lo, hi + 1).filter(function (x) { return x != null; });
      if (!v.length) return;
      var mn = Math.min.apply(null, v), mx = Math.max.apply(null, v), avg = v.reduce(function (p, q) { return p + q; }, 0) / v.length;
      var dp = (ds.pmDec == null ? 2 : ds.pmDec);
      rows += '<tr><td><span class="badge" style="background:' + esc(ds.pmColor || ds.borderColor) + '">&nbsp;</span> ' + esc(ds.label) + '</td><td>' + fmt(mn, dp) + '</td><td>' + fmt(mx, dp) + '</td><td>' + fmt(avg, dp) +
        '</td><td>' + fmt(v[v.length - 1] - v[0], dp) + '</td></tr>';
    });
    out.innerHTML = '<div class="pm-stat"><div class="fw-semibold mb-1"><i class="bi bi-arrows-expand-vertical me-1"></i>A <b>' + esc(stamp(curTimes[lo])) + '</b> → B <b>' + esc(stamp(curTimes[hi])) +
      '</b> · duration <b>' + esc(dur(curTimes[hi] - curTimes[lo])) + '</b> · ' + (hi - lo + 1) + ' points</div><div class="table-responsive"><table class="table table-sm mb-0"><thead><tr><th></th><th>min</th><th>max</th><th>avg</th><th>change (B − A)</th></tr></thead><tbody>' +
      (rows || '<tr><td colspan="5" class="text-body-secondary">No values between the points.</td></tr>') + '</tbody></table></div></div>';
  }
  function onChartClick(e) {
    if (!pick.on || !chart) return;
    var els = chart.getElementsAtEventForMode(e, 'index', {intersect: false}, true);
    if (!els.length) return;
    var i = els[0].index;
    if (pick.a == null || (pick.a != null && pick.b != null)) { pick.a = i; pick.b = null; } else { pick.b = i; }
    chart.update('none'); renderPick();
  }

  // ------------------------------------------------------------ the chart
  // A time without readings (the meter was offline) is a gap in the line: the x axis lists the readings, not the clock, so
  // empty points are added where the distance between two readings is much more than usual (the axis then gets that width).
  function addGaps(labels, datasets, times) {
    var st = step(times), lim = st * 2.5, span = last.end - last.start, off = last.tz_offset_s, budget = 6000;
    var src = [], nt = [], nl = [], isGap = [], any = false;
    for (var i = 0; i < times.length; i++) {
      if (i > 0 && times[i] - times[i - 1] > lim && budget > 0) {
        var n = Math.min(Math.max(Math.floor((times[i] - times[i - 1]) / st) - 1, 3), 300, budget), dt = (times[i] - times[i - 1]) / (n + 1);
        for (var j = 1; j <= n; j++) { var t = times[i - 1] + j * dt; src.push(-1); nt.push(t); nl.push(label(t, span, off)); isGap.push(1); }
        budget -= n; any = any || n > 0;
      }
      src.push(i); nt.push(times[i]); nl.push(labels[i]); isGap.push(0);
    }
    if (!any) return null;
    datasets.forEach(function (ds) { var d = ds.data; ds.data = src.map(function (k) { return k < 0 ? null : d[k]; }); });
    var gc = [], c = 0;
    isGap.forEach(function (g) { c += g; gc.push(c); });
    return {labels: nl, times: nt, gc: gc};
  }
  function build(labels, datasets, s, times) {
    var gaps = isRelaySeries(s) || !last ? null : addGaps(labels, datasets, times);
    if (gaps) { labels = gaps.labels; times = gaps.times; }
    curTimes = times;
    var scales = {x: {ticks: {maxTicksLimit: 10, autoSkip: true}}, y: {beginAtZero: ['v', 'hz', 'pf', 'temp', 'hum', 'wifi'].indexOf(s) < 0}};
    if (isRelaySeries(s)) relayLines(datasets, scales, times, 'y', s === 'relayaux' ? 'aux' : 'ch');
    if (full) addOverlays(datasets, scales, times, s);
    if (gaps) datasets.forEach(function (ds) { if (ds.spanGaps === true) ds.spanGaps = 3; });   // lines bridge a point or two with no value, never a gap (3 or more empty points)
    if (chart) chart.destroy();
    chart = new Chart($('chart'), {
      type: 'line', data: {labels: labels, datasets: datasets}, plugins: [pickPlugin],
      options: {responsive: true, maintainAspectRatio: false, animation: false, interaction: {mode: 'index', intersect: false}, onClick: onChartClick,
                scales: scales,
                plugins: {legend: {display: true, labels: {boxWidth: 12}},
                          tooltip: {filter: function (it) { return it.raw != null || it.dataset.pmRelay; }, callbacks: {label: function (c) {
                            var ds = c.dataset;
                            if (ds.pmRelay) return ds.label + ': ' + (c.parsed.y == null ? 'no data' : c.parsed.y - ds.pmLane >= 0.4 ? 'ON' : 'OFF');
                            return ds.label + ': ' + c.formattedValue;
                          }}}}}
    });
    renderPick();
  }

  // ------------------------------------------------------------ overlays (Full View): other series on their own axis, and the relays
  var OVER_NAME = {w: 'Power (W)', a: 'Current (A)', v: 'Voltage (V)', hz: 'Frequency (Hz)', pf: 'Power factor', temp: 'Temperature (°C)', hum: 'Humidity (%RH)', wifi: 'Wi-Fi signal (dBm)', relay: 'Relay state (ON / OFF)'};
  var OVER_UNIT = {w: 'W', a: 'A', v: 'V', hz: 'Hz', pf: 'PF', temp: '°C', hum: '%RH', wifi: 'dBm'};
  var OVER_DASH = [[7, 3], [2, 3], [10, 3, 2, 3], [4, 4]];
  function step(a) {   // typical distance between the times of a series
    var d = [];
    for (var i = 1; i < a.length && d.length < 200; i++) d.push(a[i] - a[i - 1]);
    if (!d.length) return 60;
    d.sort(function (x, y) { return x - y; });
    return Math.max(1, d[d.length >> 1]);
  }
  function resample(tsrc, vsrc, tt) {   // the value of the source nearest to each time of the chart (null when none is close)
    var out = new Array(tt.length), j = 0, tol = Math.max(step(tsrc), step(tt)) * 0.75 + 1;
    for (var i = 0; i < tt.length; i++) {
      var t = tt[i];
      while (j + 1 < tsrc.length && Math.abs(tsrc[j + 1] - t) <= Math.abs(tsrc[j] - t)) j++;
      out[i] = tsrc.length && Math.abs(tsrc[j] - t) <= tol && vsrc[j] != null ? vsrc[j] : null;
    }
    return out;
  }
  function relayFraction(ri, tt) {   // share of each interval [t_i, t_i+1) the relay was ON (1 = all of it); null where its state is not known (before its first log entry)
    var R = last.relay, T = [last.start], S = [R.init[ri] == null ? -1 : R.init[ri] ? 1 : 0];
    R.ev.forEach(function (e) { if (e[1] === ri || e[1] === -1) { T.push(e[0]); S.push(e[1] === -1 ? 0 : e[2]); } });
    var out = [], p = 0;
    function segEnd(k) { return k + 1 < T.length ? T[k + 1] : Infinity; }
    for (var i = 0; i < tt.length; i++) {
      var a = tt[i], b = i + 1 < tt.length ? tt[i + 1] : Math.max(last.end, a + 1);
      while (p < T.length && segEnd(p) <= a) p++;
      var on = 0, known = 0;
      for (var q = p; q < T.length && T[q] < b; q++) {
        if (S[q] < 0) continue;
        var len = Math.min(b, segEnd(q)) - Math.max(a, T[q]);
        if (len > 0) { known += len; if (S[q]) on += len; }
      }
      out.push(known > 0 ? Math.min(1, on / known) : null);
    }
    return out;
  }
  function isRelaySeries(k) { return k === 'relaych' || k === 'relayaux'; }
  function relayShown(r, type) {   // type: 'ch' | 'aux' | null (all) and the choice of [Relays]
    return (!type || (type === 'aux') === !!r.aux) && (!state.rel || state.rel.indexOf(r.n) >= 0);
  }
  function relayName(r) { return r.label + (r.owner ? ' · ' + r.owner : ''); }
  function hasRelays(type) { return !!(last && last.relay && last.relay.relays.some(function (r) { return !type || (type === 'aux') === !!r.aux; })); }
  function relayLines(datasets, scales, times, axis, type) {   // one lane per shown relay: the line sits at the lane's base when OFF and 0.8 higher when ON
    if (!last || !last.relay || !times.length) return;
    var R = last.relay, vis = [];
    R.relays.forEach(function (r, ri) { if (relayShown(r, type)) vis.push(ri); });
    vis.forEach(function (ri, lane) {
      var r = R.relays[ri], c = addLine('o:relay:' + r.n, relayName(r), chColors[(ri + 3) % chColors.length]);
      datasets.push({label: relayName(r), data: relayFraction(ri, times).map(function (f) { return f == null ? null : lane + 0.8 * f; }), borderColor: c, backgroundColor: c, pointRadius: 0, borderWidth: 2,
                     spanGaps: false, yAxisID: axis, pmColor: c, pmDec: 1, stepped: 'after', pmSkip: true, pmRelay: true, pmLane: lane, tension: 0});
    });
    if (!vis.length) return;
    scales[axis] = {position: axis === 'y' ? 'left' : 'right', min: 0, max: Math.max(1, vis.length), grid: {drawOnChartArea: axis === 'y'}, ticks: {stepSize: 1, callback: function (v) {
      var i = Math.round(v); return Math.abs(v - i) < 1e-6 && vis[i] != null ? R.relays[vis[i]].label.replace('Board ', '').replace(' relay ', '·') : '';
    }}, title: {display: true, text: 'Relays'}};
  }
  function overAvailable() {   // the overlays this meter / range can offer (the menu and the chart)
    var keys = [];
    ['w', 'a', 'v', 'hz', 'pf'].forEach(function (k) { if (document.querySelector('#seriesBtns [data-series="' + k + '"]')) keys.push(k); });
    if (last && last.temps && last.temps.t.length) { keys.push('temp'); if ((last.temps.rh || []).some(function (r) { return r.some(function (v) { return v != null; }); })) keys.push('hum'); }
    if (last && last.wifi && last.wifi.t.length) keys.push('wifi');
    if (hasRelays(null) && !isRelaySeries(state.series)) keys.push('relay');
    return keys.filter(function (k) { return k !== state.series; });
  }
  function addOverlays(datasets, scales, times, s) {
    if (!last || !state.over.length || !times.length) return;
    var avail = overAvailable(), span = state.over.filter(function (k) { return avail.indexOf(k) >= 0; });
    var side = 0;
    span.forEach(function (k, oi) {
      var dash = OVER_DASH[oi % OVER_DASH.length], axis = 'y_' + k, added = false;
      function line(name, vals, key, def, extra) {
        var c = addLine(key, name, def);
        var ds = {label: name, data: vals, borderColor: c, backgroundColor: c, pointRadius: 0, borderWidth: 2, tension: .2, spanGaps: true, yAxisID: axis, borderDash: dash, pmColor: c, pmDec: 1};
        Object.keys(extra || {}).forEach(function (x) { ds[x] = extra[x]; });
        datasets.push(ds); added = true;
      }
      if (k === 'w' || k === 'a' || k === 'v' || k === 'hz' || k === 'pf') {
        var dec = k === 'pf' ? 2 : k === 'a' ? 3 : 1, srcs = [];
        if (last.multi) {
          (state.tmode === 'only' && last.total ? [] : last.series).forEach(function (x) { srcs.push({key: 'ch' + x.ch, name: x.name, pts: x.points, col: chColors[x.ch % chColors.length]}); });
          if (last.total) srcs.push({key: 'total', name: 'Total', pts: last.total.points, col: '#000000'});
        } else srcs.push({key: 'ch0', name: seriesName[k].replace(/ \(.*/, ''), pts: last.points, col: colors[k]});
        var seen = {};
        srcs.forEach(function (x) {
          var vals = resample(x.pts.map(function (p) { return p.t; }), x.pts.map(function (p) { return p[k]; }), times);
          if ((k === 'v' || k === 'hz') && last.multi) { var sg = vals.join(','); if (seen[sg]) return; seen[sg] = 1; }   // channels of one board share a voltage line
          line(x.name + ' (' + OVER_UNIT[k] + ')', vals, 'o:' + k + ':' + x.key, x.col, {pmDec: dec});
        });
      } else if (k === 'temp' || k === 'hum') {
        var tp = last.temps, hum = k === 'hum';
        (hum ? tp.rh : tp.series).forEach(function (vals, i) {
          if (hum && !vals.some(function (v) { return v != null; })) return;
          line(tp.names[i] + (hum ? ' (%RH)' : ' (°C)'), resample(tp.t, vals, times), 'o:t:' + k + tp.names[i], tempColors[i % tempColors.length]);
        });
      } else if (k === 'wifi') {
        line('Wi-Fi signal (dBm)', resample(last.wifi.t, last.wifi.avg, times), 'o:wifi', '#0dcaf0', {pmDec: 0});
      } else if (k === 'relay') {
        relayLines(datasets, scales, times, axis, null);
        return;
      }
      if (added) {
        scales[axis] = {position: 'right', grid: {drawOnChartArea: false}, beginAtZero: k === 'w' || k === 'a', title: {display: true, text: OVER_UNIT[k] || ''}};
        side++;
      }
    });
  }
  function renderRelayLog() {   // the relay changes of the range, newest first: time, relay, ON / OFF, why
    var box = $('relayLog');
    if (!box) return;
    var R = last.relay;
    if (!R || !R.ev.length || !item('relaylog', 'Relay log table')) { box.innerHTML = ''; return; }
    var evs = R.ev.filter(function (e) { return e[1] < 0 || !state.rel || state.rel.indexOf(R.relays[e[1]].n) >= 0; });
    if (!evs.length) { box.innerHTML = ''; return; }
    var rows = evs.slice(-500).reverse().map(function (e) {
      var r = e[1] >= 0 ? R.relays[e[1]] : null;
      var name = r ? esc(r.label) + (r.owner ? ' <span class="text-body-secondary">· ' + esc(r.owner) + '</span>' : '') : '<i>All relays</i>';
      return '<tr><td class="text-nowrap">' + esc(stamp(e[0]) + ':' + String(e[0] % 60).padStart(2, '0')) + '</td><td>' + name + '</td><td><span class="badge ' + (e[2] ? 'text-bg-success' : 'text-bg-secondary') + '">' + (e[2] ? 'ON' : 'OFF') +
        '</span></td><td>' + esc(R.reasons[e[3]] || '') + '</td></tr>';
    }).join('');
    box.innerHTML = '<div class="fw-semibold small mb-1">Relay log <span class="fw-normal text-body-secondary">(' + evs.length + ' change' + (evs.length === 1 ? '' : 's') + (evs.length > 500 ? ', the newest 500 shown' : '') + (R.truncated ? ', the range has more than the chart can hold' : '') + ')</span></div>' +
      '<div class="table-responsive" style="max-height:' + (full ? '420' : '240') + 'px;overflow:auto"><table class="table table-sm mb-0"><thead><tr><th>Time</th><th>Relay</th><th></th><th>Reason</th></tr></thead><tbody>' + rows + '</tbody></table></div>';
  }
  function renderOverMenu() {
    var m = $('overMenu');
    if (!m) return;
    var avail = overAvailable();
    m.innerHTML = avail.length ? avail.map(function (k) {
      return '<label class="dropdown-item d-flex align-items-center gap-2 mb-0"><input type="checkbox" class="form-check-input mt-0" data-okey="' + k + '"' + (state.over.indexOf(k) >= 0 ? ' checked' : '') + '>' + esc(OVER_NAME[k]) + '</label>';
    }).join('') : '<div class="small text-body-secondary px-2">Nothing else to overlay for this meter and range.</div>';
    var n = state.over.filter(function (k) { return avail.indexOf(k) >= 0; }).length, b = $('overBtn');
    if (b) b.innerHTML = '<i class="bi bi-layers me-1"></i>Overlay' + (n ? ' (' + n + ')' : '');
  }
  function seriesKeys() { return Array.prototype.map.call(document.querySelectorAll('#seriesBtns [data-series]'), function (b) { return b.dataset.series; }); }
  function syncSeriesBtns() {   // which graph buttons show: the Meter page only the shortcuts, the relay ones only for a meter with that kind of relay
    document.querySelectorAll('#seriesBtns [data-series]').forEach(function (b) {
      var k = b.dataset.series, ok = !isRelaySeries(k) || hasRelays(k === 'relayaux' ? 'aux' : 'ch');
      b.classList.toggle('d-none', !ok || (!full && state.short.indexOf(k) < 0));
      b.classList.toggle('active', k === state.series);
    });
  }
  function fixSeries() {   // the chosen graph is not on offer (no such relay, not a shortcut of the Meter page): the first one that is
    var ok = Array.prototype.filter.call(document.querySelectorAll('#seriesBtns [data-series]'), function (b) {
      var k = b.dataset.series; return (!isRelaySeries(k) || hasRelays(k === 'relayaux' ? 'aux' : 'ch')) && (full || state.short.indexOf(k) >= 0);
    }).map(function (b) { return b.dataset.series; });
    if (ok.length && ok.indexOf(state.series) < 0) state.series = ok[0];
    syncSeriesBtns();
  }
  function renderRelMenu() {
    var m = $('relMenu'), box = $('relPick');
    if (!m || !box) return;
    var R = last && last.relay;
    box.classList.toggle('d-none', !R || !R.relays.length);
    if (!R) return;
    var grp = function (title, aux) {
      var rows = R.relays.filter(function (r) { return !!r.aux === aux; });
      return rows.length ? '<div class="dropdown-header small">' + title + '</div>' + rows.map(function (r) {
        return '<label class="dropdown-item d-flex align-items-center gap-2 mb-0"><input type="checkbox" class="form-check-input mt-0" data-rkey="' + r.n + '"' + (!state.rel || state.rel.indexOf(r.n) >= 0 ? ' checked' : '') + '>' + esc(relayName(r)) + '</label>';
      }).join('') : '';
    };
    m.innerHTML = grp('Channel relays', false) + grp('AUX relays', true) +
      '<div class="d-flex gap-1 px-2 py-1"><button type="button" class="btn btn-sm btn-outline-secondary py-0" data-rall="1">All</button><button type="button" class="btn btn-sm btn-outline-secondary py-0" data-rall="0">None</button></div>';
    var n = state.rel ? R.relays.filter(function (r) { return state.rel.indexOf(r.n) >= 0; }).length : R.relays.length;
    $('relBtn').innerHTML = '<i class="bi bi-toggles me-1"></i>Relays' + (n < R.relays.length ? ' (' + n + '/' + R.relays.length + ')' : '');
  }
  function renderShortMenu() {
    var m = $('shortMenu');
    if (!m) return;
    m.innerHTML = '<div class="small text-body-secondary px-2 pb-1">Graph buttons shown on the Meter page</div>' + seriesKeys().filter(function (k) { return !isRelaySeries(k) || hasRelays(k === 'relayaux' ? 'aux' : 'ch'); }).map(function (k) {
      return '<label class="dropdown-item d-flex align-items-center gap-2 mb-0"><input type="checkbox" class="form-check-input mt-0" data-skey="' + k + '"' + (state.short.indexOf(k) >= 0 ? ' checked' : '') + '>' + esc(seriesName[k] || k) + '</label>';
    }).join('');
  }
  function finishPanels() {
    $('rangeLabel').textContent = last.start_local + ' → ' + last.end_local + ' (' + SRC_NAME[last.source] + ')';
    renderRelayLog();
    syncSeriesBtns(); renderShortMenu(); renderRelMenu();
    if (!full) return;
    renderOverMenu();
    var cp = $('colorPanel');
    if (cp && !keepColorPanel) {   // (not while a colour is being picked: replacing the input would close the browser's colour picker)
      cp.innerHTML = lineInfo.map(function (l) {
        return '<label class="d-flex align-items-center gap-2 mb-1"><input type="color" class="form-control form-control-color p-0 border-0" style="width:30px;height:24px" data-ckey="' + esc(l.key) + '" value="' + esc(l.color) + '"><span class="small">' + esc(l.name) + '</span></label>';
      }).join('') || '<div class="small text-body-secondary">No lines yet.</div>';
    }
    var hm = $('hideMenu');
    if (hm) {
      hm.innerHTML = statItems.map(function (it) {
        return '<label class="dropdown-item d-flex align-items-center gap-2 mb-0"><input type="checkbox" class="form-check-input mt-0" data-hkey="' + esc(it.key) + '"' + (custom.hide[it.key] ? '' : ' checked') + '>' + esc(it.label) + '</label>';
      }).join('');
    }
  }
  function drawMulti() {   // several channels and / or their total
    var s = state.series, span = last.end - last.start, off = last.tz_offset_s;
    var lines = (state.tmode === 'only' && last.total ? [] : last.series).map(function (x) { return {key: 'ch' + x.ch, name: x.name, pts: x.points, stats: x.stats, cost: x.cost, color: addLine('ch' + x.ch, x.name, chColors[x.ch % chColors.length])}; });
    if (last.total) lines.push({key: 'total', name: 'Total', pts: last.total.points, stats: last.total.stats, cost: last.cost, color: addLine('total', 'Total', '#000000'), total: true});
    var all = {};
    lines.forEach(function (l) { l.pts.forEach(function (p) { all[Math.round(p.t * 10) / 10] = p.t; }); });
    var keys = Object.keys(all).map(Number).sort(function (a, b) { return a - b; });
    var labels = keys.map(function (k) { return label(all[k], span, off); }), datasets;
    function series(l, f) { var m = {}; l.pts.forEach(function (p) { m[Math.round(p.t * 10) / 10] = p[f]; }); return keys.map(function (k) { return m[k] == null ? null : m[k]; }); }
    if (s === 'v' || s === 'hz') {
      // Each rbAmp board measures its own voltage / frequency: channels of one board show the same values, so they share
      // one line (named after its channels); a board with other values gets its own line.
      var groups = [];
      lines.filter(function (l) { return !l.total; }).forEach(function (l) {
        var sig = series(l, s).join(',');
        l.sig = sig;
        var g = groups.filter(function (x) { return x.sig === sig; })[0];
        if (g) g.names.push(l.name); else groups.push({sig: sig, names: [l.name], line: l});
      });
      lines = groups.map(function (g) { g.line.name = g.names.length > 1 ? g.names.join(' + ') : g.names[0]; return g.line; });
    }
    var bars = s === 'kwh' && last.source !== 'raw';
    datasets = lines.map(function (l) {
      var f = s === 'kwh' ? (last.source === 'raw' ? 'kwh_cum' : 'kwh') : s;
      var ds = {label: l.name + (s === 'kwh' ? ' (kWh)' : ' (' + units[s] + ')'), data: series(l, f), borderColor: l.color, backgroundColor: l.color + (bars ? 'cc' : '22'), pointRadius: 0,
                borderWidth: l.total ? 3 : 2, tension: .2, spanGaps: true, pmColor: l.color, pmDec: s === 'pf' ? 2 : s === 'a' || s === 'kwh' ? 3 : 1};
      if (bars) ds.type = l.total ? 'line' : 'bar';
      return ds;
    });
    build(labels, datasets, s, keys);
    var vh = s === 'v' || s === 'hz', vn = s === 'v' ? 'Voltage V' : 'Frequency Hz', html = '';
    var showTable = item('table', 'Table below the graph');
    var cw = vh ? item('col:s', vn + ' column') : item('col:w', 'Power column'), ca = vh ? false : item('col:a', 'Current column'), ck = vh ? false : item('col:kwh', 'Energy column');
    lines.forEach(function (l) { item('row:' + l.key, 'Row ' + l.name); });
    if (showTable) {
      html = '<div class="col-12"><div class="table-responsive"><table class="table table-sm mb-1"><thead><tr><th></th>' + (vh ? (cw ? '<th>' + vn + ' (min · avg · max)</th>' : '') :
        (cw ? '<th>Power W (min · avg · max)</th>' : '') + (ca ? '<th>Current A (min · avg · max)</th>' : '') + (ck ? '<th>Energy kWh</th>' : '')) + '</tr></thead><tbody>';
      lines.forEach(function (l) {
        if (custom.hide['row:' + l.key]) return;
        var st = l.stats || {}, w = st.w || {}, a = st.a || {};
        html += '<tr' + (l.total ? ' class="fw-semibold"' : '') + '><td><span class="badge" style="background:' + l.color + '">&nbsp;</span> ' + esc(l.name) + '</td>' +
          (vh ? (cw ? '<td>' + fmt((st[s] || {}).min, 1) + ' · ' + fmt((st[s] || {}).avg, 1) + ' · ' + fmt((st[s] || {}).max, 1) + '</td>' : '') :
            (cw ? '<td>' + fmt(w.min, 1) + ' · ' + fmt(w.avg, 1) + ' · ' + fmt(w.max, 1) + '</td>' : '') +
            (ca ? '<td>' + fmt(a.min, 3) + ' · ' + fmt(a.avg, 3) + ' · ' + fmt(a.max, 3) + '</td>' : '') +
            (ck ? '<td>' + fmt(st.kwh, 3) + (l.cost ? ' @ ' + esc(l.cost) : '') + '</td>' : '')) + '</tr>';
      });
      html += '</tbody></table></div></div>';
    }
    if (last.cost && item('energy-line', 'Energy and cost line')) html += '<div class="col-12 small">Energy of the selected channels: <b>' + fmt((last.stats || {}).kwh, 3) + '</b> kWh · <b>' + esc(last.cost) + '</b></div>';
    $('stats').innerHTML = html;
    finishPanels();
  }
  function drawRelay() {   // Relay (Channel) / Relay (AUX): the ON / OFF steps of each shown relay, and how long it was ON
    var s = state.series, type = s === 'relayaux' ? 'aux' : 'ch', span = last.end - last.start, off = last.tz_offset_s, N = 240, times = [], labels = [];
    for (var i = 0; i <= N; i++) { var t = last.start + (last.end - last.start) * i / N; times.push(t); labels.push(label(t, span, off)); }
    build(labels, [], s, times);
    var R = last.relay, html = '';
    R.relays.forEach(function (r, ri) {
      if (!relayShown(r, type)) return;
      var fr = relayFraction(ri, times), on = 0, sw = 0;
      for (var j = 0; j < N; j++) if (fr[j] != null) on += fr[j] * (times[j + 1] - times[j]);
      R.ev.forEach(function (e) { if (e[1] === ri) sw++; });
      if (!item('relay:' + r.n, relayName(r))) return;
      html += '<div class="col-6 col-md-3"><div class="pm-stat"><div class="text-body-secondary">' + esc(relayName(r)) + '</div><div>ON <b>' + esc(dur(on)) + '</b> (' + Math.round(100 * on / Math.max(1, last.end - last.start)) + ' %) · <b>' + sw + '</b> change' + (sw === 1 ? '' : 's') + '</div></div></div>';
    });
    $('stats').innerHTML = item('stats', 'All cards below the graph') ? html : '';
    finishPanels();
  }
  function draw() {
    if (!last) return;
    lineInfo = []; statItems = [];
    if (isRelaySeries(state.series)) { drawRelay(); return; }
    if (last.multi && state.series !== 'temp' && state.series !== 'hum' && state.series !== 'wifi') { drawMulti(); return; }
    var s = state.series, span = last.end - last.start, off = last.tz_offset_s;
    var pts = last.points, labels = pts.map(function (p) { return label(p.t, span, off); }), times = pts.map(function (p) { return p.t; });
    var datasets, c;
    if (s === 'wifi') {
      var wf = last.wifi || {t: [], avg: [], min: [], max: []};
      labels = wf.t.map(function (t) { return label(t, span, off); }); times = wf.t;
      c = addLine('wifi', 'Wi-Fi signal', '#0d6efd');
      datasets = [
        {label: 'Avg Wi-Fi signal (dBm)', data: wf.avg, borderColor: c, backgroundColor: c, pointRadius: 0, borderWidth: 2, tension: .2, pmColor: c, pmDec: 0},
        {label: 'Strongest', data: wf.max, borderColor: c + '55', pointRadius: 0, borderWidth: 1, fill: false, pmSkip: true},
        {label: 'Weakest', data: wf.min, borderColor: c + '55', backgroundColor: c + '18', pointRadius: 0, borderWidth: 1, fill: '-1', pmSkip: true}
      ];
    } else if (s === 'temp' || s === 'hum') {
      var tp = last.temps || {t: [], series: [], rh: [], names: []}, hum = s === 'hum';
      labels = tp.t.map(function (t) { return label(t, span, off); }); times = tp.t;
      datasets = (hum ? tp.rh : tp.series).map(function (vals, i) {
        var col = addLine('t:' + tp.names[i], tp.names[i], tempColors[i % tempColors.length]);
        return {label: tp.names[i] + (hum ? ' (%RH)' : ' (°C)'), data: vals, borderColor: col, backgroundColor: col, pointRadius: 0, borderWidth: 2, tension: .2, spanGaps: true, pmColor: col, pmDec: 1};
      }).filter(function (ds) { return !hum || ds.data.some(function (v) { return v != null; }); });
    } else if (s === 'kwh') {
      c = addLine('s:kwh', 'Energy', colors.kwh);
      if (last.source === 'raw') {
        datasets = [{label: 'Energy used since range start (kWh)', data: pts.map(function (p) { return p.kwh_cum; }), borderColor: c, backgroundColor: c + '22', fill: true, pointRadius: 0, borderWidth: 2, pmColor: c, pmDec: 3}];
      } else {
        datasets = [{type: 'bar', label: 'kWh per ' + (last.source === 'h' ? 'hour' : 'day'), data: pts.map(function (p) { return p.kwh; }), backgroundColor: c, pmColor: c, pmDec: 3}];
      }
    } else {
      c = addLine('s:' + s, seriesName[s], colors[s]);
      datasets = [
        {label: 'Avg ' + units[s], data: pts.map(function (p) { return p[s]; }), borderColor: c, backgroundColor: c, pointRadius: 0, borderWidth: 2, tension: .2, pmColor: c, pmDec: s === 'pf' ? 2 : s === 'a' ? 3 : 1},
        {label: 'Max', data: pts.map(function (p) { return p[s + '_max']; }), borderColor: c + '55', pointRadius: 0, borderWidth: 1, fill: false, pmSkip: true},
        {label: 'Min', data: pts.map(function (p) { return p[s + '_min']; }), borderColor: c + '55', backgroundColor: c + '18', pointRadius: 0, borderWidth: 1, fill: '-1', pmSkip: true}
      ];
    }
    build(labels, datasets, s, times);
    var showAll = item('stats', 'All cards below the graph');
    var st = last.stats, html = '', card = function (key, title, inner) {
      if (!item(key, title) || !showAll) return;
      html += '<div class="col-6 col-md-3"><div class="pm-stat"><div class="text-body-secondary">' + esc(title) + '</div>' + inner + '</div></div>';
    };
    {
      [['v', 'Voltage', 'V', 1], ['hz', 'Frequency', 'Hz', 1], ['pf', 'Power factor', '', 2], ['a', 'Current', 'A', 3], ['w', 'Power', 'W', 1]].forEach(function (x) {
        var k = st[x[0]] || {};
        if ((x[0] === 'hz' || x[0] === 'pf') && k.avg == null) return;   // DC meters / no frequency recorded
        card('stat:' + x[0], x[1] + (x[2] ? ' (' + x[2] + ')' : ''), '<div>min <b>' + fmt(k.min, x[3]) + '</b> · max <b>' + fmt(k.max, x[3]) + '</b> · avg <b>' + fmt(k.avg, x[3]) + '</b></div>');
      });
      card('stat:energy', 'Energy used', '<div><b>' + fmt(st.kwh, 3) + '</b> kWh' + (last.cost ? ' · <b>' + esc(last.cost) + '</b>' : '') + ' · ' + (st.n || 0) + ' samples</div>');
      ((last.temps || {}).stats || []).forEach(function (k, i) {
        card('stat:t' + i, 'Temperature ' + last.temps.names[i] + ' (°C)', '<div>min <b>' + fmt(k.min, 1) + '</b> · max <b>' + fmt(k.max, 1) + '</b> · avg <b>' + fmt(k.avg, 1) + '</b></div>');
      });
      if (last.wifi && last.wifi.stats) {
        var wk = last.wifi.stats;
        card('stat:wifi', 'Wi-Fi signal (dBm)', '<div>weakest <b>' + fmt(wk.min, 0) + '</b> · strongest <b>' + fmt(wk.max, 0) + '</b> · avg <b>' + fmt(wk.avg, 0) + '</b></div>');
      }
    }
    $('stats').innerHTML = html;
    finishPanels();
  }
  function load() {
    var csvBtn = $('csvBtn'), rawCb = $('csvRaw');
    if (csvBtn) csvBtn.href = opt.csv + '?' + query() + (rawCb && rawCb.checked ? '&raw=1' : '');
    fetch(opt.history + '?' + query(), {credentials: 'same-origin'}).then(function (r) { return r.json(); })
      .then(function (d) { last = d; pick.a = pick.b = null; fixSeries(); draw(); });
  }

  // ------------------------------------------------------------ controls
  document.querySelectorAll('#rangeBtns [data-range]').forEach(function (b) {
    b.addEventListener('click', function () {
      document.querySelectorAll('#rangeBtns .active').forEach(function (x) { x.classList.remove('active'); });
      b.classList.add('active');
      var isCustom = b.dataset.range === 'custom', cr = $('customRange');
      cr.classList.toggle('d-none', !isCustom); cr.classList.toggle('d-flex', isCustom);
      if (!isCustom) { state.range = b.dataset.range; state.startTs = state.endTs = null; load(); }
    });
  });
  var rmenu = $('rangeMenu');
  if (rmenu) rmenu.addEventListener('change', function (e) {
    var i = +e.target.getAttribute('data-ri'), f = e.target.getAttribute('data-f');
    if (isNaN(i) || !f) return;
    var before = presetIdx(state.range) === i ? rangeSecs(ranges[i]) : null, wasOn = ranges[i].on;
    if (f === 'on') ranges[i].on = e.target.checked;
    else if (f === 'n') { var n = Math.floor(+e.target.value); ranges[i].n = n >= 1 && n <= 99999 ? n : ranges[i].n; e.target.value = ranges[i].n; }
    else if (UNIT_SEC[e.target.value]) ranges[i].unit = e.target.value;
    var cur = state.range;
    syncRangeBtns(); keepRanges();
    document.querySelectorAll('#rangeBtns .active').forEach(function (x) { x.classList.remove('active'); });
    var nb = document.querySelector('#rangeBtns [data-range="' + state.range + '"]'); if (nb) nb.classList.add('active');
    if (state.range !== cur || (before !== null && before !== rangeSecs(ranges[i]))) load();
  });
  $('applyCustom').addEventListener('click', function () {
    state.range = 'custom'; state.startTs = state.endTs = null;
    state.from = $('fromIn').value; state.to = $('toIn').value; load();
  });
  document.querySelectorAll('#seriesBtns [data-series]').forEach(function (b) {
    b.addEventListener('click', function () {
      document.querySelectorAll('#seriesBtns .active').forEach(function (x) { x.classList.remove('active'); });
      b.classList.add('active'); state.series = b.dataset.series; pick.a = pick.b = null; draw();
    });
  });
  if (chPick) {   // channels of the chart: any number of them, and / or their total
    var apply = function () {
      state.chs = Array.prototype.filter.call(cbs, function (c) { return c.checked; }).map(function (c) { return +c.value; });
      if (!state.chs.length) { state.chs = [+cbs[0].value]; cbs[0].checked = true; }
      var mr = Array.prototype.filter.call(tmodes, function (r) { return r.checked; })[0];
      setMode(mr ? mr.value : 'sel');
      chLabel();
      load();
    };
    cbs.forEach(function (c) { c.addEventListener('change', apply); });
    Array.prototype.forEach.call(tmodes, function (r) { r.addEventListener('change', apply); });
    $('chAll').addEventListener('click', function () { cbs.forEach(function (c) { c.checked = true; }); apply(); });
    $('chNone').addEventListener('click', function () { cbs.forEach(function (c, i) { c.checked = i === 0; }); Array.prototype.forEach.call(tmodes, function (r) { r.checked = r.value === 'sel'; }); apply(); });
  }
  $('optSave').addEventListener('click', saveOptions);
  $('optReset').addEventListener('click', resetOptions);

  // Download Graph: the card as a picture, without its buttons (html2canvas, static/vendor/html2canvas)
  $('dlGraph').addEventListener('click', function () {
    var el = $('historyCard'), b = $('dlGraph');
    if (!window.html2canvas || !last) { toast('The graph is not ready yet.', 'warning'); return; }
    b.disabled = true;
    var bg = getComputedStyle(el).backgroundColor;
    if (chart) { chart.setActiveElements([]); if (chart.tooltip) chart.tooltip.setActiveElements([], {x: 0, y: 0}); chart.update('none'); }   // no tooltip in the picture
    window.html2canvas(el, {backgroundColor: bg && bg !== 'rgba(0, 0, 0, 0)' ? bg : '#ffffff', scale: 2, logging: false, onclone: function (doc) {
      doc.querySelectorAll('.pm-nocap').forEach(function (n) { n.style.setProperty('display', 'none', 'important'); });   // (d-flex is !important)
      var rl = doc.getElementById('rangeLabel');
      if (rl) rl.style.setProperty('display', 'none', 'important');   // the range is in the sub-title already
      var t = doc.querySelector('#historyCard .card-header > span');
      if (t) t.textContent = (opt.name ? opt.name + ' · ' : '') + 'Historical data · ' + (seriesName[state.series] || '');
      var h = doc.querySelector('#historyCard .card-header');
      if (h) {   // what the picture shows: channels and the range (the buttons are not in it)
        var chn = Array.prototype.filter.call(cbs, function (c) { return c.checked; }).map(function (c) { return c.parentNode.textContent.trim(); });
        var rn = presetIdx(state.range) >= 0 ? rangeLabel(ranges[presetIdx(state.range)]) : ({all: 'All time', custom: 'Custom range'}[state.range] || state.range);
        var sub = doc.createElement('div');
        sub.className = 'small text-body-secondary';
        sub.style.flexBasis = '100%';
        sub.textContent = (chn.length ? (state.tmode === 'only' ? 'Total of: ' : 'Channels: ') + chn.join(', ') + (state.tmode === 'both' ? ' + total' : '') + ' · ' : '') + 'Range: ' + rn + ' (' + last.start_local + ' → ' + last.end_local + ', ' + (SRC_NAME[last.source] || last.source) + ')';
        h.appendChild(sub);
      }
    }}).then(function (cv) {
      var a = document.createElement('a');
      a.download = 'historical-data-' + (opt.name || 'meter').replace(/[^A-Za-z0-9_-]+/g, '_') + '-' + state.series + '.png';
      a.href = cv.toDataURL('image/png');
      document.body.appendChild(a); a.click(); a.remove();
    }).catch(function () { toast('The picture could not be made.', 'danger'); }).then(function () { b.disabled = false; });
  });

  function keepRel() {   // Meter page: the choice of relays is kept at once (Full View: with Save Option)
    if (full) return;
    try { var sv = readSaved() || {}; sv.rel = state.rel; localStorage.setItem(KEY, JSON.stringify(sv)); } catch (er) {}
  }
  var rm = $('relMenu');
  if (rm) {
    rm.addEventListener('change', function (e) {
      var k = e.target.getAttribute('data-rkey');
      if (k == null || !last || !last.relay) return;
      var all = last.relay.relays.map(function (r) { return r.n; }), cur = state.rel || all, n = +k;
      cur = cur.filter(function (x) { return x !== n; });
      if (e.target.checked) cur.push(n);
      state.rel = cur.length === all.length ? null : cur;
      pick.a = pick.b = null; draw(); keepRel();
    });
    rm.addEventListener('click', function (e) {
      var b = e.target.closest('[data-rall]');
      if (!b || !last || !last.relay) return;
      state.rel = b.dataset.rall === '1' ? null : [];
      pick.a = pick.b = null; draw(); keepRel();
    });
  }
  var sm = $('shortMenu');
    if (sm) sm.addEventListener('change', function (e) {
      var k = e.target.getAttribute('data-skey');
      if (!k) return;
      state.short = state.short.filter(function (x) { return x !== k; });
      if (e.target.checked) state.short.push(k);
      if (!state.short.length) { state.short = DEF_SHORT.slice(); renderShortMenu(); toast('At least one shortcut stays: back to Power, Current, Voltage.', 'info'); }
      var old = state.series; fixSeries(); if (state.series !== old) { pick.a = pick.b = null; draw(); }
      try { var sv = readSaved() || {}; sv.short = state.short; localStorage.setItem(KEY, JSON.stringify(sv)); } catch (er) {}   // a change of the shortcuts is kept at once
    });
  if (full) {   // colours, show / hide, two-point picker
    var cp = $('colorPanel');
    if (cp) cp.addEventListener('input', function (e) {
      var k = e.target.getAttribute('data-ckey');
      if (!k) return;
      custom.colors[k] = e.target.value;
      keepColorPanel = true;
      var a = pick.a, b = pick.b; draw(); pick.a = a; pick.b = b; if (chart) chart.update('none'); renderPick();
      keepColorPanel = false;
    });
    var om = $('overMenu');
    if (om) om.addEventListener('change', function (e) {
      var k = e.target.getAttribute('data-okey');
      if (!k) return;
      state.over = state.over.filter(function (x) { return x !== k; });
      if (e.target.checked) state.over.push(k);
      pick.a = pick.b = null; draw();
    });
    var hm = $('hideMenu');
    if (hm) hm.addEventListener('change', function (e) {
      var k = e.target.getAttribute('data-hkey');
      if (!k) return;
      if (e.target.checked) delete custom.hide[k]; else custom.hide[k] = true;
      draw();
    });
    var pb = $('pickBtn');
    if (pb) pb.addEventListener('click', function () {
      pick.on = !pick.on; pick.a = pick.b = null;
      pb.classList.toggle('active', pick.on);
      if (chart) chart.update('none');
      renderPick();
    });
    var pc = $('pickClear');
    if (pc) pc.addEventListener('click', function () { pick.a = pick.b = null; if (chart) chart.update('none'); renderPick(); });
  }

  applySaved(readSaved());
  renderRangeMenu();
  syncUi();
  load();
  setInterval(function () { var pi = presetIdx(state.range); if (pi >= 0 && rangeSecs(ranges[pi]) <= 86400) load(); }, 60000);
  return {load: load};
};
