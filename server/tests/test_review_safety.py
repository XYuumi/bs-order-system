"""发布相关保护，所有数据库操作沿用空白测试库。"""
import json
from types import SimpleNamespace

import pytest

from app import database
from app.routers import chat, health
from app.services import backup_svc, share_svc, webhook
from helpers import ADMIN_PASSWORD
from scripts import demo_data, restore_backup


def test_connection_parameters_are_literal(monkeypatch):
    monkeypatch.setattr(database, "DB_PASSWORD", "demo/@:#%password")
    url = database.mysql_url("example")
    assert url.password == "demo/@:#%password"
    assert url.database == "example"
    assert url.host == database.DB_HOST
    assert database.mysql_url(None).database is None


def test_demo_rejects_non_demo_db(db):
    with pytest.raises(RuntimeError, match="演示库"):
        demo_data._require_demo_db(db)


def test_backfill_logs_only_real_changes(monkeypatch, caplog):
    from sqlalchemy import create_engine, text
    from app.services import schema_upgrade

    # 用独立的历史数据样本验证回填，不依赖其他测试创建的订单。
    monkeypatch.setattr(schema_upgrade, "_UPGRADES", [("测试回填", schema_upgrade._backfill_project_type)])
    engine = create_engine("sqlite://")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE orders (category TEXT, project_type TEXT)"))
        conn.execute(text("INSERT INTO orders VALUES ('code', NULL), ('thesis', 'thesis_program')"))
    schema_upgrade.ensure_columns(engine)
    assert "测试回填，影响 1 行" in caplog.text
    with engine.connect() as conn:
        assert conn.scalars(text("SELECT project_type FROM orders ORDER BY category")).all() == ["program", "thesis_program"]
    caplog.clear()
    schema_upgrade.ensure_columns(engine)
    assert "测试回填" not in caplog.text


def test_restore_no_arguments_is_read_only(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(backup_svc, "BACKUP_DIR", tmp_path)
    monkeypatch.setattr(restore_backup, "BACKUP_DIR", tmp_path)
    info = backup_svc.backup_now()
    original = tmp_path / info["name"]
    monkeypatch.setattr(restore_backup, "backup_now", lambda **kw: pytest.fail("预检不能创建快照"))
    assert restore_backup.main(["restore"]) == 0
    assert "只读预检通过" in capsys.readouterr().out
    original.rename(tmp_path / "offline-copy.json.enc")
    assert restore_backup.main(["restore", "offline-copy.json.enc"]) == 0
    with pytest.raises(SystemExit):
        restore_backup.main(["restore", "--apply", "--confirm-db", restore_backup.DB_NAME])
    with pytest.raises(SystemExit):
        restore_backup.main(["restore", "offline-copy.json.enc", "--apply", "--confirm-db", "other"])


def test_restore_rejects_incomplete_payload(tmp_path, monkeypatch, order_factory):
    order_factory("关联订单")
    monkeypatch.setattr(restore_backup, "backup_now", lambda **kw: pytest.fail("无效备份不应进入写入阶段"))
    source = tmp_path / "partial.json"
    for tables, error in [({"orders": []}, "为空"), ({"quality": [{"id": 1}]}, "依赖"),
                          ({"quality": [{"name": "bad"}]}, "主键")]:
        source.write_text(json.dumps({"tables": tables}), encoding="utf-8")
        with pytest.raises(RuntimeError, match=error):
            restore_backup.main(["restore", str(source), "--apply", "--confirm-db", restore_backup.DB_NAME])


def test_backup_health_ignores_unrelated_and_empty_files(tmp_path, monkeypatch):
    monkeypatch.setattr(health, "BACKUP_DIR", tmp_path)
    (tmp_path / "bs-backup-note.txt").write_text("unrelated")
    (tmp_path / "bs-backup-20260101-000001.json.enc").touch()
    assert health._check_backups()[0] == "warn"


def test_webhook_contains_no_price(monkeypatch):
    sent = []
    monkeypatch.setattr(webhook, "_enabled", lambda db: "mock")
    monkeypatch.setattr(webhook, "assert_safe_url", lambda _: None)
    monkeypatch.setattr(webhook, "_post", lambda _, message: sent.append(message))
    webhook.notify_order_created("demo", "示例题目", "测试代理")
    assert len(sent) == 1 and "示例题目" in sent[0] and "价" not in sent[0] and "¥" not in sent[0]


def test_invalid_quote_and_ai_month(admin_client):
    admin_client.get("/api/quote/link")
    assert admin_client.get("/api/quote/不存在").status_code == 404
    result = chat._tool_get_settlement(None, SimpleNamespace(role="admin"), {"month": "2026-13"})
    assert "error" in result


def test_public_performance_ignores_cancelled_orders(admin_client, db, order_factory):
    original = share_svc.screen_data(db)["kpis"]
    original_rows = {a["name"]: a["on_time_rate"] for a in share_svc.rank_data(db)["agents"]}
    db.rollback()
    order = order_factory("公开看板取消测试", agent_username="agent1", deadline="2020-02-01")
    for status in ("completed", "cancelled"):
        assert admin_client.post(f"/api/orders/{order['id']}/status", json={"status": status}).status_code == 200
    result = share_svc.screen_data(db)["kpis"]
    for name in ("on_time_rate", "close_rate", "avg_cycle_days"):
        assert result[name] == original[name]
    for item in share_svc.rank_data(db)["agents"]:
        assert item["on_time_rate"] == original_rows[item["name"]]
        if item["on_time_rate"] is None:
            assert item["stars"] == 0


def test_price_guards_apply_to_base_and_multiplier(admin_client):
    headers = {"X-Confirm-Password": ADMIN_PASSWORD}
    original = admin_client.get("/api/settings").json()["settings"]
    rejected = admin_client.put("/api/settings", headers=headers, json={"agent_base_price": 9_999_999})
    assert rejected.status_code == 400
    assert admin_client.get("/api/settings").json()["settings"]["agent_base_price"] == original["agent_base_price"]
    try:
        assert admin_client.put("/api/settings", headers=headers, json={"owner_base_price": 10_000_000}).status_code == 200
        response = admin_client.put("/api/qualities/white", headers=headers, json={"multiplier": 100})
        assert response.status_code == 400 and "上限" in response.json()["detail"]
    finally:
        assert admin_client.put("/api/settings", headers=headers,
                                json={"owner_base_price": original["owner_base_price"]}).status_code == 200
