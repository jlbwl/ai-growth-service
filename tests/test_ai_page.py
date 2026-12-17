"""落地页答疑框：同域渲染、演示模式提示、静态资源可达、移动端可用性约束。"""

from __future__ import annotations

from app.services.ai_chat import GREETING_DEMO


def test_lead_page_renders_chat_widget(client) -> None:
    resp = client.get("/p/test-p1?ch=douyin")
    assert resp.status_code == 200
    html = resp.text
    assert 'id="aiChat"' in html
    assert "/api/chat/messages" in html
    assert "/static/chat.js" in html
    # 演示模式必须明示"AI 暂未开启"，不能假装能答
    assert "演示模式" in html
    assert GREETING_DEMO in html
    # 快捷问题来自服务端渲染
    assert "怎么交单？" in html


def test_chat_static_assets_served(client) -> None:
    js = client.get("/static/chat.js")
    assert js.status_code == 200
    assert "/api/chat/messages" in js.text
    # h5 走 SSE 逐段渲染；企微没有流式通道，仍用一次性 JSON 接口
    assert "text/event-stream" in js.text
    assert "/api/chat/messages/stream" in js.text
    css = client.get("/static/style.css")
    assert css.status_code == 200
    assert ".ai-chat-panel" in css.text


def test_lead_page_points_chat_at_stream_endpoint(client) -> None:
    html = client.get("/p/test-p1?ch=douyin").text
    assert 'data-stream-endpoint="/api/chat/messages/stream"' in html


def test_h5_handoff_notice_matches_real_page_controls(client) -> None:
    """h5 指路只能使用页面上真实存在的控件名。"""
    from app.services import ai_guard

    html = client.get("/p/test-p1?ch=douyin").text
    js = client.get("/static/chat.js").text
    assert "流程答疑" in html  # 右下角入口/面板标题
    assert "提交登记" in html  # 留资表单提交按钮
    assert "转人工" in js  # 命中转人工后动态渲染的按钮
    for control in ("流程答疑", "转人工", "提交登记"):
        assert control in ai_guard.HANDOFF_NOTICE_WEB


def test_viewport_meta_supports_safe_area_and_keyboard(client) -> None:
    """手机端适配底线：缺 viewport-fit 会被刘海裁切，缺 interactive-widget 键盘会盖住输入框。"""
    html = client.get("/p/test-p1?ch=douyin").text
    assert 'name="viewport"' in html
    assert "width=device-width" in html
    assert "initial-scale=1" in html
    assert "viewport-fit=cover" in html
    assert "interactive-widget=resizes-content" in html


def test_chat_panel_has_dialog_semantics(client) -> None:
    """答疑弹层是对话框：读屏要能念出名字，键盘要能 Tab 进对话记录。"""
    html = client.get("/p/test-p1?ch=douyin").text
    assert 'role="dialog"' in html
    assert 'aria-labelledby="aiChatTitle"' in html
    assert 'aria-describedby="aiChatNote"' in html
    assert 'aria-modal="false"' in html
    assert 'id="aiChatTitle"' in html
    assert 'id="aiChatNote"' in html
    # 对话记录：role=log + aria-live，且可聚焦（键盘用户才能滚动长对话）
    assert 'role="log"' in html
    assert 'aria-live="polite"' in html
    assert 'id="aiChatLog"' in html
    # 触发按钮与关闭按钮都要有可读名字
    assert 'aria-haspopup="dialog"' in html
    assert 'aria-controls="aiChatPanel"' in html
    assert 'aria-expanded="false"' in html
    assert 'aria-label="关闭流程答疑"' in html


def test_form_error_is_announced_to_screen_reader(client, fake_promo) -> None:
    resp = client.post("/p/test-p1", data={"phone": "13800138000", "ch": "douyin"})
    assert resp.status_code == 200
    assert "请先勾选同意" in resp.text
    assert 'class="error" role="alert"' in resp.text


def test_css_keeps_mobile_usability_floor(client) -> None:
    """把这次修的几个硬约束钉住，避免以后被改回去：

    - 输入框 >=16px：iOS 聚焦时不会自动放大整页（放大后 fixed 弹层会溢出视口）
    - 面板高度用 dvh：vh 不随键盘/地址栏变化，会把输入区顶出可视区
    - 安全区：刘海与 Home 指示条不压字
    - visualViewport -> --kb-inset：iOS 键盘只缩视觉视口，靠这个把面板抬起来
    - .ai-chat-log 的 min-height:0：flex 子项能滚动的必要条件
    - 点击区 >=44px
    """
    css = client.get("/static/style.css").text
    assert "env(safe-area-inset-bottom)" in css
    assert "100dvh" in css
    assert "min(70dvh" in css
    assert "--kb-inset" in css
    assert "min-height: 0" in css
    assert "min-height: 44px" in css
    # 输入框字号：表单与答疑输入框都必须是 16px
    assert css.count("font-size: 16px") >= 3
    # 不再出现 vh（既有 dvh 兜底也用 dvh 表达），避免键盘态回归
    assert "height: 68vh" not in css
    assert "height: min(70vh" not in css


