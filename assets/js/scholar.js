// Fills in citation numbers, per-paper "Cited by" counts, papers that are on
// Google Scholar but not yet on the site, and the citations-per-year chart, from
// assets/data/scholar.json. A GitHub Actions workflow refreshes that file from
// Google Scholar every day (.github/workflows/scholar.yml). Without the file, or
// without JavaScript, the numbers written into the HTML stay as they are.
(function () {
  'use strict';

  var wanted = document.querySelector('[data-scholar], [data-scholar-cites], #scholar-chart, #scholar-new');
  if (!wanted || !window.fetch) return;

  var SCHOLAR = 'https://scholar.google.com/';

  fetch('assets/data/scholar.json', { cache: 'no-cache' })
    .then(function (response) {
      if (!response.ok) throw new Error('HTTP ' + response.status);
      return response.json();
    })
    .then(render)
    .catch(function () { /* keep the numbers already in the page */ });

  function el(tag, className) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    return node;
  }

  function isCount(n) { return typeof n === 'number' && isFinite(n) && n >= 0; }

  function formatCount(n) { return isCount(n) ? n.toLocaleString('en-IN') : null; }

  function formatDate(iso) {
    var date = new Date(String(iso) + 'T00:00:00Z');
    if (isNaN(date.getTime())) return null;
    return date.toLocaleDateString('en-GB', { day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' });
  }

  // "31 Dec 2026, 12:50 pm IST": when the data was last read, in Indian time.
  function formatSync(iso) {
    var date = new Date(iso);
    if (!iso || isNaN(date.getTime())) return null;
    return date.toLocaleString('en-GB', {
      day: 'numeric', month: 'short', year: 'numeric',
      hour: 'numeric', minute: '2-digit', hour12: true, timeZone: 'Asia/Kolkata'
    }) + ' IST';
  }

  // Only links into Google Scholar are used; anything else is dropped.
  function scholarUrl(url) {
    return typeof url === 'string' && url.indexOf(SCHOLAR) === 0 ? url : null;
  }

  function linkOrSpan(url, className) {
    var href = scholarUrl(url);
    var node = el(href ? 'a' : 'span', className);
    if (href) {
      node.href = href;
      node.target = '_blank';
      node.rel = 'noopener';
    }
    return node;
  }

  function render(data) {
    var metrics = data.metrics || {};
    var site = data.site || {};
    var values = {
      citations: formatCount(metrics.citations && metrics.citations.all),
      h_index: formatCount(metrics.h_index && metrics.h_index.all),
      i10_index: formatCount(metrics.i10_index && metrics.i10_index.all),
      publication_count: formatCount(site.publication_count),
      synced: formatSync(data.checked_at),
      updated: data.updated ? formatDate(data.updated) : null
    };
    document.querySelectorAll('[data-scholar]').forEach(function (node) {
      var value = values[node.getAttribute('data-scholar')];
      if (value != null) node.textContent = value;
    });

    var byId = site.by_id || {};
    document.querySelectorAll('[data-scholar-cites]').forEach(function (node) {
      var entry = byId[node.getAttribute('data-scholar-cites')];
      if (!entry || !isCount(entry.citations) || entry.citations === 0) return;
      node.textContent = 'Cited by ' + formatCount(entry.citations);
      node.title = 'Citations on Google Scholar';
      var href = scholarUrl(entry.cites_url);
      if (href) {
        node.href = href;
        node.target = '_blank';
        node.rel = 'noopener';
      }
      node.hidden = false;
    });

    renderNew(site.new);
    renderChart(data.citations_per_year);
  }

  function renderNew(list) {
    var section = document.getElementById('scholar-new');
    var target = document.getElementById('scholar-new-list');
    if (!section || !target || !Array.isArray(list) || !list.length) return;
    list.forEach(function (paper) {
      if (!paper || typeof paper.title !== 'string') return;
      var card = el('article', 'pub no-thumb scholar-only');
      var body = el('div');
      var tags = el('div', 'tags');
      var source = el('span', 'badge');
      source.textContent = 'From Google Scholar';
      tags.appendChild(source);
      if (isCount(paper.citations) && paper.citations > 0) {
        var cites = linkOrSpan(paper.cites_url, 'badge badge-cites');
        cites.textContent = 'Cited by ' + formatCount(paper.citations);
        tags.appendChild(cites);
      }
      var heading = el('h3');
      var title = linkOrSpan(paper.url);
      title.textContent = paper.title;
      heading.appendChild(title);
      var authors = el('p', 'authors');
      authors.textContent = (paper.authors || '') + (paper.year ? ' (' + paper.year + ')' : '');
      body.appendChild(tags);
      body.appendChild(heading);
      body.appendChild(authors);
      if (paper.venue) {
        var venue = el('p', 'venue');
        venue.textContent = paper.venue;
        body.appendChild(venue);
      }
      card.appendChild(body);
      target.appendChild(card);
    });
    section.hidden = false;
  }

  // Axis step that gives 3–4 round gridlines: 1, 2, 5, 10, 20, 50, ...
  function niceStep(max) {
    var raw = Math.max(max / 3, 1);
    var magnitude = Math.pow(10, Math.floor(Math.log10(raw)));
    var scaled = raw / magnitude;
    return (scaled <= 1 ? 1 : scaled <= 2 ? 2 : scaled <= 5 ? 5 : 10) * magnitude;
  }

  function plural(n) { return n === 1 ? ' citation' : ' citations'; }

  function renderChart(series) {
    var figure = document.getElementById('scholar-chart');
    if (!figure || !Array.isArray(series)) return;
    var rows = series.filter(function (row) {
      return row && typeof row.year === 'number' && isCount(row.citations);
    });
    if (rows.length < 2) return; // one year is a number, not a chart

    var max = Math.max.apply(null, rows.map(function (row) { return row.citations; }));
    var step = niceStep(max);
    var top = Math.max(step, Math.ceil(max / step) * step);

    var plot = el('div', 'cc-plot');
    for (var tick = 0; tick <= top; tick += step) {
      var grid = el('div', 'cc-grid');
      grid.style.bottom = (tick / top * 100) + '%';
      var label = el('span');
      label.textContent = formatCount(tick);
      grid.appendChild(label);
      plot.appendChild(grid);
    }

    var columns = el('div', 'cc-cols');
    var years = el('div', 'cc-years');
    years.setAttribute('aria-hidden', 'true');
    rows.forEach(function (row, index) {
      var column = el('div', 'cc-col');
      column.tabIndex = 0;
      column.setAttribute('role', 'img');
      column.setAttribute('aria-label', row.year + ': ' + formatCount(row.citations) + plural(row.citations));
      var stack = el('div', 'cc-stack');
      stack.style.height = (row.citations / top * 100) + '%';
      if (index === rows.length - 1) { // label only the latest year
        var value = el('span', 'cc-val');
        value.textContent = formatCount(row.citations);
        stack.appendChild(value);
      }
      var tip = el('span', 'cc-tip');
      var strong = el('strong');
      strong.textContent = formatCount(row.citations);
      tip.appendChild(strong);
      tip.appendChild(document.createTextNode(plural(row.citations) + ' in ' + row.year));
      stack.appendChild(tip);
      stack.appendChild(el('div', 'cc-bar'));
      column.appendChild(stack);
      columns.appendChild(column);
      var year = el('span');
      year.textContent = row.year;
      years.appendChild(year);
    });
    plot.appendChild(columns);

    var details = el('details', 'cc-table');
    var summary = el('summary');
    summary.textContent = 'Show as table';
    details.appendChild(summary);
    var table = el('table');
    var head = table.createTHead().insertRow();
    ['Year', 'Citations'].forEach(function (text) {
      var th = el('th');
      th.scope = 'col';
      th.textContent = text;
      head.appendChild(th);
    });
    var body = table.createTBody();
    rows.forEach(function (row) {
      var tr = body.insertRow();
      tr.insertCell().textContent = row.year;
      tr.insertCell().textContent = formatCount(row.citations);
    });
    details.appendChild(table);

    figure.appendChild(plot);
    figure.appendChild(years);
    figure.appendChild(details);
    figure.hidden = false;
  }
})();
