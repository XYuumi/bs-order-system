"""从备份恢复数据（支持加密 .json.enc 与旧版明文 .json）。

用法（server 目录）：
  .venv/Scripts/python.exe scripts/restore_backup.py [备份文件名或路径]
默认仅预检，不传路径时检查 BACKUP_DIR 的最新备份。写入必须指定文件、--apply 和 --confirm-db 库名。
恢复前会自动为当前数据库生成一份加密快照；只清理/恢复备份中存在的表，
按外键子表先删、父表先插的顺序执行。表名只来自 SQLAlchemy 模型白名单。
"""
from __future__ import annotations

import argparse
import re
import sys
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, ".")

from sqlalchemy import MetaData, select, text  # noqa: E402

from app.config import BACKUP_DIR, DB_NAME  # noqa: E402
from app.database import SessionLocal, engine  # noqa: E402
from app.models import Base  # noqa: E402
from app.services.backup_svc import _backup_files, backup_now, read_backup_payload  # noqa: E402

SAFE_TABLE_RE = re.compile(r"^[a-z_][a-z0-9_]*$")


def _coerce(value, column):
    if value is None:
        return None
    type_name = type(column.type).__name__
    if isinstance(value, dict) and "__hex__" in value:
        return bytes.fromhex(value["__hex__"])
    if type_name == "Date":
        return date.fromisoformat(str(value)[:10])
    if type_name == "DateTime":
        return datetime.fromisoformat(str(value))
    if type_name in ("Numeric", "DECIMAL"):
        return Decimal(str(value))
    if type_name in ("BigInteger", "SmallInteger", "Integer"):
        return int(value)
    return value


def _latest_backup() -> Path:
    files = _backup_files(BACKUP_DIR)
    if not files:
        raise RuntimeError("backups 目录中没有备份文件")
    return files[0]


def _read_external(path: Path) -> dict:
    """读取 backups 目录外的备份（解密逻辑复用 backup_svc 的密钥）。"""
    import json

    from app.services.backup_svc import _fernet

    raw = path.read_bytes()
    if path.suffix == ".enc":
        raw = _fernet().decrypt(raw)
    data = json.loads(raw.decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("tables"), dict):
        raise RuntimeError("备份格式不正确")
    return data


def _model_map() -> dict[str, type]:
    """表名 -> ORM 模型（只允许代码里声明的表）。"""
    result = {}
    for mapper in Base.registry.mappers:
        model = mapper.class_
        name = getattr(model, "__tablename__", "")
        if name and SAFE_TABLE_RE.match(name):
            result[name] = model
    return result


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?", help="备份文件，默认只读预检最新备份")
    parser.add_argument("--apply", action="store_true", help="覆盖目标库中备份所含表的数据")
    parser.add_argument("--confirm-db", help="再次输入目标数据库名")
    args = parser.parse_args(argv[1:])
    if args.apply and (not args.file or not DB_NAME or args.confirm_db != DB_NAME):
        parser.error("覆盖恢复必须显式指定文件，并用 --confirm-db 确认目标库名")
    if args.file:
        path = Path(args.file)
        if not path.is_absolute():
            path = BACKUP_DIR / path
        path = path.resolve()
    else:
        path = _latest_backup()
    if not path.is_file():
        raise RuntimeError(f"备份不存在: {path}")

    # CLI 显式传入的离线副本可能已改名。自动选择和网站管理仍只接受系统命名。
    payload = _read_external(path) if args.file else read_backup_payload(path.name)

    meta = MetaData()
    meta.reflect(bind=engine)
    models = _model_map()
    included_names = [
        table.name for table in meta.sorted_tables
        if table.name in models and table.name in payload["tables"]
    ]

    if not included_names:
        raise RuntimeError("未找到可恢复的业务表，请先核对目标库结构")
    unknown = set(payload["tables"]) - set(included_names)
    if unknown:
        raise RuntimeError(f"备份包含目标库未映射的表，已停止: {sorted(unknown)}")
    print(f"[preflight] 文件 {path.name}，目标库 {DB_NAME}")
    for name in included_names:
        rows = payload["tables"][name]
        table = models[name].__table__
        keys = set(table.primary_key.columns.keys())
        if not isinstance(rows, list) or not rows:
            raise RuntimeError(f"{name} 为空或格式错误，拒绝清表")
        for row in rows:
            if not isinstance(row, dict) or not keys.issubset(row) or set(row) - set(table.columns.keys()):
                raise RuntimeError(f"{name} 行缺少主键或存在未知字段，已停止")
            for key, val in row.items():
                _coerce(val, table.columns[key])
        print(f"  {name}: {len(rows)} 行")

    total = 0
    db = SessionLocal()
    try:
        if db.scalar(text("SELECT DATABASE()")) != DB_NAME:
            raise RuntimeError("实际数据库与配置不符，已停止")
        # 即使未主动 DELETE，父表清空也可能级联删除或置空未纳入恢复的子表。
        for table in meta.sorted_tables:
            if table.name in included_names:
                continue
            refs = [fk for fk in table.foreign_keys if fk.column.table.name in included_names]
            if refs and db.scalar(select(1).select_from(table).limit(1)):
                raise RuntimeError(f"{table.name} 依赖待覆盖的表且已有数据，拒绝部分恢复")
        if not args.apply:
            print("[preflight] 只读预检通过，未写入。仍需在隔离库演练并单独核验附件。")
            return 0
        # 生成快照时禁止轮转，避免待恢复的历史备份被挤出保留列表。
        snapshot = backup_now(rotate=False)
        print(f"[restore] 当前库快照: {snapshot['name']}")
        # 子表先清空；只处理备份中存在的表，避免清掉新版本新增表。
        for name in reversed(included_names):
            db.query(models[name]).delete(synchronize_session=False)
        # 父表先写入。
        for name in included_names:
            model = models[name]
            rows = payload["tables"].get(name) or []
            if not rows:
                continue
            columns = {c.name: c for c in model.__table__.columns}
            mappings = [
                {col: _coerce(row.get(col), columns[col]) for col in columns if col in row}
                for row in rows
            ]
            # 自关联代理层级中，上级 ID 可能晚于下级。先恢复账号再挂接层级。
            parents = []
            if name == "sys_user":
                for row in mappings:
                    if row.get("parent_id") is not None:
                        parents.append({"id": row["id"], "parent_id": row.pop("parent_id")})
            db.bulk_insert_mappings(model, mappings, render_nulls=True)
            if parents:
                db.bulk_update_mappings(model, parents)
            total += len(mappings)
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    print(f"[restore] 完成：{total} 行，{len(included_names)} 张表（来源 {path.name}）")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