def test_chat_js_handles_visual_viewport_and_escape(client) -> None:
    js = client.get("/static/chat.js").text
    assert "visualViewport" in js
    assert "--kb-inset" in js
    assert "Escape" in js


def test_narrow_screen_uses_opaque_fullscreen_sheet(client) -> None:
    """窄屏对话必须是铺满视口的不透明 sheet，不能是压在白底表单上的浮层卡片。

    回归背景：手机上面板（右下角浮层）与留资卡片同为白底、都带圆角和阴影，
    叠在一起后底层表单从面板四周的缝里透出来，两层内容糊成一片。
    """
    css = client.get("/static/style.css").text
    # sheet 关键词只能出现在窄屏媒体查询里，桌面端必须维持浮层
    mobile = css.split("@media (max-width: 480px)", 1)
    assert len(mobile) == 2, "窄屏媒体查询不见了"
    sheet = mobile[1]

    assert "height: 100dvh" in sheet, "sheet 必须始终铺满视口（键盘态也不留缝）"
    assert "border-radius: 0" in sheet
    assert "box-shadow: none" in sheet
    assert "top: 0" in sheet and "left: 0" in sheet and "right: 0" in sheet
    assert "var(--kb-inset, 0px)" in sheet, "输入行要靠 padding 抬到键盘之上"

    # 打开时锁住底层滚动
    assert "body.chat-open" in css
    assert "overflow: hidden" in css

    # 桌面端（媒体查询之外）仍是浮层：有圆角、有阴影、有宽度上限
    base = mobile[0]
    assert "border-radius: 16px" in base
    assert "box-shadow: 0 12px 32px" in base
    assert "width: min(92vw, 360px)" in base


def test_chat_js_switches_modal_semantics_for_sheet(client) -> None:
    """sheet 盖住整页 => 等同模态：aria-modal 跟着断点切、锁 body 滚动、Tab 不外逃。"""
    js = client.get("/static/chat.js").text
    assert "matchMedia('(max-width: 480px)')" in js
    assert "aria-modal" in js
    assert "chat-open" in js
    assert "trapFocus" in js


def test_lead_page_note_copy_and_no_restart_button(client) -> None:
    """说明文案与控件口径：页面不引导留手机号，也不再提供「重新开始」按钮。

    「结束咨询」作为输入关键词仍可结束会话（后端能力不在本次改动内），
    但页面不主动提示，避免文案自相矛盾。
    """
    html = client.get("/p/test-p1?ch=douyin").text
    assert "本页面仅做疑惑问答，请勿填写身份证号、银行卡号、验证码。" in html
    assert "收入、费用、结算时间类问题由人工回复" not in html
    assert "重新开始" not in html
    assert 'id="aiChatRestart"' not in html
    assert "结束咨询" not in html


def test_static_assets_are_versioned_and_cached_by_fingerprint(client) -> None:
    """静态资源必须带内容指纹：内容一变 URL 就变，老用户不用强刷。

    带 ?v= 的指纹 URL 允许长缓存；没有指纹的旧链接只能 no-cache 校验，
    避免浏览器按启发式规则长期保留旧文件。
    """
    html = client.get("/p/test-p1?ch=douyin").text
    assert "/static/style.css?v=" in html
    assert "/static/chat.js?v=" in html
    assert "/static/lead_form.js?v=" in html

    versioned = client.get("/static/style.css?v=fingerprint")
    assert versioned.status_code == 200
    assert "immutable" in versioned.headers["cache-control"]

    bare = client.get("/static/style.css")
    assert bare.status_code == 200
    assert bare.headers["cache-control"] == "no-cache"

    # 落地页 HTML 不缓存：发布后立刻拿到新指纹，不需要用户强刷
    html_resp = client.get("/p/test-p1?ch=douyin")
    assert html_resp.headers["cache-control"] == "no-store"

    # 线上 uvicorn 以 --root-path /growth-api 运行：scope["path"] 带前缀时也必须命中
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app, root_path="/growth-api") as rooted:
        prefixed = rooted.get("/growth-api/static/style.css?v=fingerprint")
    assert prefixed.status_code == 200
    assert "immutable" in prefixed.headers["cache-control"]
