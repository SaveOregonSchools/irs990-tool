// Local filters only. The server runs the full grant screen before selecting the map.
(() => {
  const panel = document.getElementById('risk-network');
  if (!panel) return;
  const query = panel.querySelector('[data-network-query]');
  const year = panel.querySelector('[data-network-year]');
  const all = panel.querySelector('[data-network-all]');
  const context = panel.querySelector('[data-network-context]');
  const index = panel.querySelector('[data-network-index]');
  const mapNodes = [...panel.querySelectorAll('[data-network-node]')];
  const rows = [...panel.querySelectorAll('[data-network-row]')].map(row => ({
    row,
    text: row.textContent.toLowerCase().replaceAll('_', ' '),
    kind: row.dataset.networkRow,
    years: row.dataset.years.split(' '),
    eins: row.dataset.ein.split(' '),
    extra: row.dataset.context === '1',
  }));
  const limits = { connections: 30, paths: 12 };
  const connections = rows.filter(item => item.kind === 'connections').length;

  function drawMap(items) {
    mapNodes.forEach((node, i) => {
      const row = items[i];
      node.style.display = row ? '' : 'none';
      if (!row) return;
      const attrs = row.dataset;
      node.setAttribute('aria-label', 'Show relationship details for ' + attrs.title);
      node.dataset.focus = attrs.ein || attrs.name;
      const angle = -Math.PI / 2 + 2 * Math.PI * i / items.length;
      const dx = 335 * Math.cos(angle), dy = 200 * Math.sin(angle);
      const length = Math.hypot(dx, dy);
      const ux = dx / length, uy = dy / length;
      const line = node.querySelector('line');
      const hasYear = dates => dates && (!year.value || dates.split(' ').includes(year.value));
      const properties = {
        x1: 480 + ux * 71, y1: 260 + uy * 71, x2: 480 + dx - ux * 49, y2: 260 + dy - uy * 49,
        stroke: attrs.color, 'stroke-dasharray': attrs.unscored === '1' ? '5 4' : 'none',
        'marker-start': hasYear(attrs.received) ? 'url(#risk-arrow)' : 'none',
        'marker-end': hasYear(attrs.paid) ? 'url(#risk-arrow)' : 'none',
      };
      Object.entries(properties).forEach(([name, value]) => line.setAttribute(name, value));
      node.querySelector('title').textContent = attrs.title;
      node.querySelector('g').setAttribute('transform', 'translate(' + (480 + dx) + ' ' + (260 + dy) + ')');
      node.querySelector('circle').setAttribute('fill', attrs.color);
      const label = node.querySelector('.network-node');
      label.replaceChildren();
      [attrs.line1, attrs.line2].forEach((text, n) => {
        const span = document.createElementNS('http://www.w3.org/2000/svg', 'tspan');
        span.setAttribute('x', '0');
        span.setAttribute('y', n ? '5' : '-6');
        span.textContent = text;
        label.appendChild(span);
      });
      node.querySelector('.network-node-sub').textContent = attrs.ein || 'entity';
    });
  }

  function filter() {
    const term = query.value.trim().toLowerCase();
    const digits = term.replace(/[ -]/g, '');
    const exact = /^\d{9}$/.test(digits);
    const visible = [], matched = {}, shown = {};
    let indexedMatches = 0, indexedShown = 0;
    for (const item of rows) {
      const { row, kind, extra } = item;
      const key = extra ? kind + '-context' : kind;
      const match = (!extra || context?.checked) && (!year.value || item.years.includes(year.value))
        && (!term || (exact ? item.eins.includes(digits) : item.text.includes(term)));
      const indexed = !(kind in limits);
      if (match) {
        matched[key] = (matched[key] || 0) + 1;
        if (indexed) indexedMatches++;
      }
      row.hidden = !match || (!all.checked && matched[key] > (limits[kind] || 15));
      if (row.hidden) continue;
      shown[key] = (shown[key] || 0) + 1;
      if (kind === 'connections' && visible.length < 12) visible.push(row);
      if (indexed) indexedShown++;
    }
    drawMap(visible);
    panel.querySelector('[data-network-count]').textContent =
      'Map shows ' + visible.length + ' and table shows ' + (shown.connections || 0) + ' of ' +
      (matched.connections || 0) + ' matching connections (' + connections + ' loaded). ' +
      (index ? indexedShown + ' indexed records shown.' : '');
    const paths = panel.querySelector('[data-path-count]');
    if (paths) paths.textContent = ' Showing ' + (shown.paths || 0) + ' of ' + (matched.paths || 0) + ' matching paths.';
    if (index) panel.querySelector('[data-indexed-count]').textContent =
      'Showing ' + indexedShown + ' of ' + indexedMatches + ' matching indexed records.';
  }

  function reset(term = '') {
    query.value = term;
    year.value = '';
    all.checked = false;
    if (context) context.checked = false;
    filter();
  }
  query.addEventListener('input', filter);
  year.addEventListener('change', filter);
  all.addEventListener('change', filter);
  context?.addEventListener('change', () => {
    filter();
    if (context.checked) index.open = true;
  });
  panel.querySelector('[data-network-reset]').addEventListener('click', () => reset());
  const map = panel.querySelector('.network-map');
  if (map) map.setAttribute('role', 'group');
  mapNodes.forEach(node => {
    node.setAttribute('role', 'button');
    node.setAttribute('tabindex', '0');
    function inspect() {
      query.value = node.dataset.focus;
      filter();
      const row = panel.querySelector('[data-network-row="connections"]:not([hidden])');
      if (!row) return;
      const sources = row.querySelector('details');
      if (sources) sources.open = true;
      row.setAttribute('tabindex', '-1');
      row.focus();
      row.scrollIntoView({block: 'nearest'});
    }
    node.addEventListener('click', inspect);
    node.addEventListener('keydown', event => {
      if (event.key === 'Enter' || event.key === ' ') {
        event.preventDefault();
        inspect();
      }
    });
  });
  document.querySelectorAll('[data-risk-focus]').forEach(link => {
    link.addEventListener('click', () => {
      reset(link.dataset.riskFocus);
      panel.focus();
    });
  });
  panel.querySelector('.risk-network-controls').hidden = false;
  filter();
})();
