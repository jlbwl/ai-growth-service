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
    css = client.get("/static/style.css")
    assert css.status_code == 200
    assert ".ai-chat-panel" in css.text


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
