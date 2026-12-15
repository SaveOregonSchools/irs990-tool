(() => {
  const root = document.getElementById('risk-queue');
  if (!root) return;
  const groups = Array.from(root.querySelectorAll('[data-group]'));
  if (!groups.length) return;
  const period = root.querySelector('[data-period]');
  const buttons = Array.from(root.querySelectorAll('[data-lane]'));
  const output = root.querySelector('.rq-count');
  let lane = groups[0].dataset.group;
  function display(openId) {
    let count = 0;
    for (const button of buttons) button.setAttribute('aria-pressed', String(button.dataset.lane === lane));
    for (const group of groups) {
      const selected = lane === 'All' || group.dataset.group === lane;
      const start = count;
      for (const lead of group.querySelectorAll('[data-lead]')) {
        lead.hidden = !selected || Boolean(period.value && !lead.dataset.years.split(' ').includes(period.value));
        if (!lead.hidden) {
          if (openId) lead.open = lead.dataset.lead === openId;
          count++;
        }
      }
      group.hidden = count === start;
    }
    output.textContent = count ? count + (count === 1 ? ' lead' : ' leads') + ' shown' :
      'No leads in this group for the selected year.';
  }
  for (const button of buttons) button.addEventListener('click', () => {
    lane = button.dataset.lane;
    display();
  });
  period.addEventListener('change', () => display());
  function reveal(id) {
    const lead = document.getElementById('lead-' + id);
    if (!lead || !root.contains(lead)) return;
    lane = lead.closest('[data-group]').dataset.group;
    period.value = '';
    display(id);
    lead.querySelector('summary').focus();
    lead.scrollIntoView({block:'start'});
  }
  for (const link of root.querySelectorAll('[data-pick]')) {
    link.addEventListener('click', () => reveal(link.dataset.pick));
  }
  root.querySelector('.rq-filter').hidden = false;
  output.hidden = false;
  display();
  if (location.hash.startsWith('#lead-')) reveal(location.hash.slice(6));
  let beforePrint;
  window.addEventListener('beforeprint', () => {
    beforePrint = Array.from(root.querySelectorAll('[data-lead], .rq-original'), item => [item, item.open]);
    for (const group of groups) group.hidden = false;
    for (const [item] of beforePrint) { item.hidden = false; item.open = true; }
  });
  window.addEventListener('afterprint', () => {
    for (const [item, open] of beforePrint || []) item.open = open;
    display();
  });
})();
