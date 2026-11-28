/* Filtros visuais do painel: acesso real e contagens calculados no backend. */
(function () {
  'use strict';
  const root = document.querySelector('[data-hmod-players-root]');
  if (!root) return;
  const rows = Array.from(root.querySelectorAll('[data-player-card]'));
  const search = root.querySelector('[data-player-search]');
  const role = root.querySelector('[data-player-role]');
  const membership = root.querySelector('[data-player-membership]');
  const mod = root.querySelector('[data-player-module]');
  const permission = root.querySelector('[data-player-permission]');
  const presence = root.querySelector('[data-player-presence]');
  const reset = root.querySelector('[data-player-reset]');
  const count = root.querySelector('[data-player-count]');
  const empty = root.querySelector('[data-player-no-results]');
  const normalize = (value) => String(value || '').normalize('NFD')
    .replace(/[\u0300-\u036f]/g, '').toLocaleLowerCase('pt-BR').trim();

  function apply() {
    const term = normalize(search.value);
    const selectedMod = mod.value;
    let visible = 0;
    rows.forEach((row) => {
      const allowed = (row.dataset.allowed || '').split('|').filter(Boolean);
      const passes = normalize(row.dataset.nick).includes(term)
        && (!role.value || row.dataset.role === role.value)
        && (!membership.value || row.dataset.hype === membership.value)
        && (!presence.value || row.dataset.clientStatus === presence.value)
        && (!selectedMod || permission.value || allowed.includes(selectedMod))
        && (!permission.value ||
            (selectedMod
              ? (permission.value === 'com' ? allowed.includes(selectedMod) : !allowed.includes(selectedMod))
              : (permission.value === 'com' ? Number(row.dataset.total) > 0 : Number(row.dataset.total) === 0)));
      row.hidden = !passes;
      if (passes) visible += 1;
    });
    if (count) count.textContent = visible + ' de ' + rows.length + ' jogador(es) exibido(s)';
    if (empty) empty.hidden = visible !== 0;
  }

  [search, role, membership, mod, permission, presence].forEach((control) => {
    control.addEventListener('input', apply);
    control.addEventListener('change', apply);
  });
  reset.addEventListener('click', () => {
    search.value = '';
    role.value = '';
    membership.value = '';
    mod.value = '';
    permission.value = '';
    presence.value = '';
    apply();
    search.focus();
  });
  document.querySelectorAll('[data-select-module]').forEach((button) => {
    button.addEventListener('click', () => {
      mod.value = button.dataset.selectModule || '';
      permission.value = 'com';
      apply();
      root.scrollIntoView({behavior: 'smooth', block: 'start'});
    });
  });
  apply();
})();
