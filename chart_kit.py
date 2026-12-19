"""
chart_kit.py — one consistent, precise chart style for Elimu Hub dashboards.

Replaces the old line graphs with:
  * bar_chart()   grouped bars (value printed on every bar, tooltips show how
                  many marks each average is built from)
  * donut_chart() pie-style "share of marks by performance level" (EE / ME /
                  AE / BE), with exact counts and percentages

Every card also has an "Exact figures" table underneath, so nothing has to
be read off a graph by eye.

Used by main.py (admin dashboard and staff dashboard). Pure presentation: it
never reads or writes the database.
"""
import json
from html import escape

# Pinned version (an exact release, not "@4") so a new Chart.js release can
# never change the dashboards unannounced.
CHART_JS_SRC = "https://cdn.jsdelivr.net/npm/chart.js@4.4.7/dist/chart.umd.js"

# Light -> dark indigo: the eye reads "later in the term" as "darker".
CYCLE_COLORS = {"Opener": "#c7d2fe", "Midterm": "#818cf8", "End Term": "#4338ca"}

# Performance levels. The labels beside the slices carry the meaning, so the
# chart is still readable for colour-blind users.
LEVELS = [
    ("EE", "Exceeding", "#10b981"),
    ("ME", "Meeting", "#3b82f6"),
    ("AE", "Approaching", "#f59e0b"),
    ("BE", "Below", "#ef4444"),
]
OTHER_COLOR = "#94a3b8"


