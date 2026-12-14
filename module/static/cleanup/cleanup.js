/* Channel Cleanup dashboard - vanilla JS + Layui globals.
 *
 * Depends only on Layui (layui / layer / table / element / form), loaded by
 * cleanup.html before this file. No other runtime dependencies.
 *
 * Core concepts:
 *  - SELECTION is PER-TAB. `selections[tab]` is a Map<channel_id, {chat_id,
 *    title}>. The footer count and the bulk action bar always reflect the
 *    CURRENT tab only, so it is unambiguous which tab is driving Leave/Archive/
 *    Mute/Prune. Switching tabs swaps which Map is shown; it never merges them.
 *  - Every channel row also has its OWN action buttons on the far right, so you
 *    can act on a single channel without using the selection at all.
 *  - The "Duplicate channels" tab renders a grouped containment tree: a keeper
 *    you keep, with the redundant channels nested beneath it.
 *  - Layui's paging footer is localised to English after every render.
 */

layui.use(['table', 'element', 'form', 'layer'], function () {
  var table = layui.table;
  var element = layui.element;
  var layer = layui.layer;
  var $ = layui.$;

  // ---------------------------------------------------------------------------
  // Per-tab selection state
  // ---------------------------------------------------------------------------
  var currentTab = 'search';
  var selections = {};            // tab -> Map(String(id) -> {chat_id, title})
  var titleCache = {};            // String(id) -> title (for result dialogs)

  var TAB_LABELS = {
    search: 'Search', overlap: 'Duplicate channels', subsets: 'Subsets',
    inactive: 'Inactive', storage: 'Storage', unread: 'Unread',
    dead: 'Dead / Expired'
  };

  function selFor(tab) {
    if (!selections[tab]) selections[tab] = new Map();
    return selections[tab];
  }
  function curSel() { return selFor(currentTab); }

  // ---------------------------------------------------------------------------
  // Small helpers
  // ---------------------------------------------------------------------------

  function esc(s) {
    if (s === null || s === undefined) return '';
    return String(s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function rememberTitle(id, title) {
    if (id === null || id === undefined) return;
    if (title) titleCache[String(id)] = title;
  }

  // Title may be empty -> fall back to channel id.
  function titleOf(row) {
    var t = row.title || row.channel_title || row.subset_title || row.superset_title;
    if (t) return t;
    var id = row.channel_id != null ? row.channel_id
      : (row.chat_id != null ? row.chat_id : row.subset_id);
    return String(id);
  }

  function pct(frac) {
    var n = Number(frac);
    if (!isFinite(n)) return '<span class="pct pct-low">—</span>';
    var v = (n * 100);
    var cls = v >= 80 ? 'pct-high' : (v >= 40 ? 'pct-mid' : 'pct-low');
    return '<span class="pct ' + cls + '">' + v.toFixed(0) + '%</span>';
  }

  function pctNum(frac) {
    var n = Number(frac);
    if (!isFinite(n)) return 0;
    return Math.max(0, Math.min(100, n * 100));
  }

  function num(v) {
    if (v === null || v === undefined || v === '') return '—';
    return v;
  }

  function fmtInt(v) {
    var n = Number(v);
    if (!isFinite(n)) return '—';
    return n.toLocaleString();
  }

  // Human elapsed time since an ISO timestamp, e.g. "3m 12s" / "1h 4m".
  function elapsedSince(iso) {
    if (!iso) return '';
    var t = new Date(iso).getTime();
    if (isNaN(t)) return '';
    var secs = Math.max(0, Math.floor((Date.now() - t) / 1000));
    var h = Math.floor(secs / 3600);
    var m = Math.floor((secs % 3600) / 60);
    var s = secs % 60;
    if (h) return h + 'h ' + m + 'm';
    if (m) return m + 'm ' + s + 's';
    return s + 's';
  }

  function fmtDate(v) {
    if (!v) return '—';
    var d;
    if (typeof v === 'number') {
      d = new Date(v < 1e12 ? v * 1000 : v);
    } else {
      d = new Date(v);
    }
    if (isNaN(d.getTime())) return esc(String(v));
    return d.toLocaleString();
  }

  // ---------------------------------------------------------------------------
  // Layui paging -> English. Layui ships Chinese labels; translate after render.
  // ---------------------------------------------------------------------------

  function pageOpts(len, limit) {
    limit = limit || 50;
    if (len <= limit) return false;
    return {
      limit: limit,
      limits: [limit, limit * 2, limit * 4],
      first: 'First', last: 'Last', prev: 'Prev', next: 'Next',
      layout: ['count', 'prev', 'page', 'next', 'limit', 'skip']
    };
  }

  function localizePaging($container) {
    $container.find('.layui-laypage').each(function () {
      var $p = $(this);
      $p.find('.layui-laypage-count').each(function () {
        var m = (this.textContent || '').match(/\d+/);
        if (m) this.textContent = ' ' + m[0] + ' total ';
      });
      $p.find('.layui-laypage-limits option').each(function () {
        var m = (this.textContent || '').match(/\d+/);
        if (m) this.textContent = m[0] + ' / page';
      });
      $p.find('.layui-laypage-skip').contents().each(function () {
        if (this.nodeType === 3) { // text node: "到第" + input + "页"
          this.textContent = this.textContent
            .replace('到第', ' Go to ')
            .replace('页', '');
        }
      });
      $p.find('.layui-laypage-skip button').each(function () {
        if ((this.textContent || '').indexOf('确定') >= 0) this.textContent = 'Go';
      });
    });
  }

  // ---------------------------------------------------------------------------
  // API layer (fetch + session cookie + JSON)
  // ---------------------------------------------------------------------------

  function api(url, opts) {
    opts = opts || {};
    var init = {
      method: opts.method || 'GET',
      credentials: 'same-origin',
      headers: { 'Accept': 'application/json' }
    };
    if (opts.body !== undefined) {
      init.headers['Content-Type'] = 'application/json';
      init.body = JSON.stringify(opts.body);
    }
    return fetch(url, init).then(function (resp) {
      if (!resp.ok) {
        return resp.text().then(function (txt) {
          var msg = 'HTTP ' + resp.status;
          if (txt) msg += ': ' + txt.slice(0, 200);
          throw new Error(msg);
        });
      }
      return resp.json();
    });
  }

  function showError(prefix, err) {
    var msg = (err && err.message) ? err.message : String(err);
    layer.msg(prefix + ': ' + msg, { icon: 2, time: 4000 });
  }

  // ---------------------------------------------------------------------------
  // Selection management (scoped to the current tab)
  // ---------------------------------------------------------------------------

  function selectChannel(id, title) {
    if (id === null || id === undefined) return;
    rememberTitle(id, title);
    curSel().set(String(id), { chat_id: id, title: title || String(id) });
    refreshSelCount();
  }

  function deselectChannel(id) {
    curSel().delete(String(id));
    refreshSelCount();
  }

  function isSelected(id) {
    return curSel().has(String(id));
  }

  function clearSelection() {
    curSel().clear();
    refreshSelCount();
    $('.cleanup-wrap input.row-select').each(function () { this.checked = false; });
    $('tr.row-selected').removeClass('row-selected');
  }

  function selectedIds() {
    var ids = [];
    curSel().forEach(function (v) { ids.push(v.chat_id); });
    return ids;
  }

  function refreshSelCount() {
    var n = curSel().size;
    $('#sel-count').text(n);
    $('#sel-tab').text(TAB_LABELS[currentTab] || currentTab);
    var bar = $('#actionbar');
    bar.toggleClass('no-selection', n === 0);
    // Search has no selectable rows -> hide the bulk bar entirely there.
    bar.toggleClass('bar-hidden', currentTab === 'search');
  }

  function selectCellHtml(id, title, preChecked) {
    rememberTitle(id, title);
    var checked = (preChecked || isSelected(id)) ? ' checked' : '';
    return '<div class="sel-cell">'
      + '<input type="checkbox" class="row-select" '
      + 'data-id="' + esc(id) + '" '
      + 'data-title="' + esc(title) + '"' + checked + '>'
      + '</div>';
  }

  function bindRowSelection($container) {
    $container.off('change.cleanupSel').on('change.cleanupSel', 'input.row-select', function () {
      var id = this.getAttribute('data-id');
      var title = this.getAttribute('data-title');
      var $tr = $(this).closest('tr');
      if (this.checked) {
        selectChannel(id, title);
        $tr.addClass('row-selected');
      } else {
        deselectChannel(id);
        $tr.removeClass('row-selected');
      }
    });
  }

  function syncCheckboxes($container) {
    $container.find('input.row-select').each(function () {
      var id = this.getAttribute('data-id');
      var title = this.getAttribute('data-title');
      var $tr = $(this).closest('tr');
      if (this.checked) {
        selectChannel(id, title);
        $tr.addClass('row-selected');
      } else if (isSelected(id)) {
        this.checked = true;
        $tr.addClass('row-selected');
      } else {
        $tr.removeClass('row-selected');
      }
    });
    refreshSelCount();
  }

  // ---------------------------------------------------------------------------
  // Per-row action buttons (far right of every channel table)
  // ---------------------------------------------------------------------------

  function rowActionsHtml(id, title, opts) {
    opts = opts || {};
    rememberTitle(id, title);
    var attrs = 'data-rowact data-id="' + esc(id) + '" data-title="' + esc(title) + '"';
    var leavePrune = opts.leavePrune
      ? '<button class="layui-btn layui-btn-xs layui-btn-danger" ' + attrs + ' data-act="leaveprune" title="Leave on Telegram AND remove from local index">Leave+Prune</button>'
      : '';
    return '<div class="row-actions">'
      + '<button class="layui-btn layui-btn-xs layui-btn-danger" ' + attrs + ' data-act="leave" title="Leave this channel">Leave</button>'
      + '<button class="layui-btn layui-btn-xs layui-btn-primary" ' + attrs + ' data-act="archive" title="Archive">Archive</button>'
      + '<button class="layui-btn layui-btn-xs layui-btn-primary" ' + attrs + ' data-act="mute" title="Mute">Mute</button>'
      + '<button class="layui-btn layui-btn-xs layui-btn-warm" ' + attrs + ' data-act="prune" title="Prune from local index only">Prune</button>'
      + leavePrune
      + '</div>';
  }

  function actionCol(getId, getTitle, opts) {
    opts = opts || {};
    return {
      field: 'act', title: 'Actions', width: opts.leavePrune ? 330 : 230,
      align: 'left', fixed: 'right',
      templet: function (d) {
        return rowActionsHtml(getId(d), getTitle(d), opts);
      }
    };
  }

  function rowAction(act, id, title) {
    var name = title || String(id);
    if (act === 'leave') {
      confirmThen('Leave "' + name + '"? This is IRREVERSIBLE for private channels.',
        function () { doLeave([id], [id]); });
    } else if (act === 'prune') {
      confirmThen('Prune "' + name + '" from the local index? '
        + 'This removes local search data only and does NOT leave the channel.',
        function () { doPrune([id], [id]); });
    } else if (act === 'leaveprune') {
      confirmThen('Leave "' + name + '" on Telegram AND prune it from the local index? '
        + 'Leaving is IRREVERSIBLE for private channels; the local index entry is also deleted. '
        + '(If you are already removed from a dead channel, it is still pruned.)',
        function () { doLeavePrune([id], [id]); });
    } else if (act === 'archive') {
      doArchive([id], [id]);
    } else if (act === 'mute') {
      doMute([id], [id]);
    }
  }

  // ---------------------------------------------------------------------------
  // Generic Layui table renderer with consistent post-render wiring
  // ---------------------------------------------------------------------------

  function renderTable(elemId, cols, data, opts) {
    opts = opts || {};
    var $container = $(elemId).parent();
    table.render($.extend({
      elem: elemId,
      data: data,
      page: pageOpts(data.length, 50),
      height: 'full-300',
      cols: [cols],
      text: { none: 'No channels found.' },
      done: function () {
        bindRowSelection($container);
        syncCheckboxes($container);
        localizePaging($container);
        if (opts.done) opts.done();
      }
    }, opts.tableExtra || {}));
  }

  // ---------------------------------------------------------------------------
  // Tab 1: Search
  // ---------------------------------------------------------------------------

  function runSearch() {
    var q = ($('#search-input').val() || '').trim();
    if (!q) {
      layer.msg('Enter a search term.', { icon: 0 });
      return;
    }
    $('#search-placeholder').hide();
    var loadIdx = layer.load(1);
    api('/api/cleanup/search?q=' + encodeURIComponent(q) + '&limit=40')
      .then(function (res) {
        layer.close(loadIdx);
        var rows = (res && res.results) || [];
        $('#search-placeholder')
          .toggle(rows.length === 0)
          .text(rows.length === 0 ? 'No matches for "' + q + '".' : '');
        renderSearchTable(rows);
      })
      .catch(function (err) {
        layer.close(loadIdx);
        showError('Search failed', err);
      });
  }

  function renderSearchTable(rows) {
    var cols = [
      { field: 'channel_title', title: 'Channel', width: 180, templet: function (d) {
        return esc(titleOf({ channel_title: d.channel_title, channel_id: d.channel_id }));
      } },
      { field: 'date', title: 'Date', width: 160, templet: function (d) {
        return fmtDate(d.date);
      } },
      { field: 'score', title: 'Score', width: 80, align: 'center', templet: function (d) {
        var v = Number(d.score);
        var disp = isFinite(v) ? (v <= 1 ? (v * 100).toFixed(0) : v.toFixed(0)) : '—';
        return '<span class="score-badge">' + disp + '%</span>';
      } },
      { field: 'media_type', title: 'Media', width: 110, templet: function (d) {
        return d.media_type ? '<span class="media-tag">' + esc(d.media_type) + '</span>' : '—';
      } },
      { field: 'text', title: 'Text / file', minWidth: 240, templet: function (d) {
        var preview = d.text || d.filename || '';
        return '<span class="text-preview" title="' + esc(preview) + '">' + esc(preview) + '</span>';
      } },
      { field: 'message_link', title: 'Link', width: 80, align: 'center', templet: function (d) {
        if (!d.message_link) return '—';
        return '<a class="cleanup-link" target="_blank" rel="noopener" href="'
          + esc(d.message_link) + '">open</a>';
      } }
    ];
    var $c = $('#tbl-search').parent();
    table.render({
      elem: '#tbl-search',
      data: rows,
      page: pageOpts(rows.length, 40),
      height: 'full-320',
      cols: [cols],
      text: { none: 'No matches.' },
      done: function () { localizePaging($c); }
    });
  }

  // ---------------------------------------------------------------------------
  // Tab 2: Duplicate channels -> grouped containment tree ("keepers")
  // ---------------------------------------------------------------------------

  // Palette for the keeper composition bar segments.
  var SEG_COLORS = ['#1E9FFF', '#5FB878', '#FFB800', '#FF5722', '#a233ff',
    '#16baaa', '#ff6f91', '#8d6e63'];

  function renderGroups(groups, res) {
    res = res || {};
    var $wrap = $('#overlap-groups');
    var threshold = res.threshold || 0.8;
    if (!groups.length) {
      $wrap.html('<div class="cleanup-empty">' + groupsEmptyMsg(res) + '</div>');
      return;
    }
    var thrTxt = Math.round(threshold * 100) + '%';
    var html = groups.map(function (g, gi) {
      return groupCardHtml(g, gi, thrTxt);
    }).join('');
    $wrap.html(html);
  }

  // Explain WHY the grouped view is empty: not computed yet, threshold too high,
  // or genuinely no significant duplication.
  function groupsEmptyMsg(res) {
    var thr = Math.round((res.threshold || 0.8) * 100);
    var pc = res.pair_count || 0;
    var mc = res.max_containment ? Math.round(res.max_containment * 100) : 0;
    if (pc === 0) {
      return 'No channel overlap has been computed yet. Click <b>Rebuild data</b> '
        + '(top-left), let it finish, then reload — or no channel pairs share at '
        + 'least the minimum number of messages (min_shared = ' + (res.min_shared || 5) + ').';
    }
    var msg = 'No channels are <b>≥' + thr + '%</b> contained in another right now. '
      + pc + ' overlapping channel pair(s) exist; the strongest containment found is <b>'
      + mc + '%</b>. ';
    if (mc < 25) {
      msg += 'Your channels don\'t heavily duplicate each other — there isn\'t much to consolidate.';
    } else if (mc < thr) {
      var suggest = Math.max(40, Math.floor(mc / 5) * 5);
      msg += 'Lower the threshold to about <b>' + suggest + '%</b> (left) and reload to see them.';
    } else {
      msg += 'Try reloading.';
    }
    return msg;
  }

  function groupCardHtml(g, gi, thrTxt) {
    var keeperName = esc(g.keeper_title || String(g.keeper_id));
    var direct = (g.covered || []).filter(function (n) { return n.depth === 1; });

    // Composition bar: each direct child's share of the keeper, as a stacked
    // bar. Segments can overlap in reality, so they're capped to 100% total and
    // labelled "approx".
    var segs = '';
    var acc = 0;
    direct.forEach(function (n, i) {
      var w = pctNum(n.share_of_keeper);
      if (acc + w > 100) w = Math.max(0, 100 - acc);
      acc += w;
      if (w <= 0) return;
      segs += '<span class="seg" style="width:' + w.toFixed(1) + '%;background:'
        + SEG_COLORS[i % SEG_COLORS.length] + ';" title="'
        + esc(n.title) + ': ' + Math.round(pctNum(n.share_of_keeper)) + '% of keeper">'
        + '</span>';
    });
    if (acc < 100) {
      segs += '<span class="seg seg-rest" style="width:' + (100 - acc).toFixed(1)
        + '%;" title="keeper-only / not mirrored (approx)"></span>';
    }

    var rows = (g.covered || []).map(function (n) {
      return coveredRowHtml(n);
    }).join('');

    return ''
      + '<div class="group-card" data-group="' + gi + '">'
      + '  <div class="group-head">'
      + '    <button type="button" class="group-toggle" data-group-toggle="' + gi + '">'
      + '      <i class="layui-icon layui-icon-down"></i></button>'
      + '    <div class="group-keeper">'
      + '      <div class="group-keeper-title">Keep: <b>' + keeperName + '</b>'
      + '        <span class="group-keeper-meta">' + num(g.keeper_count) + ' msgs</span></div>'
      + '      <div class="comp-bar" title="How much of the keeper each channel below also carries (approx)">'
      + segs + '</div>'
      + '    </div>'
      + '    <div class="group-summary">'
      + '      <span class="group-badge">leave ' + g.covered_count + '</span>'
      + '      <span class="group-sub">' + g.direct_count + ' direct · '
      + (g.covered_count - g.direct_count) + ' nested</span>'
      + '    </div>'
      + '    <div class="group-head-actions">'
      + '      <button class="layui-btn layui-btn-xs" data-group-select="' + gi + '">Select all</button>'
      + '      <button class="layui-btn layui-btn-xs layui-btn-danger" data-group-leave="' + gi + '">Leave all</button>'
      + '    </div>'
      + '  </div>'
      + '  <div class="group-body">'
      + '    <table class="covered-table"><tbody>' + rows + '</tbody></table>'
      + '  </div>'
      + '</div>';
  }

  function coveredRowHtml(n) {
    var name = esc(n.title || String(n.channel_id));
    var indent = Math.max(0, (n.depth || 1) - 1);
    var via = (n.depth > 1)
      ? '<span class="via">via ' + esc(n.parent_title || n.parent_id) + '</span>'
      : '';
    var barW = pctNum(n.contained).toFixed(0);
    var cls = pctNum(n.contained) >= 80 ? 'cont-high'
      : (pctNum(n.contained) >= 40 ? 'cont-mid' : 'cont-low');
    return ''
      + '<tr class="covered-row" data-depth="' + (n.depth || 1) + '">'
      + '  <td class="cov-name" style="padding-left:' + (10 + indent * 22) + 'px;">'
      + (indent ? '<span class="tree-elbow">└</span> ' : '')
      + name + ' ' + via + '</td>'
      + '  <td class="cov-bar-cell">'
      + '    <div class="cont-bar ' + cls + '" title="'
      + barW + '% of this channel is in ' + esc(n.parent_title || 'the keeper') + '">'
      + '      <span style="width:' + barW + '%;"></span>'
      + '      <em>' + barW + '% contained</em></div></td>'
      + '  <td class="cov-shared">' + num(n.shared) + ' shared</td>'
      + '  <td class="cov-count">' + num(n.count) + ' msgs</td>'
      + '  <td class="cov-actions">' + rowActionsHtml(n.channel_id, n.title) + '</td>'
      + '</tr>';
  }

  // Find a group's covered channels from the last render by reading the DOM
  // data attributes is brittle; instead keep the last payload around.
  var lastGroups = [];
  var groupsThresholdTouched = false;

  function loadGroupsCached() {
    var qs = '';
    var thrVal = $('#groups-threshold').val();
    if (thrVal !== '' && thrVal !== undefined) {
      var frac = Math.max(0.1, Math.min(1, Number(thrVal) / 100));
      if (isFinite(frac)) qs = '?min_overlap=' + frac;
    }
    var loadIdx = layer.load(1);
    api('/api/cleanup/groups' + qs)
      .then(function (res) {
        layer.close(loadIdx);
        lastGroups = (res && res.groups) || [];
        // On first load (user hasn't touched it), reflect the config default.
        if (!groupsThresholdTouched && res && res.threshold) {
          $('#groups-threshold').val(Math.round(res.threshold * 100));
        }
        renderGroups(lastGroups, res);
      })
      .catch(function (err) {
        layer.close(loadIdx);
        showError('Failed to load groups', err);
      });
  }

  // Raw pairs (legacy table), shown on demand behind the toggle.
  var pairsLoaded = false;
  function loadPairs() {
    var loadIdx = layer.load(1);
    api('/api/cleanup/overlap?min_shared=5')
      .then(function (res) {
        layer.close(loadIdx);
        pairsLoaded = true;
        var pairs = (res && res.pairs) || [];
        renderTable('#tbl-overlap', [
          { field: 'sel_a', title: 'A', width: 50, align: 'center', templet: function (d) {
            return selectCellHtml(d.channel_a, titleOf({ channel_id: d.channel_a, title: d.title_a }), false);
          } },
          { field: 'title_a', title: 'Title A', minWidth: 150, templet: function (d) {
            return esc(titleOf({ channel_id: d.channel_a, title: d.title_a }));
          } },
          { field: 'sel_b', title: 'B', width: 50, align: 'center', templet: function (d) {
            return selectCellHtml(d.channel_b, titleOf({ channel_id: d.channel_b, title: d.title_b }), false);
          } },
          { field: 'title_b', title: 'Title B', minWidth: 150, templet: function (d) {
            return esc(titleOf({ channel_id: d.channel_b, title: d.title_b }));
          } },
          { field: 'shared_exact', title: 'Shared', width: 90, sort: true, align: 'center' },
          { field: 'overlap_a_in_b', title: 'A in B', width: 80, align: 'center', templet: function (d) {
            return pct(d.overlap_a_in_b);
          } },
          { field: 'overlap_b_in_a', title: 'B in A', width: 80, align: 'center', templet: function (d) {
            return pct(d.overlap_b_in_a);
          } },
          { field: 'jaccard', title: 'Jaccard', width: 80, align: 'center', templet: function (d) {
            return pct(d.jaccard);
          } }
        ], pairs, {
          tableExtra: { initSort: { field: 'shared_exact', type: 'desc' } }
        });
      })
      .catch(function (err) {
        layer.close(loadIdx);
        showError('Failed to load overlap', err);
      });
  }

  // ---------------------------------------------------------------------------
  // Tab 3: Subsets (recommended)  -- pre-targets the SUBSET channel
  // ---------------------------------------------------------------------------

  function loadSubsets() {
    var loadIdx = layer.load(1);
    api('/api/cleanup/subsets')
      .then(function (res) {
        layer.close(loadIdx);
        var subs = (res && res.subsets) || [];
        renderTable('#tbl-subsets', [
          { field: 'sel', title: 'Leave', width: 64, align: 'center', templet: function (d) {
            return selectCellHtml(d.subset_id, titleOf({ channel_id: d.subset_id, title: d.subset_title }), true);
          } },
          { field: 'subset_title', title: 'Subset', minWidth: 160, templet: function (d) {
            return esc(titleOf({ channel_id: d.subset_id, title: d.subset_title }));
          } },
          { field: 'contained', title: 'Contained', width: 100, align: 'center', templet: function (d) {
            return pct(d.contained);
          } },
          { field: 'superset_title', title: 'Superset', minWidth: 160, templet: function (d) {
            return esc(titleOf({ channel_id: d.superset_id, title: d.superset_title }));
          } },
          { field: 'shared', title: 'Shared', width: 84, align: 'center', sort: true },
          { field: 'subset_count', title: 'Subset #', width: 92, align: 'center' },
          { field: 'superset_count', title: 'Superset #', width: 100, align: 'center' },
          actionCol(function (d) { return d.subset_id; },
            function (d) { return titleOf({ channel_id: d.subset_id, title: d.subset_title }); })
        ], subs);
      })
      .catch(function (err) {
        layer.close(loadIdx);
        showError('Failed to load subsets', err);
      });
  }

  // ---------------------------------------------------------------------------
  // Generic "channels list" tabs: inactive / storage / unread / dead
  // ---------------------------------------------------------------------------

  function loadChannelList(kind) {
    var url, cols;
    if (kind === 'inactive') {
      var months = parseInt($('#inactive-months').val(), 10) || 6;
      url = '/api/cleanup/inactive?months=' + months;
      cols = [
        channelSelCol(),
        channelTitleCol(),
        { field: 'last_message_date', title: 'Last message', width: 170, sort: true,
          templet: function (d) { return fmtDate(d.last_message_date); } },
        { field: 'days_inactive', title: 'Days inactive', width: 120, align: 'center', sort: true,
          templet: function (d) { return num(d.days_inactive); } },
        { field: 'message_count', title: 'Messages', width: 110, align: 'center', sort: true,
          templet: function (d) { return num(d.message_count); } },
        channelActionCol()
      ];
    } else if (kind === 'storage') {
      url = '/api/cleanup/storage';
      cols = [
        channelSelCol(),
        channelTitleCol(),
        { field: 'message_count', title: 'Messages', width: 120, align: 'center', sort: true,
          templet: function (d) { return num(d.message_count); } },
        { field: 'member_count', title: 'Members', width: 120, align: 'center', sort: true,
          templet: function (d) { return num(d.member_count); } },
        channelActionCol()
      ];
    } else if (kind === 'unread') {
      url = '/api/cleanup/unread';
      cols = [
        channelSelCol(),
        channelTitleCol(),
        { field: 'unread_count', title: 'Unread', width: 110, align: 'center', sort: true,
          templet: function (d) { return num(d.unread_count); } },
        { field: 'last_message_date', title: 'Last message', width: 180, sort: true,
          templet: function (d) { return fmtDate(d.last_message_date); } },
        channelActionCol()
      ];
    } else if (kind === 'dead') {
      url = '/api/cleanup/dead';
      cols = [
        channelSelCol(true),
        channelTitleCol(),
        { field: 'dead_reason', title: 'Reason', width: 150, templet: function (d) {
          return d.dead_reason ? '<span class="dead-reason">' + esc(d.dead_reason) + '</span>' : '—';
        } },
        { field: 'is_member', title: 'Member?', width: 90, align: 'center', templet: function (d) {
          return d.is_member ? 'yes' : 'no';
        } },
        { field: 'last_message_date', title: 'Last message', width: 170, sort: true,
          templet: function (d) { return fmtDate(d.last_message_date); } },
        channelActionCol({ leavePrune: true })
      ];
    } else {
      return;
    }

    var loadIdx = layer.load(1);
    api(url)
      .then(function (res) {
        layer.close(loadIdx);
        var rows = (res && res.channels) || [];
        // Inactive opens sorted by oldest last-message first (most inactive on
        // top); the others by their headline metric, largest first.
        var initSort = (kind === 'storage') ? { field: 'message_count', type: 'desc' }
          : (kind === 'inactive') ? { field: 'last_message_date', type: 'asc' }
            : (kind === 'unread') ? { field: 'unread_count', type: 'desc' } : null;
        var extra = {};
        if (initSort) extra.initSort = initSort;
        renderTable('#tbl-' + kind, cols, rows, { tableExtra: extra });
      })
      .catch(function (err) {
        layer.close(loadIdx);
        showError('Failed to load ' + kind, err);
      });
  }

  function channelSelCol(preChecked) {
    return { field: 'sel', title: 'Sel', width: 56, align: 'center', templet: function (d) {
      return selectCellHtml(d.channel_id, titleOf(d), !!preChecked);
    } };
  }

  function channelTitleCol() {
    return { field: 'title', title: 'Channel', minWidth: 200, templet: function (d) {
      var t = esc(titleOf(d));
      if (d.username) {
        return t + ' <span class="text-preview" style="display:inline;color:#999;">@' + esc(d.username) + '</span>';
      }
      return t;
    } };
  }

  function channelActionCol(opts) {
    return actionCol(function (d) { return d.channel_id; },
      function (d) { return titleOf(d); }, opts);
  }

  // ---------------------------------------------------------------------------
  // Actions (leave / archive / mute / prune)
  // ---------------------------------------------------------------------------

  function confirmThen(message, onYes) {
    layer.confirm(message, { icon: 3, title: 'Confirm' }, function (idx) {
      layer.close(idx);
      onYes();
    });
  }

  // `clearIds` (optional) are dropped from the current selection on success.
  function postAction(url, body, label, clearIds) {
    var loadIdx = layer.load(1);
    api(url, { method: 'POST', body: body })
      .then(function (res) {
        layer.close(loadIdx);
        if (clearIds && clearIds.length) {
          clearIds.forEach(function (id) { curSel().delete(String(id)); });
          refreshSelCount();
        }
        showResults(label, (res && res.results) || []);
        reloadCurrentTab();
      })
      .catch(function (err) {
        layer.close(loadIdx);
        showError(label + ' failed', err);
      });
  }

  function showResults(label, results) {
    var okCount = 0;
    var rowsHtml = results.map(function (r) {
      var ok = !!r.ok;
      if (ok) okCount++;
      var detail = ok
        ? (r.deleted !== undefined ? ('deleted ' + r.deleted) : 'ok')
        : esc(r.error || 'failed');
      if (r.note) detail += ' <span class="res-note">(' + esc(r.note) + ')</span>';
      var name = titleCache[String(r.chat_id)]
        ? esc(titleCache[String(r.chat_id)]) : esc(String(r.chat_id));
      return '<tr><td>' + name + '</td>'
        + '<td>' + esc(String(r.chat_id)) + '</td>'
        + '<td class="' + (ok ? 'ok-yes' : 'ok-no') + '">' + (ok ? '✓' : '✕') + '</td>'
        + '<td>' + detail + '</td></tr>';
    }).join('');

    var html = '<div class="cleanup-result-list">'
      + '<table><thead><tr><th>Channel</th><th>ID</th><th>OK</th><th>Detail</th></tr></thead>'
      + '<tbody>' + (rowsHtml || '<tr><td colspan="4">No results.</td></tr>') + '</tbody></table></div>';

    layer.open({
      type: 1,
      title: label + ' — ' + okCount + '/' + results.length + ' succeeded',
      area: ['560px', '420px'],
      shadeClose: true,
      content: html
    });
  }

  // Core action runners (shared by the bulk bar and per-row buttons).
  function doLeave(ids, clearIds) {
    if (!ids.length) return;
    postAction('/api/cleanup/leave', { chat_ids: ids, confirm: true }, 'Leave', clearIds);
  }
  function doArchive(ids, clearIds) {
    if (!ids.length) return;
    postAction('/api/cleanup/archive', { chat_ids: ids, archived: true }, 'Archive', clearIds);
  }
  function doMute(ids, clearIds) {
    if (!ids.length) return;
    postAction('/api/cleanup/mute', { chat_ids: ids, muted: true }, 'Mute', clearIds);
  }
  function doPrune(ids, clearIds) {
    if (!ids.length) return;
    postAction('/api/cleanup/prune', { chat_ids: ids }, 'Prune', clearIds);
  }
  function doLeavePrune(ids, clearIds) {
    if (!ids.length) return;
    postAction('/api/cleanup/leave_prune', { chat_ids: ids, confirm: true }, 'Leave + Prune', clearIds);
  }

  // Bulk bar handlers (act on the current tab's selection).
  function actLeave() {
    var ids = selectedIds();
    if (!ids.length) return;
    confirmThen('Leave ' + ids.length + ' channel(s) from "'
      + (TAB_LABELS[currentTab] || currentTab)
      + '"? This is IRREVERSIBLE for private channels.',
      function () { doLeave(ids, ids); });
  }
  function actArchive() {
    var ids = selectedIds();
    if (!ids.length) return;
    doArchive(ids, ids);
  }
  function actMute() {
    var ids = selectedIds();
    if (!ids.length) return;
    doMute(ids, ids);
  }
  function actPrune() {
    var ids = selectedIds();
    if (!ids.length) return;
    confirmThen('Prune ' + ids.length + ' channel(s) from the local index? '
      + 'This removes local search data only and does NOT leave the channel.',
      function () { doPrune(ids, ids); });
  }
  function actLeavePrune() {
    var ids = selectedIds();
    if (!ids.length) return;
    confirmThen('Leave + Prune ' + ids.length + ' channel(s) from "'
      + (TAB_LABELS[currentTab] || currentTab)
      + '"? Leaves on Telegram (IRREVERSIBLE for private channels) AND deletes the local '
      + 'index entries. Channels you have already left are still pruned.',
      function () { doLeavePrune(ids, ids); });
  }

  // ---------------------------------------------------------------------------
  // Rebuild + status polling
  // ---------------------------------------------------------------------------

  var statusTimer = null;
  var lastRunning = false;

  function renderStatus(s) {
    s = s || {};
    var $line = $('#status-line');
    $line.removeClass('is-running is-idle is-error');
    if (s.last_error) {
      $('#status-error').show();
      $('#status-error-text').text(s.last_error);
    } else {
      $('#status-error').hide();
    }
    if (s.running) {
      $line.addClass('is-running');
      $('#status-state').text('running…');
    } else if (s.last_error) {
      $line.addClass('is-error');
      $('#status-state').text('error');
    } else {
      $line.addClass('is-idle');
      $('#status-state').text('idle');
    }
    var phase = s.phase || s.stage || '';
    $('#status-stage').text(phase ? ('· ' + phase) : '');

    // Live progress line while a rebuild runs.
    var prog = '';
    if (s.running) {
      if (phase === 'hashing' && Number(s.hashed_total) > 0) {
        var p = Math.floor((Number(s.hashed_done) / Number(s.hashed_total)) * 100);
        prog = 'hashing ' + fmtInt(s.hashed_done) + ' / ' + fmtInt(s.hashed_total)
          + ' (' + p + '%)';
      } else if (phase === 'hashing') {
        prog = 'hashing…';
      } else if (phase === 'overlap') {
        prog = 'computing channel overlap…';
      } else if (phase === 'audit') {
        prog = 'auditing channels…';
      } else if (phase === 'starting') {
        prog = 'starting…';
      }
      var el = elapsedSince(s.started_at);
      if (el) prog += (prog ? '  ·  ' : '') + el + ' elapsed';
    }
    $('#status-progress').text(prog);

    $('#status-channels').text(num(s.channels));
    $('#status-pairs').text(num(s.overlap_pairs));
    $('#status-hashed').text(fmtInt(s.hashed_remaining));
    $('#status-lastrun').text(s.last_run ? fmtDate(s.last_run) : '—');
  }

  function fetchStatus() {
    return api('/api/cleanup/status')
      .then(function (s) {
        renderStatus(s);
        return s;
      })
      .catch(function (err) {
        renderStatus({ last_error: (err && err.message) || 'status unavailable' });
        return { running: false };
      });
  }

  function startStatusPolling() {
    if (statusTimer) return;
    lastRunning = true;
    statusTimer = setInterval(function () {
      fetchStatus().then(function (s) {
        var runningNow = !!(s && s.running);
        // running -> idle transition: the rebuild just finished, so refresh the
        // data the current tab is showing (it was stale/empty mid-rebuild).
        if (lastRunning && !runningNow) {
          if (s && s.last_error) {
            layer.msg('Rebuild finished with an error: ' + s.last_error,
              { icon: 2, time: 5000 });
          } else {
            layer.msg('Rebuild complete — refreshing.', { icon: 1 });
          }
          reloadCurrentTab();
        }
        lastRunning = runningNow;
        if (!runningNow) stopStatusPolling();
      });
    }, 3000);
  }

  function stopStatusPolling() {
    if (statusTimer) {
      clearInterval(statusTimer);
      statusTimer = null;
    }
  }

  function rebuild() {
    confirmThen('Rebuild cleanup data (dedup + audit)? This can take a while.', function () {
      var loadIdx = layer.load(1);
      api('/api/cleanup/rebuild', { method: 'POST', body: { dedup: true, audit: true } })
        .then(function () {
          layer.close(loadIdx);
          layer.msg('Rebuild started.', { icon: 1 });
          fetchStatus().then(function (s) {
            if (s && s.running) startStatusPolling();
          });
        })
        .catch(function (err) {
          layer.close(loadIdx);
          showError('Rebuild failed', err);
        });
    });
  }

  // ---------------------------------------------------------------------------
  // Tab routing
  // ---------------------------------------------------------------------------

  function loadTab(tab) {
    currentTab = tab;
    refreshSelCount();
    switch (tab) {
      case 'search':   break; // on-demand via the button
      case 'overlap':  loadGroupsCached(); break;
      case 'subsets':  loadSubsets(); break;
      case 'inactive': loadChannelList('inactive'); break;
      case 'storage':  loadChannelList('storage'); break;
      case 'unread':   loadChannelList('unread'); break;
      case 'dead':     loadChannelList('dead'); break;
    }
  }

  function reloadCurrentTab() {
    loadTab(currentTab);
  }

  // ---------------------------------------------------------------------------
  // Wiring
  // ---------------------------------------------------------------------------

  element.on('tab(cleanup_tabs)', function () {
    var tab = $(this).attr('data-tab');
    if (tab) loadTab(tab);
  });

  // Search controls
  $('#search-btn').on('click', runSearch);
  $('#search-input').on('keydown', function (e) {
    if (e.key === 'Enter') { e.preventDefault(); runSearch(); }
  });

  // Per-tab reload buttons
  $('.cleanup-wrap').on('click', '[data-reload]', function () {
    loadTab($(this).attr('data-reload'));
  });

  // Per-row action buttons (delegated; works in Layui tables and group cards)
  $('.cleanup-wrap').on('click', '[data-rowact]', function () {
    rowAction(this.getAttribute('data-act'),
      this.getAttribute('data-id'),
      this.getAttribute('data-title'));
  });

  // ----- Grouped "Duplicate channels" interactions -----
  var $groups = $('#overlap-groups');

  // Expand/collapse a single group card.
  $groups.on('click', '[data-group-toggle]', function () {
    $(this).closest('.group-card').toggleClass('collapsed');
  });

  // Containment threshold: reload groups when the user changes it.
  $('#groups-threshold').on('change', function () {
    groupsThresholdTouched = true;
    loadGroupsCached();
  }).on('keydown', function (e) {
    if (e.key === 'Enter') { e.preventDefault(); groupsThresholdTouched = true; loadGroupsCached(); }
  });

  $('#groups-expand-all').on('click', function () {
    $('#overlap-groups .group-card').removeClass('collapsed');
  });
  $('#groups-collapse-all').on('click', function () {
    $('#overlap-groups .group-card').addClass('collapsed');
  });

  // "Select all" in a group: add every covered channel to the overlap selection.
  $groups.on('click', '[data-group-select]', function () {
    var gi = parseInt(this.getAttribute('data-group-select'), 10);
    var g = lastGroups[gi];
    if (!g) return;
    (g.covered || []).forEach(function (n) {
      selectChannel(n.channel_id, n.title);
    });
    layer.msg('Selected ' + (g.covered || []).length + ' channel(s).', { icon: 1, time: 1500 });
  });

  // "Leave all" in a group: confirm then leave every covered channel.
  $groups.on('click', '[data-group-leave]', function () {
    var gi = parseInt(this.getAttribute('data-group-leave'), 10);
    var g = lastGroups[gi];
    if (!g || !g.covered || !g.covered.length) return;
    var ids = g.covered.map(function (n) { return n.channel_id; });
    confirmThen('Leave all ' + ids.length + ' channel(s) under "'
      + esc(g.keeper_title) + '"? You keep "' + esc(g.keeper_title)
      + '". IRREVERSIBLE for private channels.',
      function () { doLeave(ids, ids); });
  });

  // Toggle raw pairs table.
  $('#groups-toggle-pairs').on('click', function () {
    var $wrap = $('#overlap-pairs-wrap');
    var showing = $wrap.is(':visible');
    if (showing) {
      $wrap.hide();
      $(this).text('Show raw pairs');
    } else {
      $wrap.show();
      $(this).text('Hide raw pairs');
      if (!pairsLoaded) loadPairs();
    }
  });

  // "Select all subsets" convenience (subsets tab)
  $('#subsets-select-all').on('click', function () {
    $('#tbl-subsets').parent().find('input.row-select').each(function () {
      if (!this.checked) {
        this.checked = true;
        selectChannel(this.getAttribute('data-id'), this.getAttribute('data-title'));
        $(this).closest('tr').addClass('row-selected');
      }
    });
  });

  // Action bar
  $('#act-leave').on('click', actLeave);
  $('#act-archive').on('click', actArchive);
  $('#act-mute').on('click', actMute);
  $('#act-prune').on('click', actPrune);
  $('#act-leaveprune').on('click', actLeavePrune);
  $('#act-clear').on('click', clearSelection);

  // Rebuild
  $('#btn-rebuild').on('click', rebuild);

  // ---------------------------------------------------------------------------
  // Initial load
  // ---------------------------------------------------------------------------
  refreshSelCount();
  fetchStatus().then(function (s) {
    if (s && s.running) startStatusPolling();
  });
});
