/* Mavie TV — ES2018 / ES5-Safe 2D Spatial Navigation & Back Stack Engine
 * Handles D-Pad Arrow keys, Enter/OK, Tizen Back (10009), LG webOS Back (461),
 * Escape (27), media keys, channel zapping, and Samsung Seller Office Exit flow.
 */
(function (root) {
  'use strict';

  var KEYS = {
    LEFT: 37,
    UP: 38,
    RIGHT: 39,
    DOWN: 40,
    ENTER: 13,
    ESC: 27,
    BACKSPACE: 8,
    TIZEN_BACK: 10009,
    WEBOS_BACK: 461,
    MEDIA_PLAY_PAUSE: 10252,
    MEDIA_PLAY: 415,
    MEDIA_PAUSE: 19,
    MEDIA_STOP: 413,
    MEDIA_REWIND: 412,
    MEDIA_FF: 417,
    CHANNEL_UP: 427,
    CHANNEL_DOWN: 428,
    COLOR_RED: 403,
    COLOR_GREEN: 404,
    COLOR_YELLOW: 405,
    COLOR_BLUE: 406
  };

  function isBackKey(keyCode, keyName) {
    if (keyCode === KEYS.TIZEN_BACK || keyCode === KEYS.WEBOS_BACK || keyCode === KEYS.ESC) {
      return true;
    }
    if (keyName === 'Escape' || keyName === 'Back' || keyName === 'GoBack' || keyName === 'XF86Back') {
      return true;
    }
    return false;
  }

  function findBestCandidate(originRect, candidates, direction) {
    var ox = originRect.left + originRect.width / 2;
    var oy = originRect.top + originRect.height / 2;
    var best = null;
    var bestScore = Infinity;
    var i, item, rect, cx, cy, dx, dy, primary, secondary, score;

    for (i = 0; i < candidates.length; i++) {
      item = candidates[i];
      rect = item.rect;
      if (!rect || rect.width <= 0 || rect.height <= 0) continue;
      cx = rect.left + rect.width / 2;
      cy = rect.top + rect.height / 2;
      dx = cx - ox;
      dy = cy - oy;

      if (direction === 'left' && dx >= -4) continue;
      if (direction === 'right' && dx <= 4) continue;
      if (direction === 'up' && dy >= -4) continue;
      if (direction === 'down' && dy <= 4) continue;

      if (direction === 'left' || direction === 'right') {
        primary = Math.abs(dx);
        secondary = Math.abs(dy);
        // Prefer elements whose vertical spans overlap the origin
        var vOverlap = !(rect.bottom < originRect.top || rect.top > originRect.bottom);
        score = primary + secondary * (vOverlap ? 1.35 : 3.2);
      } else {
        primary = Math.abs(dy);
        secondary = Math.abs(dx);
        var hOverlap = !(rect.right < originRect.left || rect.left > originRect.right);
        score = primary + secondary * (hOverlap ? 1.35 : 2.8);
      }

      if (score < bestScore) {
        bestScore = score;
        best = item.el;
      }
    }
    return best;
  }

  function createBackStack(onRootBack) {
    var stack = [];
    return {
      push: function (handler) {
        if (typeof handler === 'function') {
          stack.push(handler);
        }
      },
      pop: function () {
        if (stack.length > 0) {
          return stack.pop();
        }
        return null;
      },
      clear: function () {
        stack.length = 0;
      },
      size: function () {
        return stack.length;
      },
      triggerBack: function () {
        while (stack.length > 0) {
          var fn = stack.pop();
          if (typeof fn === 'function') {
            var handled = fn();
            if (handled !== false) return 'popped';
          }
        }
        if (typeof onRootBack === 'function') {
          onRootBack();
          return 'root';
        }
        return 'none';
      }
    };
  }

  function isElementVisible(el) {
    if (!el || el.disabled) return false;
    if (el.hidden) return false;
    // Fast path for real browsers / Tizen Chromium M69: avoid O(depth) getComputedStyle per card.
    if (typeof el.offsetWidth === 'number' && typeof el.offsetHeight === 'number') {
      if (el.offsetWidth === 0 && el.offsetHeight === 0) return false;
      if (el.offsetParent === null && el.tagName !== 'BODY') {
        var st = root.getComputedStyle ? root.getComputedStyle(el) : null;
        if (!st || st.position !== 'fixed' || st.display === 'none' || st.visibility === 'hidden') {
          return false;
        }
      }
      return true;
    }
    var node = el;
    while (node && node.nodeType === 1) {
      if (node.hidden || (node.getAttribute && node.getAttribute('hidden') !== null)) return false;
      node = node.parentNode;
    }
    var r = el.getBoundingClientRect ? el.getBoundingClientRect() : null;
    return !!(r && r.width > 0 && r.height > 0);
  }

  function isScrollContainer(el) {
    if (!el || !el.classList) return false;
    return el.classList.contains('tv-rail-row')
      || el.classList.contains('tv-content')
      || el.classList.contains('tv-episode-list')
      || el.classList.contains('tv-nav')
      || el.classList.contains('tv-modal');
  }

  function scrollIntoCenter(el) {
    if (!el || !el.parentNode) return;
    var parent = el.parentNode;
    var eRect = null;
    while (parent && parent !== document.body && parent.nodeType === 1) {
      if (isScrollContainer(parent)) {
        var canX = parent.scrollWidth > parent.clientWidth + 2;
        var canY = parent.scrollHeight > parent.clientHeight + 2;
        if (canX || canY) {
          var pRect = parent.getBoundingClientRect();
          if (!eRect) eRect = el.getBoundingClientRect();
          if (canX) {
            var deltaX = (eRect.left + eRect.width / 2) - (pRect.left + pRect.width / 2);
            if (Math.abs(deltaX) > 24) {
              parent.scrollLeft = Math.max(0, Math.round(parent.scrollLeft + deltaX));
              eRect = null;
            }
          }
          if (canY) {
            if (!eRect) eRect = el.getBoundingClientRect();
            var deltaY = (eRect.top + eRect.height / 2) - (pRect.top + pRect.height / 2);
            if (Math.abs(deltaY) > 24) {
              parent.scrollTop = Math.max(0, Math.round(parent.scrollTop + deltaY));
              eRect = null;
            }
          }
        }
      }
      parent = parent.parentNode;
    }
  }

  var state = {
    current: null,
    scopeRoot: null,
    mediaHandler: null,
    backStack: null,
    initialized: false
  };

  function getActiveScope() {
    if (state.scopeRoot && isElementVisible(state.scopeRoot)) {
      return state.scopeRoot;
    }
    if (typeof document === 'undefined') return null;
    // Automatically prioritize open overlays/modals/player
    var priorityIds = ['tvPlayerLayer', 'tvExitModal', 'tvPairModal', 'tvDetailModal'];
    var i, layer;
    for (i = 0; i < priorityIds.length; i++) {
      layer = document.getElementById(priorityIds[i]);
      if (layer && !layer.hidden) return layer;
    }
    return document.getElementById('tvApp') || document.body;
  }

  function getFocusables(scope) {
    if (!scope || !scope.querySelectorAll) return [];
    var raw = scope.querySelectorAll('[data-tv-focusable="true"]');
    var out = [];
    var i;
    for (i = 0; i < raw.length; i++) {
      if (isElementVisible(raw[i])) out.push(raw[i]);
    }
    return out;
  }

  function focusElement(el) {
    if (!el) return false;
    if (state.current && state.current !== el && state.current.classList) {
      state.current.classList.remove('tv-focused');
    }
    state.current = el;
    if (el.classList) {
      el.classList.add('tv-focused');
    }
    if (typeof el.focus === 'function') {
      try {
        el.focus({ preventScroll: true });
      } catch (err) {
        try { el.focus(); } catch (err2) {}
      }
    }
    scrollIntoCenter(el);
    return true;
  }

  function focusFirst(scope) {
    var rootEl = scope || getActiveScope();
    var list = getFocusables(rootEl);
    if (list.length > 0) {
      return focusElement(list[0]);
    }
    return false;
  }

  function move(direction) {
    var scope = getActiveScope();
    var list = getFocusables(scope);
    if (list.length === 0) return false;

    if (!state.current || !isElementVisible(state.current) || list.indexOf(state.current) === -1) {
      return focusElement(list[0]);
    }

    // Optional explicit directional hint attribute
    var hintAttr = 'data-tv-' + direction;
    var hintId = state.current.getAttribute ? state.current.getAttribute(hintAttr) : null;
    if (hintId && typeof document !== 'undefined') {
      var hinted = document.getElementById(hintId);
      if (hinted && isElementVisible(hinted)) {
        return focusElement(hinted);
      }
    }

    var originRect = state.current.getBoundingClientRect();
    var candidates = [];
    var i, el;
    for (i = 0; i < list.length; i++) {
      el = list[i];
      if (el === state.current) continue;
      candidates.push({ el: el, rect: el.getBoundingClientRect() });
    }

    var next = findBestCandidate(originRect, candidates, direction);
    if (next) {
      return focusElement(next);
    }
    return false;
  }

  function init(options) {
    var opts = options || {};
    state.backStack = createBackStack(opts.onRootBack);
    state.mediaHandler = opts.onMediaKey || null;

    if (state.initialized || typeof document === 'undefined') return;
    state.initialized = true;

    document.addEventListener('keydown', function (event) {
      var code = event.keyCode || event.which || 0;
      var key = event.key || '';
      var activeTag = document.activeElement ? document.activeElement.tagName : '';
      var inTextField = (activeTag === 'INPUT' || activeTag === 'TEXTAREA');

      if (isBackKey(code, key) || (code === KEYS.BACKSPACE && !inTextField)) {
        event.preventDefault();
        state.backStack.triggerBack();
        return;
      }

      // Forward TV media & channel keys
      if (
        code === KEYS.MEDIA_PLAY_PAUSE ||
        code === KEYS.MEDIA_PLAY ||
        code === KEYS.MEDIA_PAUSE ||
        code === KEYS.MEDIA_STOP ||
        code === KEYS.MEDIA_REWIND ||
        code === KEYS.MEDIA_FF ||
        code === KEYS.CHANNEL_UP ||
        code === KEYS.CHANNEL_DOWN ||
        code === KEYS.COLOR_RED ||
        code === KEYS.COLOR_GREEN ||
        code === KEYS.COLOR_YELLOW ||
        code === KEYS.COLOR_BLUE
      ) {
        if (typeof state.mediaHandler === 'function') {
          var consumed = state.mediaHandler(code, event);
          if (consumed) {
            event.preventDefault();
            return;
          }
        }
      }

      // Let left/right move cursor inside focused text inputs unless user moves up/down
      if (inTextField && (code === KEYS.LEFT || code === KEYS.RIGHT)) {
        return;
      }

      if (code === KEYS.LEFT) {
        event.preventDefault();
        move('left');
      } else if (code === KEYS.RIGHT) {
        event.preventDefault();
        move('right');
      } else if (code === KEYS.UP) {
        event.preventDefault();
        move('up');
      } else if (code === KEYS.DOWN) {
        event.preventDefault();
        move('down');
      } else if (code === KEYS.ENTER) {
        if (state.current && !inTextField) {
          event.preventDefault();
          if (typeof state.current.click === 'function') {
            state.current.click();
          }
        }
      }
    });

    var lastMouseX = -1;
    var lastMouseY = -1;
    document.addEventListener('mouseover', function (event) {
      if (event.clientX === lastMouseX && event.clientY === lastMouseY) return;
      lastMouseX = event.clientX;
      lastMouseY = event.clientY;
      var node = event.target;
      while (node && node !== document.body && node.nodeType === 1) {
        if (node.getAttribute && node.getAttribute('data-tv-focusable') === 'true') {
          if (node !== state.current && isElementVisible(node)) {
            focusElement(node);
          }
          break;
        }
        node = node.parentNode;
      }
    });
  }

  var api = {
    KEYS: KEYS,
    isBackKey: isBackKey,
    findBestCandidate: findBestCandidate,
    createBackStack: createBackStack,
    init: init,
    move: move,
    focusElement: focusElement,
    focusFirst: focusFirst,
    setScope: function (el) { state.scopeRoot = el || null; },
    getCurrent: function () { return state.current; },
    pushBack: function (fn) { if (state.backStack) state.backStack.push(fn); },
    popBack: function () { return state.backStack ? state.backStack.pop() : null; },
    triggerBack: function () { return state.backStack ? state.backStack.triggerBack() : 'none'; }
  };

  root.MavieSpatial = api;
  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  }
})(typeof window !== 'undefined' ? window : this);
