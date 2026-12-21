(() => {
  const form = document.querySelector('form[data-module="ask_database"]');
  if (!form || !form.querySelector('.ask-input')) return;
  const field = key => form.elements.namedItem(key);
  const mode = field('sql_mode');
  const submit = document.getElementById('ask-submit');
  const setMode = () => {
    submit.textContent = field('generate_only').checked ? 'Validate SQL' :
      mode.value === 'manual' ? 'Run SQL' : mode.value === 'generate' ? 'Generate & run' : 'Ask Database';
  };
  mode.addEventListener('change', setMode);
  field('generate_only').addEventListener('change', setMode);
  setMode();

  document.querySelectorAll('[data-question]').forEach(button => {
    button.addEventListener('click', () => {
      field('question').value = button.dataset.question;
      mode.value = 'research';
      field('generate_only').checked = false;
      if (field('continue')) field('continue').checked = !button.dataset.new;
      setMode();
      field('question').focus();
    });
  });
  document.querySelector('[data-use-sql]')?.addEventListener('click', event => {
    mode.value = 'manual';
    field('generate_only').checked = false;
    field('manual_sql').value = event.currentTarget.parentElement.querySelector('pre').textContent;
    form.querySelector('.ask-advanced').open = true;
    setMode();
    field('manual_sql').focus();
  });
  const status = form.querySelector('[data-ask-progress]');
  const cancel = form.querySelector('[data-ask-cancel]');
  let cancelling = false;
  let busy = false;
  async function poll() {
    if (busy) return;
    busy = true;
    try {
      const body = new URLSearchParams({job: field('job').value, cancel: cancelling ? '1' : '0'});
      body.set('csrf_token', field('csrf_token').value);
      const response = await fetch(status.dataset.askProgress, {method: 'POST', body});
      if (response.ok) {
        const progress = await response.json();
        if (progress.running) status.textContent = progress.stage;
      }
    } catch { /* Navigation can close the status request. */ }
    finally { busy = false; }
  }
  let timer;
  form.addEventListener('submit', () => {
    // Give duplicated tabs and restored forms independent cancellation handles.
    field('job').value = Array.from(crypto.getRandomValues(new Uint8Array(20)),
      byte => byte.toString(16).padStart(2, '0')).join('');
    cancelling = false;
    cancel.disabled = false;
    clearInterval(timer);
    timer = setInterval(poll, 750);
  });
  cancel.addEventListener('click', () => {
    cancelling = true;
    status.textContent = 'Cancelling…';
    poll();
  });
  window.addEventListener('pageshow', event => {
    if (!event.persisted) return;
    clearInterval(timer);
  });
  if (document.getElementById('answer') && performance.getEntriesByType('navigation')[0]?.type === 'navigate') {
    document.getElementById('answer').scrollIntoView({block: 'nearest'});
  }
})();
