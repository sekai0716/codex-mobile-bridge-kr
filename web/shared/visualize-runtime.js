'use strict';
(() => {
  const config = window.__bridgeVisualization;
  delete window.__bridgeVisualization;
  const host = parent, send = value => host.postMessage({instance:config.instance, ...value}, config.sourceOrigin);
  let state = config.state, sequence = 0;
  const pending = new Map();
  const languageLabels = [];
  let labels = config.labels || {};
  function localize(update) {
    languageLabels.push(update);
    update(labels);
  }
  const applyTheme = theme => {
    document.documentElement.dataset.theme = theme;
    document.documentElement.style.colorScheme = theme;
    window.dispatchEvent(new CustomEvent('openai:set_globals', {detail:{globals:{theme}}}));
  };
  const api = {
    get widgetState() { return state; },
    get theme() { return document.documentElement.dataset.theme; },
    setWidgetState(next) {
      try {
        const value = typeof next === 'function' ? next(state) : next;
        const serialized = JSON.stringify(value, (_, item) => {
          if (typeof item === 'function' || typeof item === 'symbol' || typeof item === 'undefined' || typeof item === 'number' && !Number.isFinite(item)) throw Error('Invalid widget state');
          return item;
        });
        if (!value || typeof value !== 'object' || Array.isArray(value) || new TextEncoder().encode(serialized).length > 16384) throw Error('Widget state exceeds 16 KiB');
        const saved = JSON.parse(serialized), requestId = ++sequence;
        return new Promise((resolve, reject) => {
          const timer = setTimeout(() => { pending.delete(requestId); reject(Error('State persistence timed out')); }, 5000);
          pending.set(requestId, {resolve, reject, timer, saved});
          send({type:'bridge-visualize-state', requestId, state:saved});
        });
      } catch (error) { return Promise.reject(error); }
    },
    sendFollowUpMessage({prompt, title} = {}) {
      if (!navigator.userActivation?.isActive || typeof prompt !== 'string' || !prompt.trim() || prompt.length > 10000) return Promise.reject(Error('A user action and a prompt are required'));
      send({type:'bridge-visualize-followup', prompt, title:typeof title === 'string' ? title.slice(0, 200) : ''});
      return Promise.resolve();
    },
    notifyIntrinsicHeight() { measure(); },
  };
  Object.defineProperty(window, 'openai', {value:Object.freeze(api), configurable:false, writable:false});
  window.addEventListener('message', event => {
    const value = event.data;
    if (event.source !== host || event.origin !== config.sourceOrigin || value?.instance !== config.instance) return;
    if (value.type === 'bridge-visualize-theme') applyTheme(value.theme === 'dark' ? 'dark' : 'light');
    if (value.type === 'bridge-visualize-labels') {
      labels = value.labels || {};
      for (const update of languageLabels) update(labels);
    }
    if (value.type === 'bridge-visualize-state-result') {
      const request = pending.get(value.requestId);
      if (!request) return;
      pending.delete(value.requestId); clearTimeout(request.timer);
      if (value.ok) { state = request.saved; window.dispatchEvent(new CustomEvent('openai:set_globals', {detail:{globals:{widgetState:state}}})); request.resolve(); }
      else request.reject(Error('Unable to persist widget state'));
    }
  });
  applyTheme(config.theme);
  let lastHeight = 0, scheduled = false;
  function measure() {
    if (scheduled) return;
    scheduled = true;
    requestAnimationFrame(() => {
      scheduled = false;
      const root = document.getElementById('bridge-visualize-root');
      if (!root) return;
      const height = Math.ceil(Math.max(root.getBoundingClientRect().height, root.scrollHeight));
      if (height !== lastHeight) { lastHeight = height; send({type:'bridge-visualize-resize', height}); }
    });
  }

  const groups = new Set();
  let designPanel, designGroups, designsRoot;
  function colorValue(value) {
    if (typeof value !== 'string') return '';
    if (/^#[\da-f]{3}$/i.test(value)) return '#' + [...value.slice(1)].map(digit => digit.repeat(2)).join('');
    return /^#[\da-f]{6}$/i.test(value) ? value : '';
  }
  function designButton() {
    const button = document.createElement('button');
    button.type = 'button';
    return button;
  }
  function syncDesignPanel() {
    if (!designsRoot || !groups.size && !designPanel) return;
    if (!designPanel) mountDesignPanel();
    let visible = false;
    for (const group of groups) {
      if (!group.element.isConnected) designGroups.append(group.element);
      group.element.hidden = !designsRoot.contains(group.container) || !!group.container.closest('[hidden]');
      visible ||= !group.element.hidden;
    }
    designPanel.hidden = !visible;
  }
  function mountDesignPanel() {
    designPanel = document.createElement('details');
    designPanel.className = 'bridge-viz-design-panel';
    const heading = document.createElement('summary'), reset = designButton();
    designGroups = document.createElement('div');
    const actions = document.createElement('div');
    actions.className = 'bridge-viz-design-actions';
    actions.append(reset);
    designPanel.append(heading, designGroups, actions);
    localize(value => {
      heading.textContent = value.controls || 'Design controls';
      reset.textContent = value.reset || 'Reset controls';
    });
    const visibleGroups = () => [...groups].filter(group => !group.element.hidden);
    reset.onclick = () => {
      for (const group of visibleGroups()) {
        for (const binding of group.bindings) {
          binding.object[binding.property] = binding.initial;
          binding.updateInput();
        }
        group.onChange();
      }
    };
    if (config.canCompose) {
      const note = document.createElement('textarea'), review = designButton();
      note.rows = 2;
      note.maxLength = 10000;
      review.disabled = true;
      note.oninput = () => { review.disabled = !note.value.trim(); };
      review.onclick = async () => {
        const prompt = [note.value.trim()];
        for (const group of visibleGroups()) {
          const changes = group.bindings
            .filter(binding => binding.object[binding.property] !== binding.initial)
            .map(binding => binding.label + ' = ' + binding.displayValue());
          if (changes.length) prompt.push([group.title, ...changes].filter(Boolean).join('\n'));
        }
        // 기존 확인 UI에서 사용자가 선택하면 입력창에 초안을 추가한다.
        await api.sendFollowUpMessage({prompt:prompt.join('\n\n').slice(0, 10000)});
      };
      localize(value => {
        note.placeholder = value.feedback || 'Describe a change…';
        note.setAttribute('aria-label', note.placeholder);
        review.textContent = value.review || 'Review change request';
      });
      actions.append(note, review);
    }
    designsRoot.append(designPanel);
  }

  // 시안의 스크립트가 먼저 등록할 수 있도록 HTML을 그리기 전에 제공한다.
  class Tweak {
    #group;
    constructor({container, onChange} = {}) {
      if (container instanceof Element && typeof onChange === 'function')
        this.#group = {container, onChange, bindings:[]};
    }
    get supported() { return !!this.#group; }
    addSlider(object, property, options) { return this.#bind('range', object, property, options); }
    addColorPicker(object, property, options) { return this.#bind('color', object, property, options); }
    addToggle(object, property, options) { return this.#bind('checkbox', object, property, options); }
    addSelect(object, property, options) { return this.#bind('select', object, property, options); }
    dispose() {
      const group = this.#group;
      if (!group) return;
      groups.delete(group);
      group.element?.remove();
      this.#group = undefined;
      syncDesignPanel();
    }
    #bind(kind, object, property, options = {}) {
      const group = this.#group;
      if (!group || !object || typeof object !== 'object' || typeof property !== 'string' ||
          !Object.hasOwn(object, property) || group.bindings.length >= 12 ||
          group.bindings.some(binding => binding.object === object && binding.property === property)) return this;
      const initial = object[property];
      const input = document.createElement(kind === 'select' ? 'select' : 'input');
      if (kind !== 'select') input.type = kind;
      if (kind === 'range') {
        const {min, max, step = 1} = options;
        if (![initial, min, max, step].every(Number.isFinite) || min > max || initial < min || initial > max || step <= 0) return this;
        Object.assign(input, {min, max, step});
      } else if (kind === 'checkbox' && typeof initial !== 'boolean') return this;
      else if (kind === 'color' && !colorValue(initial)) return this;
      else if (kind === 'select') {
        if (!Array.isArray(options.options)) return this;
        for (const choice of options.options.slice(0, 12)) {
          const {value, label} = typeof choice === 'string' ? {value:choice, label:choice} : choice || {};
          if (typeof value === 'string' && typeof label === 'string') input.add(new Option(label, value));
        }
        if (typeof initial !== 'string' || ![...input.options].some(option => option.value === initial)) return this;
      }
      if (!group.element) {
        group.title = group.container.getAttribute('aria-label') || group.container.closest('[data-variant]')?.dataset.variant;
        group.element = document.createElement('fieldset');
        if (group.title) {
          const legend = document.createElement('legend');
          legend.textContent = group.title;
          group.element.append(legend);
        }
        groups.add(group);
      }
      const row = document.createElement('label'), caption = document.createElement('span');
      const label = options.label || property, unit = options.unit ? ' ' + options.unit : '';
      caption.textContent = label;
      const output = kind === 'range' ? document.createElement('output') : null;
      const displayValue = () => String(object[property]) + unit;
      const updateInput = () => {
        if (kind === 'checkbox') input.checked = object[property];
        else input.value = kind === 'color' ? colorValue(object[property]) : object[property];
        if (output) output.textContent = displayValue();
      };
      group.bindings.push({object, property, initial, label, displayValue, updateInput});
      input.oninput = () => {
        object[property] = kind === 'checkbox' ? input.checked : kind === 'range' ? input.valueAsNumber : input.value;
        updateInput();
        group.onChange();
      };
      input.setAttribute('aria-label', label);
      row.append(caption, input);
      if (output) { output.setAttribute('aria-hidden', 'true'); row.append(output); }
      group.element.append(row);
      updateInput();
      syncDesignPanel();
      return this;
    }
  }
  window.Tweak = Tweak;

  function mountCarousel(carousel) {
    const variants = [...carousel.children].filter(child => child.dataset.variant?.trim());
    if (variants.length < 2) return;
    const navigation = document.createElement('div'), picker = document.createElement('select'), count = document.createElement('span');
    const back = designButton(), next = designButton();
    navigation.className = 'bridge-viz-variants';
    back.textContent = '‹';
    next.textContent = '›';
    count.setAttribute('aria-live', 'polite');
    localize(value => {
      back.setAttribute('aria-label', carousel.dataset.previousLabel || value.previous || 'Previous design');
      next.setAttribute('aria-label', carousel.dataset.nextLabel || value.next || 'Next design');
      picker.setAttribute('aria-label', carousel.getAttribute('aria-label') || value.pick || 'Select design');
    });
    for (const [index, variant] of variants.entries()) picker.add(new Option(variant.dataset.variant, index));
    let selected = Math.max(0, variants.findIndex(variant => !variant.hidden));
    function show(index) {
      selected = index;
      variants.forEach((variant, position) => { variant.hidden = position !== selected; });
      picker.selectedIndex = selected;
      count.textContent = (selected + 1) + ' / ' + variants.length;
      back.disabled = selected === 0;
      next.disabled = selected === variants.length - 1;
      syncDesignPanel();
    }
    picker.onchange = () => show(picker.selectedIndex);
    back.onclick = () => show(selected - 1);
    next.onclick = () => show(selected + 1);
    navigation.append(back, count, picker, next);
    carousel.append(navigation);
    show(selected);
  }

  function ready() {
    const root = document.getElementById('bridge-visualize-root');
    designsRoot = root;
    for (const carousel of root.querySelectorAll('.viz-carousel')) mountCarousel(carousel);
    syncDesignPanel();
    new ResizeObserver(measure).observe(root);
    new MutationObserver(measure).observe(root, {childList:true, subtree:true, attributes:true, characterData:true});
    measure(); send({type:'bridge-visualize-mounted'});
    const icons = document.createElement('script');
    icons.src = 'https://unpkg.com/lucide@1.17.0/dist/umd/lucide.js';
    icons.onload = () => window.lucide?.createIcons({attrs:{width:16, height:16}});
    icons.onerror = () => { icons.remove(); };
    if (root.querySelector('[data-lucide]')) document.head.append(icons);
  }
  document.addEventListener('click', event => {
    const tab = event.target.closest('[role="tab"]');
    if (!tab || tab.disabled || tab.getAttribute('aria-disabled') === 'true') return;
    const list = tab.closest('[role="tablist"]');
    if (!list) return;
    for (const item of list.querySelectorAll('[role="tab"]')) {
      const active = item === tab;
      item.classList.toggle('active', active); item.setAttribute('aria-selected', String(active));
      const panel = document.getElementById(item.getAttribute('aria-controls'));
      if (panel) panel.hidden = !active && item.getAttribute('aria-controls') !== tab.getAttribute('aria-controls');
    }
  });
  let tooltip, trigger;
  function hideTooltip() {
    if (trigger && tooltip) {
      const ids = (trigger.getAttribute('aria-describedby') || '').split(/\s+/).filter(id => id && id !== tooltip.id);
      if (ids.length) trigger.setAttribute('aria-describedby', ids.join(' ')); else trigger.removeAttribute('aria-describedby');
    }
    tooltip?.remove(); tooltip = trigger = null;
  }
  function showTooltip(target) {
    const next = target.closest?.('[data-tooltip]');
    if (next === trigger) return;
    hideTooltip();
    if (!next || !next.dataset.tooltip) return;
    trigger = next; tooltip = document.createElement('div');
    tooltip.id = 'bridge-viz-tooltip'; tooltip.className = 'tooltip'; tooltip.setAttribute('role', 'tooltip');
    tooltip.textContent = next.dataset.tooltip; document.body.append(tooltip);
    trigger.setAttribute('aria-describedby', [trigger.getAttribute('aria-describedby'), tooltip.id].filter(Boolean).join(' '));
    const bounds = trigger.getBoundingClientRect(), tip = tooltip.getBoundingClientRect();
    tooltip.style.left = Math.max(4, Math.min(innerWidth - tip.width - 4, bounds.left + (bounds.width - tip.width) / 2)) + 'px';
    tooltip.style.top = Math.max(4, bounds.top - tip.height - 5) + 'px';
  }
  document.addEventListener('pointerover', event => showTooltip(event.target));
  document.addEventListener('pointerout', hideTooltip);
  document.addEventListener('focusin', event => showTooltip(event.target));
  document.addEventListener('focusout', hideTooltip);
  document.addEventListener('keydown', event => {
    if (event.key === 'Escape') { hideTooltip(); send({type:'bridge-visualize-escape'}); }
  });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', ready, {once:true}); else ready();
})();
