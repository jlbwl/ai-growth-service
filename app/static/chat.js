/* 站内 AI 答疑框：同域调用 /api/chat/messages，不依赖任何第三方脚本 */
(function () {
  'use strict';

  var root = document.getElementById('aiChat');
  if (!root) return;

  var endpoint = root.getAttribute('data-endpoint') || '/api/chat/messages';
  var streamEndpoint = root.getAttribute('data-stream-endpoint') || '/api/chat/messages/stream';
  var campaignId = root.getAttribute('data-campaign') || '';
  var greeting = root.getAttribute('data-greeting') || '';
  var storageKey = 'growth_chat_conv:' + (campaignId || 'default');
  // 游客稳定标识：只用于"验证身份后绑定 promo 账号"的渠道用户维度。
  // 不做账号体系，也不参与会话归属校验；清掉 localStorage 就等于换了一个匿名身份。
  var visitorKey = 'growth_chat_visitor';

  var toggle = document.getElementById('aiChatToggle');
  var panel = document.getElementById('aiChatPanel');
  var closeBtn = document.getElementById('aiChatClose');
  var log = document.getElementById('aiChatLog');
  var quick = document.getElementById('aiChatQuick');
  var form = document.getElementById('aiChatForm');
  var input = document.getElementById('aiChatInput');
  var sendBtn = document.getElementById('aiChatSend');
  var pending = false;
  var greeted = false;

  function readConversationId() {
    try { return window.localStorage.getItem(storageKey) || ''; } catch (e) { return ''; }
  }

  function saveConversationId(id) {
    if (!id) return;
    try { window.localStorage.setItem(storageKey, id); } catch (e) { /* 隐私模式忽略 */ }
  }

  function newVisitorId() {
    try {
      if (window.crypto && window.crypto.randomUUID) {
        return window.crypto.randomUUID().replace(/-/g, '');
      }
    } catch (e) { /* 老浏览器回退 */ }
    var out = '';
    while (out.length < 32) {
      out += Math.random().toString(36).slice(2);
    }
    return out.slice(0, 32);
  }

  function readVisitorId() {
    var existing = '';
    try { existing = window.localStorage.getItem(visitorKey) || ''; } catch (e) { return newVisitorId(); }
    if (existing) return existing;
    var created = newVisitorId();
    try { window.localStorage.setItem(visitorKey, created); } catch (e) { /* 隐私模式忽略 */ }
    return created;
  }

  function scrollToBottom() {
    log.scrollTop = log.scrollHeight;
  }

  function formatTime() {
    var now = new Date();
    var hh = ('0' + now.getHours()).slice(-2);
    var mm = ('0' + now.getMinutes()).slice(-2);
    return hh + ':' + mm;
  }

  // 复用头部品牌标识：同源内联 SVG，不引第三方图标字体
  var brandSvg = document.querySelector('.ai-brand-mark svg');

  // AI 消息带品牌标识与名称；用户消息只留时间，气泡右对齐
  function addBubble(text, who) {
    var row = document.createElement('div');
    row.className = 'ai-msg ai-msg-' + who;
    if (who === 'bot') {
      var avatar = document.createElement('span');
      avatar.className = 'ai-avatar';
      avatar.setAttribute('aria-hidden', 'true');
      if (brandSvg) {
        avatar.appendChild(brandSvg.cloneNode(true));
      } else {
        avatar.textContent = '金';
      }
      row.appendChild(avatar);
    }

    var body = document.createElement('div');
    body.className = 'ai-msg-body';

    var meta = document.createElement('div');
    meta.className = 'ai-msg-meta';
    if (who === 'bot') {
      var name = document.createElement('span');
      name.className = 'ai-msg-name';
      name.textContent = '金卢比小助手';
      meta.appendChild(name);
    }
    var time = document.createElement('time');
    time.className = 'ai-msg-time';
    time.textContent = formatTime();
    meta.appendChild(time);
    body.appendChild(meta);

    var el = document.createElement('div');
    el.className = 'ai-bubble ai-bubble-' + who;
    el.textContent = text;
    body.appendChild(el);
    row.appendChild(body);

    log.appendChild(row);
    scrollToBottom();
    return el;
  }

  function addHandoff() {
    var wrap = document.createElement('div');
    wrap.className = 'ai-handoff';
    var tip = document.createElement('span');
    tip.textContent = '需要人工跟进？';
    var btn = document.createElement('button');
    btn.type = 'button';
    btn.textContent = '转人工';
    btn.addEventListener('click', function () {
      closePanel();
      var phone = document.querySelector('input[name="phone"]');
      if (phone) {
        phone.focus();
        phone.scrollIntoView({ behavior: 'smooth', block: 'center' });
      }
    });
    wrap.appendChild(tip);
    wrap.appendChild(btn);
    log.appendChild(wrap);
    scrollToBottom();
  }

  // 窄屏是全屏 sheet（遮挡整页，等同模态）；桌面是右下角非模态浮层。
  // 判定交给 CSS 媒体查询，JS 只跟着切换语义，两边不会各写一套断点。
  var sheetQuery = window.matchMedia('(max-width: 480px)');

  function isSheetMode() {
    return sheetQuery.matches;
  }

  function syncModalSemantics() {
    var modal = !panel.hidden && isSheetMode();
    panel.setAttribute('aria-modal', modal ? 'true' : 'false');
    // sheet 盖住整页，底层滚动必须锁死；浮层模式保持页面可滚
    document.body.classList.toggle('chat-open', modal);
  }

  function openPanel() {
    panel.hidden = false;
    toggle.setAttribute('aria-expanded', 'true');
    toggle.classList.add('is-open');
    if (!greeted) {
      addBubble(greeting, 'bot');
      greeted = true;
    }
    syncModalSemantics();
    // 全屏 sheet 不自动聚焦：一打开就弹键盘会把半个 sheet 顶掉，反而更难看清对话
    if (!isSheetMode()) input.focus();
  }

  function closePanel() {
    if (panel.hidden) return;
    panel.hidden = true;
    toggle.setAttribute('aria-expanded', 'false');
    toggle.classList.remove('is-open');
    syncModalSemantics();
    // 关闭后焦点回到触发按钮，键盘用户不会掉到文档开头
    toggle.focus();
  }

  // sheet 模式下把 Tab 关在对话框里，否则焦点会跑到被遮住的表单上
  function trapFocus(event) {
    if (event.key !== 'Tab' || panel.hidden || !isSheetMode()) return;
    var items = panel.querySelectorAll(
      'button:not([disabled]), input:not([disabled]), [tabindex]:not([tabindex="-1"])'
    );
    if (!items.length) return;
    var first = items[0];
    var last = items[items.length - 1];
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }

  // 软键盘遮挡：iOS/Android 的键盘只缩 visualViewport，不改 vh，
  // 所以把"被键盘占掉的高度"写成 CSS 变量，让面板 bottom 抬起来。
  function syncKeyboardInset() {
    var vv = window.visualViewport;
    if (!vv) return;
    var inset = Math.max(0, Math.round(window.innerHeight - (vv.offsetTop + vv.height)));
    document.documentElement.style.setProperty('--kb-inset', inset + 'px');
    // 键盘收起时给悬浮按钮留 76px，弹出时贴着键盘上沿
    document.body.classList.toggle('kb-open', inset > 80);
  }

  function setPending(value) {
    pending = value;
    sendBtn.disabled = value;
    input.disabled = value;
  }

  function send(question) {
    var text = (question || '').trim();
    if (!text || pending) return;
    addBubble(text, 'user');
    input.value = '';
    setPending(true);
    var bot = addBubble('正在查询…', 'bot');
    bot.setAttribute('data-placeholder', '1');
    var sawDelta = false;
    var completed = false;

    function clearPlaceholder() {
      if (!sawDelta) {
        bot.textContent = '';
        sawDelta = true;
        bot.removeAttribute('data-placeholder');
      }
    }

    function legacyHandle(status, body) {
      var data = (body && body.data) || {};
      completed = true;
      if (status === 429) {
        var wait = data.retryAfter ? data.retryAfter + ' 秒后再试' : '请稍后再试';
        bot.textContent = '提问太频繁，' + wait + '。';
        return;
      }
      if (!body || body.code !== 0) {
        bot.textContent = '系统繁忙，请稍后再试，也可以在下方表单留下手机号。';
        return;
      }
      saveConversationId(data.conversationId);
      bot.textContent = data.reply || '这个问题我暂时没有可靠依据回答。';
      bot.removeAttribute('data-placeholder');
      scrollToBottom();
      if (data.handoff) addHandoff();
    }

    function onSseEvent(name, data) {
      if (name === 'delta' && data.text) {
        clearPlaceholder();
        bot.textContent += data.text;
        scrollToBottom();
        return;
      }
      if (name === 'replace') {
        clearPlaceholder();
        bot.textContent = data.text || '';
        scrollToBottom();
        return;
      }
      if (name === 'error') {
        completed = true;
        if (data.code === 6429) {
          var wait = data.retryAfter ? data.retryAfter + ' 秒后再试' : '请稍后再试';
          bot.textContent = '提问太频繁，' + wait + '。';
        } else {
          bot.textContent = '系统繁忙，请稍后再试，也可以在下方表单留下手机号。';
        }
        return;
      }
      if (name === 'done') {
        completed = true;
        saveConversationId(data.conversationId);
        // done 里的 reply 是后端校验后的最终答案：以此为准做最后一次校正
        bot.textContent = data.reply || bot.textContent || '这个问题我暂时没有可靠依据回答。';
        bot.removeAttribute('data-placeholder');
        scrollToBottom();
        if (data.handoff) addHandoff();
      }
    }

    function consumeSse(resp) {
      var reader = resp.body.getReader();
      var decoder = new TextDecoder('utf-8');
      var buffer = '';
      function pump() {
        return reader.read().then(function (result) {
          if (result.done) return;
          buffer += decoder.decode(result.value, { stream: true });
          var index;
          while ((index = buffer.indexOf('\n\n')) >= 0) {
            var block = buffer.slice(0, index);
            buffer = buffer.slice(index + 2);
            var eventName = 'message';
            var dataLines = [];
            block.split('\n').forEach(function (line) {
              if (line.indexOf('event:') === 0) eventName = line.slice(6).trim();
              else if (line.indexOf('data:') === 0) dataLines.push(line.slice(5).trim());
            });
            if (!dataLines.length) return;
            var data;
            try { data = JSON.parse(dataLines.join('\n')); } catch (e) { return; }
            onSseEvent(eventName, data);
          }
          return pump();
        });
      }
      return pump();
    }

    fetch(streamEndpoint, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'Accept': 'text/event-stream' },
      body: JSON.stringify({
        conversationId: readConversationId(),
        campaignId: campaignId,
        visitorId: readVisitorId(),
        message: text
      })
    })
      .then(function (resp) {
        var type = (resp.headers.get('content-type') || '').toLowerCase();
        if (!resp.ok || type.indexOf('text/event-stream') < 0) {
          // 老版本服务或反代不支持流式：回退到一次性 JSON 接口，行为与旧版一致
          return resp.json().then(function (body) { legacyHandle(resp.status, body); });
        }
        return consumeSse(resp);
      })
      .catch(function () {
        if (completed) return;
        completed = true;
        if (!sawDelta) {
          bot.textContent = '网络异常，请稍后再试，也可以在下方表单留下手机号。';
        } else {
          bot.textContent += '\n（网络中断，回答可能不完整）';
        }
      })
      .then(function () {
        setPending(false);
      });
  }

  toggle.addEventListener('click', function () {
    if (panel.hidden) openPanel(); else closePanel();
  });
  closeBtn.addEventListener('click', closePanel);

  // 重新开始：清空服务端上下文 + 本地回到 AI 初态，并由后端真实返回欢迎语
  var restartBtn = document.getElementById('aiChatRestart');
  var closeEndpoint = root.getAttribute('data-close-endpoint') || '/api/chat/close';

  function clearConversationId() {
    try { window.localStorage.removeItem(storageKey); } catch (e) { /* 隐私模式忽略 */ }
  }

  // 系统提示用独立样式，不是 assistant 气泡：避免伪造"AI 说过这句话"
  function addSystem(text) {
    var el = document.createElement('div');
    el.className = 'ai-system';
    el.textContent = text;
    log.appendChild(el);
    scrollToBottom();
  }

  function restartChat() {
    var convId = readConversationId();
    clearConversationId();
    log.textContent = '';
    greeted = true;
    addSystem('已为您开启新对话，请问有什么可以帮您？');
    if (convId) {
      fetch(closeEndpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ conversationId: convId, campaignId: campaignId })
      }).catch(function () { /* 网络失败也只影响服务端清理，本地已重置 */ });
    }
    // 欢迎语走一次普通首轮请求（真实 AI 回复），不伪造 assistant 消息
    send('你好');
  }

  if (restartBtn) restartBtn.addEventListener('click', restartChat);

  quick.addEventListener('click', function (event) {
    var target = event.target;
    if (!target || !target.getAttribute) return;
    var q = target.getAttribute('data-q');
    if (q) send(q);
  });

  form.addEventListener('submit', function (event) {
    event.preventDefault();
    send(input.value);
  });

  // Esc 关闭（键盘用户），焦点仍回到悬浮按钮
  document.addEventListener('keydown', function (event) {
    if (event.key === 'Escape' && !panel.hidden) {
      event.preventDefault();
      closePanel();
      return;
    }
    trapFocus(event);
  });

  // 跨断点时（转屏、平板分屏）同步 sheet/浮层语义
  if (sheetQuery.addEventListener) {
    sheetQuery.addEventListener('change', syncModalSemantics);
  }

  if (window.visualViewport) {
    window.visualViewport.addEventListener('resize', syncKeyboardInset);
    window.visualViewport.addEventListener('scroll', syncKeyboardInset);
  }
  window.addEventListener('orientationchange', syncKeyboardInset);
  syncKeyboardInset();
})();
