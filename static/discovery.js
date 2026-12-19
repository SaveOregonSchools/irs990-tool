(() => {
  const form = document.querySelector('.discovery-form');
  if (!form || form.disabled) return;
  const checks = [...form.querySelectorAll('input[name^="rule_"]:enabled')];
  const count = form.querySelector('[data-selection]');
  const reminder = document.querySelector('.discovery [data-filter-change]');
  function criteria() {
    const fields = new FormData(form.form);
    fields.delete('_limit');
    return new URLSearchParams(fields).toString();
  }
  const applied = criteria();
  function update() {
    if (reminder) reminder.hidden = criteria() === applied;
    const selected = checks.filter(box => box.checked).length;
    count.textContent = selected ? selected + ' selected' : 'Choose at least one';
    form.querySelector('[type="submit"]').disabled = !selected;
  }
  form.querySelector('[data-bulk]').hidden = false;
  for (const button of form.querySelectorAll('[data-mark]')) {
    button.addEventListener('click', () => {
      for (const box of checks) box.checked = button.dataset.mark === 'all';
      update();
    });
  }
  form.addEventListener('change', update);
  update();
})();
