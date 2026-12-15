"""上传、客户交付、备份轮换和文档导入的回归测试。"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from docx import Document
from fastapi import HTTPException

from app.routers import files
from app.services import backup_svc, deliver, excel_io, files_svc, settings_svc, webhook
from app.services.docgen import ai, normalize_doc, render_docx
from app.services.docgen.extract import extract_text
from app.services.docgen.importer import _split_md_row, skeleton_doc


def test_concurrent_windows_directory_creation_rechecks_path(tmp_path, monkeypatch):
    monkeypatch.setattr(files_svc, "UPLOAD_DIR", tmp_path)
    target = tmp_path / "order-1" / "video"
    candidate = MagicMock()
    candidate.absolute.return_value = target
    candidate.drive = target.drive
    extended = PureWindowsPath(r"\\?\C:\uploads\order-1\video")
    candidate.resolve.side_effect = [extended, target]
    assert files_svc._guard_path(candidate) == target
    # 第二次解析确实指向其他订单时仍要拒绝。
    candidate.resolve.side_effect = [extended, tmp_path / "order-2" / "video"]
    with pytest.raises(HTTPException, match="越界"):
        files_svc._guard_path(candidate)


def test_custom_number_upload_and_delivery(admin_client, order_factory):
    oid = order_factory("自定义单号交付", order_no="Legacy_A-25")["id"]
    assert oid == "Legacy_A-25"
    upload = admin_client.post(
        f"/api/orders/{oid}/files", data={"category": "package"},
        files={"file": ("交付.zip", b"content", "application/zip")},
    )
    assert upload.status_code == 200, upload.text
    file_id = upload.json()["file"]["id"]
    token = admin_client.get(f"/api/orders/{oid}/deliver-link").json()["token"]
    url = f"/api/deliver/{token}/files/{file_id}/download"
    assert admin_client.get(url).content == b"content"
    assert admin_client.post(f"/api/orders/{oid}/deliver-link/revoke").status_code == 200
    assert admin_client.get(url).status_code == 404
    assert deliver.parse_token(token.rsplit(".", 1)[0] + ".无效") is None


def test_chunk_retry_keeps_previous_part_on_disk_failure(tmp_path, monkeypatch):
    files._write_chunk(tmp_path, 0, bytearray(b"good"))

    def fail(*args):
        raise OSError("disk error")

    monkeypatch.setattr(files.os, "replace", fail)
    with pytest.raises(OSError):
        files._write_chunk(tmp_path, 0, bytearray(b"oops"))
    assert list(tmp_path.iterdir()) == [tmp_path / "0.part"]
    assert (tmp_path / "0.part").read_bytes() == b"good"


def test_chunk_retry_detects_truncation_and_ignores_stray_parts(admin_client, order_factory, monkeypatch):
    monkeypatch.setattr(files, "CHUNK_SIZE", 4)
    oid = order_factory("分片校验")["id"]
    base = f"/api/orders/{oid}/chunk-uploads"
    uid = admin_client.post(base, json={"filename": "a.txt", "category": "doc", "size": 6}).json()["upload_id"]
    url = f"{base}/{uid}"
    assert admin_client.put(f"{url}/1", content=b"ef").status_code == 200
    assert admin_client.put(f"{url}/0", content=b"abcd").status_code == 200
    assert admin_client.put(f"{url}/0", content=b"abc").status_code == 400
    root = files_svc.chunk_root(uid)
    assert (root / "0.part").read_bytes() == b"abcd"
    (root / "1.part").write_bytes(b"e")
    (root / "99.part").write_bytes(b"?")
    assert admin_client.get(url).json()["received"] == [0]
    assert admin_client.post(f"{url}/finish").status_code == 400
    assert admin_client.put(f"{url}/1", content=b"ef").status_code == 200
    fid = admin_client.post(f"{url}/finish").json()["file"]["id"]
    assert admin_client.get(f"/api/files/{fid}/download").content == b"abcdef"


def test_same_time_backup_and_pre_restore_snapshot(tmp_path, monkeypatch):
    class FixedTime(datetime):
        @classmethod
        def now(cls):
            return cls(2026, 12, 1, 2, 3, 4)

    monkeypatch.setattr(backup_svc, "datetime", FixedTime)
    monkeypatch.setattr(backup_svc, "BACKUP_DIR", tmp_path)
    monkeypatch.setattr(backup_svc, "KEEP", 1)
    monkeypatch.setattr(backup_svc, "MetaData", MagicMock())
    monkeypatch.setattr(backup_svc, "SessionLocal", MagicMock())
    legacy = tmp_path / "bs-backup-20200101-000000.json"
    legacy.write_text('{"tables": {}}')
    manual = tmp_path / "bs-backup-before-deploy.json.enc"
    manual.write_bytes(b"keep")
    assert backup_svc.read_backup_payload(legacy.name) == {"tables": {}}
    a = backup_svc.backup_now(rotate=False)
    b = backup_svc.backup_now(rotate=False)
    assert a["name"] != b["name"] and b["removed_old"] == 0
    assert len(backup_svc.list_backups()) == 3
    assert legacy.is_file() and backup_svc.read_backup_payload(a["name"])["format"] == 2
    backup_svc.backup_now()
    assert not legacy.exists() and manual.read_bytes() == b"keep"
    with pytest.raises(ValueError):
        backup_svc.backup_file(manual.name)


@pytest.mark.parametrize("fail_at", ["copy", "replace"])
def test_sync_backup_preserves_manual_files_and_reports_notification_failure(tmp_path, monkeypatch, fail_at):
    monkeypatch.setattr(backup_svc, "BACKUP_DIR", tmp_path)
    monkeypatch.setattr(backup_svc, "KEEP", 1)
    sync = tmp_path / "sync"
    sync.mkdir()
    settings = {"backup_sync_dir": str(sync), "backup_notify_webhook": "1"}
    monkeypatch.setattr(settings_svc, "get_setting", lambda db, key: settings[key])
    monkeypatch.setattr(webhook, "send_text", lambda *args: False)
    manual = sync / "bs-backup-manual.json.enc"
    manual.write_bytes(b"manual")
    old = sync / "bs-backup-20200101-000000.json.enc"
    old.write_bytes(b"old")
    name = "bs-backup-20261201-000000.json.enc"
    (tmp_path / name).write_bytes(b"new")
    (sync / name).write_bytes(b"previous")

    def interrupt(src, dst):
        # 只检查同步目录里由被测函数创建的临时文件，不向传入的路径写入。
        pending, = sync.glob(f".{name}.*.tmp")
        assert not pending.is_symlink() and pending.is_file()
        if fail_at == "copy":
            assert (Path(src), Path(dst)) == (tmp_path / name, pending)
        else:
            assert (Path(src), Path(dst)) == (pending, sync / name)
            assert pending.read_bytes() == b"new"
        raise OSError("disk error")

    with monkeypatch.context() as ctx:
        if fail_at == "copy":
            ctx.setattr(backup_svc.shutil, "copy2", interrupt)
        else:
            ctx.setattr(backup_svc.os, "replace", interrupt)
        with pytest.raises(OSError, match="disk error"):
            backup_svc.sync_backup(None, name)
    assert (sync / name).read_bytes() == b"previous" and old.is_file()
    assert len(list(sync.iterdir())) == 3
    result = backup_svc.sync_backup(None, name)
    assert result["notify_error"] and "notified" not in result
    assert (sync / name).read_bytes() == b"new"
    assert not old.exists() and manual.read_bytes() == b"manual"


def test_requirement_import_preserves_long_lists_and_extra_columns():
    doc = skeleton_doc("需求书")
    items = [f"业务规则 {i}" for i in range(75)]
    doc["chapters"]["rules"]["items"] = items
    row = ["服务端", "文件", r"D:\files\new", "额外说明"]
    doc["chapters"]["tech"]["stack_table"] = [row]
    normalized = normalize_doc(doc, "需求书")
    assert normalized["chapters"]["rules"]["items"] == items
    word = render_docx(normalized)
    assert [cell.text for cell in Document(word).tables[0].rows[1].cells] == row
    text, _ = extract_text("需求书.docx", word.getvalue())
    assert _split_md_row(next(line for line in text.splitlines() if "额外说明" in line)) == row
    with pytest.raises(ValueError, match="Word 文档解析失败"):
        extract_text("损坏.docx", b"not a document")


def test_ai_revision_preserves_imported_mode_and_omitted_fields(monkeypatch):
    base = skeleton_doc("导入稿")
    base["chapters"]["tech"]["stack_table"] = [["数据库", "SQLite"]]
    partial = {"chapters": {"tech": {"intro": "新版"}}}
    response = SimpleNamespace(status_code=200, json=lambda: {
        "choices": [{"message": {"content": json.dumps(partial)}}],
    })
    monkeypatch.setattr(ai, "get_ai_config", lambda db: {
        "key": "dummy", "base_url": "https://example.invalid", "model": "m", "timeout": 5,
    })
    monkeypatch.setattr(ai, "assert_safe_url", lambda url: None)
    from unittest.mock import AsyncMock
    monkeypatch.setattr(ai, "_post_json", AsyncMock(return_value=response))
    result = ai.revise_by_ai(None, base, "更改技术简介", "导入稿", None)
    assert result["mode"] == "imported"
    assert result["chapters"]["tech"]["intro"] == "新版"
    assert result["chapters"]["tech"]["stack_table"] == [["数据库", "SQLite"]]
    assert result["chapters"]["scope"]["items"] == []


def test_excel_preview_duplicate_custom_ids_and_large_price(admin_client, order_factory):
    existing = order_factory("既有单号")["id"]
    content = excel_io.build_workbook(
        ["单号", "标题", "品质", "代理", "真实价"],
        [[existing, "重复已存订单", "白色", "自接", 150],
         ["sample-A", "首个订单", "白色", "自接", "300.005"],
         ["sample-A", "文件内重复", "白色", "自接", 150],
         ["sample-B", "金额超限", "白色", "自接", "1e999"]],
    )
    resp = admin_client.post(
        "/api/excel/orders/import", files={"file": ("orders.xlsx", content, excel_io.XLSX_MEDIA_TYPE)},
        data={"dry_run": "1"},
    )
    assert resp.status_code == 200, resp.text
    assert [f["row"] for f in resp.json()["failed"]] == [2, 4, 5]
    assert resp.json()["preview"][0]["order_no"] == "sample-A"
    assert resp.json()["preview"][0]["owner_price"] == 300.01