def _js(obj) -> str:
    """JSON that is safe to place inside a <script> tag. Subject, stream and
    level names come from users, so '<', '>' and '&' are escaped (a name like
    '</script>' can then never break out of the script)."""
    return (json.dumps(obj, ensure_ascii=True)
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


def level_counts(score_count_pairs, evaluate, bands=None) -> dict:
    """[(score, how_many), ...] -> {'EE': n, 'ME': n, 'AE': n, 'BE': n, 'OTHER': n}.
    `evaluate` is evaluate_performance_metrics, so this uses exactly the same
    grading rule (including a school's own custom bands) as the report cards."""
    out = {"EE": 0, "ME": 0, "AE": 0, "BE": 0, "OTHER": 0}
    for score, n in score_count_pairs:
        key = str(evaluate(score, bands=bands).get("pld", ""))[:2]
        out[key if key in out and key != "OTHER" else "OTHER"] += int(n)
    return out


_BASE_JS = r'''
(function () {
  if (window.EH || !window.Chart) return;
  var FONT = "'Plus Jakarta Sans', system-ui, -apple-system, 'Segoe UI', sans-serif";
  Chart.defaults.font.family = FONT;
  Chart.defaults.font.size = 11;
  Chart.defaults.color = '#64748b';
  Chart.defaults.animation.duration = 650;
  Chart.defaults.animation.easing = 'easeOutQuart';

  function f1(v) { return (Math.round(v * 10) / 10).toFixed(1); }
  function n0(v) { return Number(v).toLocaleString('en'); }
  var tip = { backgroundColor: '#0f172a', titleColor: '#ffffff', bodyColor: '#e2e8f0', padding: 10,
              cornerRadius: 8, boxPadding: 4, usePointStyle: true, titleFont: { weight: '700' } };

  // The exact average, printed on top of every bar that is wide enough.
  var valueLabels = { id: 'ehValueLabels', afterDatasetsDraw: function (chart, args, opts) {
    if (!opts || opts.enabled === false) return;
    var ctx = chart.ctx, horiz = chart.options.indexAxis === 'y';
    ctx.save();
    ctx.font = '700 10px ' + FONT; ctx.fillStyle = '#334155';
    ctx.textAlign = horiz ? 'left' : 'center'; ctx.textBaseline = horiz ? 'middle' : 'bottom';
    chart.data.datasets.forEach(function (ds, di) {
      var meta = chart.getDatasetMeta(di);
      if (meta.hidden) return;
      meta.data.forEach(function (bar, i) {
        var v = ds.data[i];
        if (v === null || v === undefined) return;
        if ((horiz ? bar.height : bar.width) < (horiz ? 12 : 22)) return;
        if (horiz) ctx.fillText(f1(v), bar.x + 5, bar.y); else ctx.fillText(f1(v), bar.x, bar.y - 4);
      });
    });
    ctx.restore();
  } };

  var center = { id: 'ehCenter', afterDraw: function (chart, args, opts) {
    if (!opts) return;
    var a = chart.chartArea, x = (a.left + a.right) / 2, y = (a.top + a.bottom) / 2, ctx = chart.ctx;
    ctx.save(); ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
    ctx.fillStyle = '#0f172a'; ctx.font = '800 22px ' + FONT; ctx.fillText(opts.top, x, y - 7);
    ctx.fillStyle = '#94a3b8'; ctx.font = '600 10px ' + FONT; ctx.fillText(opts.bottom, x, y + 13);
    ctx.restore();
  } };

  var sliceLabels = { id: 'ehSliceLabels', afterDatasetsDraw: function (chart) {
    var ds = chart.data.datasets[0], meta = chart.getDatasetMeta(0);
    var total = ds.data.reduce(function (a, b) { return a + b; }, 0);
    if (!total) return;
    var ctx = chart.ctx;
    ctx.save(); ctx.fillStyle = '#ffffff'; ctx.textAlign = 'center'; ctx.textBaseline = 'middle';
    ctx.font = '700 11px ' + FONT;
    meta.data.forEach(function (arc, i) {
      if (!chart.getDataVisibility(i)) return;
      var p = ds.data[i] / total * 100;
      if (p < 8) return;
      var pos = arc.tooltipPosition();
      ctx.fillText(f1(p) + '%', pos.x, pos.y);
    });
    ctx.restore();
  } };

  window.EH = {
    bar: function (id, cfg) {
      var el = document.getElementById(id);
      if (!el) return;
      var horiz = !!cfg.horizontal;
      var datasets = cfg.series.map(function (s) {
        return { label: s.label, data: s.values, counts: s.counts, backgroundColor: s.color,
                 borderRadius: horiz ? { topRight: 6, bottomRight: 6 } : { topLeft: 6, topRight: 6 },
                 borderSkipped: false, maxBarThickness: horiz ? 22 : 44,
                 categoryPercentage: 0.8, barPercentage: 0.92 };
      });
      var valueAxis = { min: 0, max: 100, ticks: { stepSize: 20 }, grid: { color: '#eef2f7' },
                        border: { display: false },
                        title: { display: true, text: 'Average mark (out of 100)', font: { weight: '600' } } };
      var catAxis = { grid: { display: false }, border: { color: '#cbd5e1' },
                      ticks: { autoSkip: false, maxRotation: 35, minRotation: 0, font: { weight: '600' },
                               callback: function (v) { var l = this.getLabelForValue(v);
                                                         return l.length > 18 ? l.slice(0, 17) + '\u2026' : l; } } };
      new Chart(el, {
        type: 'bar', data: { labels: cfg.labels, datasets: datasets },
        options: {
          indexAxis: horiz ? 'y' : 'x', responsive: true, maintainAspectRatio: false,
          layout: { padding: { top: horiz ? 4 : 18, right: horiz ? 34 : 6 } },
          scales: horiz ? { x: valueAxis, y: catAxis } : { y: valueAxis, x: catAxis },
          plugins: {
            ehValueLabels: { enabled: true },
            legend: { position: 'top', align: 'start',
                      labels: { usePointStyle: true, pointStyle: 'rectRounded', boxWidth: 8, boxHeight: 8,
                                padding: 14, font: { weight: '600' } } },
            tooltip: Object.assign({}, tip, { callbacks: { label: function (c) {
              var v = c.raw;
              if (v === null || v === undefined) return ' ' + c.dataset.label + ': no marks yet';
              var n = (c.dataset.counts || [])[c.dataIndex];
              return ' ' + c.dataset.label + ': ' + f1(v) + (n ? '   (' + n0(n) + ' marks)' : '');
            } } })
          }
        },
        plugins: [valueLabels]
      });
    },

    donut: function (id, cfg) {
      var el = document.getElementById(id);
      if (!el) return;
      var total = cfg.values.reduce(function (a, b) { return a + b; }, 0);
      new Chart(el, {
        type: 'doughnut',
        data: { labels: cfg.labels, datasets: [{ data: cfg.values, backgroundColor: cfg.colors,
                                                 borderColor: '#ffffff', borderWidth: 3, hoverOffset: 8 }] },
        options: {
          responsive: true, maintainAspectRatio: false, cutout: '62%', layout: { padding: 8 },
          plugins: {
            ehCenter: { top: n0(total), bottom: 'MARKS' },
            legend: { position: 'bottom',
                      labels: { usePointStyle: true, pointStyle: 'circle', boxWidth: 8, padding: 12,
                                font: { weight: '600' },
                                generateLabels: function (chart) {
                                  var d = chart.data;
                                  return d.labels.map(function (l, i) {
                                    var v = d.datasets[0].data[i], p = total ? v / total * 100 : 0;
                                    return { text: l + '  ' + f1(p) + '%  (' + n0(v) + ')',
                                             fillStyle: d.datasets[0].backgroundColor[i], strokeStyle: '#ffffff',
                                             pointStyle: 'circle', index: i, hidden: !chart.getDataVisibility(i) };
                                  });
                                } } },
            tooltip: Object.assign({}, tip, { callbacks: { label: function (c) {
              var p = total ? c.raw / total * 100 : 0;
              return ' ' + c.label + ': ' + n0(c.raw) + ' marks (' + f1(p) + '%)';
            } } })
          }
        },
        plugins: [center, sliceLabels]
      });
    }
  };
})();
'''


def _card(title, subtitle, badge, canvas_id, height_px, aria, table_html):
    badge_html = (f'<span class="shrink-0 text-[10px] font-bold px-2 py-1 rounded-full bg-indigo-50 '
                  f'text-indigo-700 border border-indigo-100">{escape(badge)}</span>') if badge else ""
    return f"""
    <div class="bg-white rounded-2xl border border-slate-200/80 shadow-xs p-5 h-full">
        <div class="flex items-start justify-between gap-3 mb-3">
            <div>
                <h3 class="text-[13px] font-extrabold text-slate-800 leading-snug">{escape(title)}</h3>
                <p class="text-[11px] text-slate-400 mt-0.5">{escape(subtitle)}</p>
            </div>
            {badge_html}
        </div>
        <div class="relative" style="height:{int(height_px)}px;">
            <canvas id="{escape(canvas_id)}" role="img" aria-label="{escape(aria)}"></canvas>
        </div>
        <details class="mt-3">
            <summary class="text-[11px] font-bold text-indigo-600 cursor-pointer select-none">Exact figures</summary>
            <div class="overflow-x-auto mt-2">{table_html}</div>
        </details>
    </div>
    """


_TH = 'class="text-left font-bold text-slate-500 px-2 py-1.5 border-b border-slate-200"'
_TD = 'class="px-2 py-1.5 border-b border-slate-100 text-slate-700"'


def bar_chart(chart_id, title, subtitle, categories, series, *, aria="", badge="", horizontal=None):
    """Grouped bar chart. series = [{label, color, values:[float|None], counts:[int]}].
    Series with no data at all are left out. Returns (card_html, js_call);
    both are '' when there is nothing to draw."""
    series = [s for s in series if any(v is not None for v in s["values"])]
    if not categories or not series:
        return "", ""
    if horizontal is None:
        horizontal = len(categories) > 8   # many subjects read better as horizontal bars
    height = max(230, 70 + len(categories) * (14 * len(series) + 16)) if horizontal else 270

    head = "".join(f"<th {_TH}>{escape(s['label'])}</th>" for s in series)
    rows = ""
    for i, cat in enumerate(categories):
        cells = ""
        for s in series:
            v, n = s["values"][i], s["counts"][i]
            cells += (f"<td {_TD}><b>{v:.1f}</b> <span class='text-slate-400'>({n:,})</span></td>"
                      if v is not None else f"<td {_TD} style='color:#94a3b8'>—</td>")
        rows += f"<tr><td {_TD}><b>{escape(str(cat))}</b></td>{cells}</tr>"
    table = (f"<table class='w-full text-[11px]'><thead><tr><th {_TH}></th>{head}</tr></thead>"
             f"<tbody>{rows}</tbody></table>"
             "<p class='text-[10px] text-slate-400 mt-1'>Average mark out of 100. (n) = number of marks averaged.</p>")

    cfg = {"labels": [str(c) for c in categories], "horizontal": bool(horizontal),
           "series": [{"label": s["label"], "color": s["color"], "values": s["values"], "counts": s["counts"]}
                      for s in series]}
    call = f"try {{ EH.bar({_js(chart_id)}, {_js(cfg)}); }} catch (e) {{ console.error(e); }}"
    return _card(title, subtitle, badge, chart_id, height, aria or title, table), call


def donut_chart(chart_id, title, subtitle, counts, *, aria="", badge=""):
    """Pie-style share chart of performance levels. counts comes from
    level_counts(). Returns (card_html, js_call); '' when there are no marks."""
    total = sum(counts.values())
    if total <= 0:
        return "", ""
    labels, values, colors = [], [], []
    for code, name, color in LEVELS:
        labels.append(f"{name} ({code})"); values.append(counts.get(code, 0)); colors.append(color)
    if counts.get("OTHER", 0) > 0:
        labels.append("Other bands"); values.append(counts["OTHER"]); colors.append(OTHER_COLOR)

    rows = "".join(
        f"<tr><td {_TD}><span style='display:inline-block;width:8px;height:8px;border-radius:50%;background:{c};margin-right:6px'></span>"
        f"<b>{escape(l)}</b></td><td {_TD}>{v:,}</td><td {_TD}>{v / total * 100:.1f}%</td></tr>"
        for l, v, c in zip(labels, values, colors))
    table = (f"<table class='w-full text-[11px]'><thead><tr><th {_TH}>Performance level</th>"
             f"<th {_TH}>Marks</th><th {_TH}>Share</th></tr></thead><tbody>{rows}</tbody>"
             f"<tfoot><tr><td {_TD}><b>Total</b></td><td {_TD}><b>{total:,}</b></td><td {_TD}>100%</td></tr></tfoot></table>")

    cfg = {"labels": labels, "values": values, "colors": colors}
    call = f"try {{ EH.donut({_js(chart_id)}, {_js(cfg)}); }} catch (e) {{ console.error(e); }}"
    return _card(title, subtitle, badge, chart_id, 285, aria or title, table), call


def chart_scripts(js_calls) -> str:
    """The <script> tags for a page: Chart.js plus the drawing calls.
    If Chart.js cannot load (offline), the page still works and the
    'Exact figures' tables remain readable."""
    calls = [c for c in js_calls if c]
    if not calls:
        return ""
    return (f'<script src="{CHART_JS_SRC}"></script>\n<script>\n{_BASE_JS}\n'
            + "\n".join(calls) + "\n</script>")
