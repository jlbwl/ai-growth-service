"""落地页答疑框：同域渲染、演示模式提示、静态资源可达。"""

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
