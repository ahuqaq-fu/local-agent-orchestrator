"""SQLite WAL 并发账本初始化与核心数据表操作。"""

from __future__ import annotations

import json
import secrets
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlparse

from app.config import BUILTIN_TOOL_POOL, DB_PATH


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS agent_registry (
    agent_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    adapter_type TEXT NOT NULL CHECK (adapter_type IN ('official_api', 'local_http', 'cli_mcp', 'web_playwright')),
    endpoint_config TEXT NOT NULL,
    key_ref TEXT,
    capabilities TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'idle' CHECK (status IN ('idle', 'busy', 'cooldown', 'disabled')),
    last_test_ok INTEGER NOT NULL DEFAULT 0,
    last_test_msg TEXT DEFAULT '尚未测试',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS workflow_slots (
    slot_id TEXT PRIMARY KEY,
    flow_id TEXT NOT NULL,
    step_order INTEGER NOT NULL,
    role_name TEXT NOT NULL,
    bound_agent_id TEXT,
    required_capabilities TEXT NOT NULL,
    skill_path TEXT,
    require_approval INTEGER NOT NULL DEFAULT 0,
    ask_popup INTEGER NOT NULL DEFAULT 0,
    timeout_skip_sec INTEGER NOT NULL DEFAULT 180,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS task_envelopes (
    task_id TEXT PRIMARY KEY,
    flow_id TEXT NOT NULL,
    current_slot_id TEXT,
    author_agent TEXT,
    envelope_json TEXT NOT NULL,
    lock_state TEXT NOT NULL DEFAULT 'unlocked',
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS execution_logs (
    log_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    slot_id TEXT,
    agent_id TEXT,
    status TEXT NOT NULL,
    summary TEXT,
    duration_ms INTEGER,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ntfy_cmd_history (
    cmd_id TEXT PRIMARY KEY,
    action TEXT NOT NULL,
    executed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS user_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS gate_decisions (
    gate_id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    decision TEXT NOT NULL,
    source TEXT NOT NULL,
    decided_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_execution_logs_task_id ON execution_logs(task_id);
CREATE INDEX IF NOT EXISTS idx_task_envelopes_updated_at ON task_envelopes(updated_at DESC);
"""


def _row_to_agent_dict(row: sqlite3.Row) -> dict[str, Any]:
    raw_cfg = row["endpoint_config"]
    raw_caps = row["capabilities"]
    try:
        endpoint_config = json.loads(raw_cfg) if raw_cfg else {}
    except json.JSONDecodeError:
        endpoint_config = {}
    try:
        capabilities = json.loads(raw_caps) if raw_caps else []
    except json.JSONDecodeError:
        capabilities = []
    return {
        "agent_id": row["agent_id"],
        "display_name": row["display_name"],
        "adapter_type": row["adapter_type"],
        "endpoint_config": endpoint_config,
        "key_ref": row["key_ref"],
        "has_api_key": bool(row["key_ref"]),
        "capabilities": capabilities,
        "status": row["status"],
        "last_test_ok": bool(row["last_test_ok"]),
        "last_test_msg": row["last_test_msg"] or "尚未测试",
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


class Database:
    """SQLite WAL 账本管理器（兼容中文与空格路径）。"""

    def __init__(self, db_path: Path | str | None = None) -> None:
        self.db_path: Path = Path(db_path).resolve() if db_path is not None else DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)
            # 兼容已有旧版数据库平滑迁移：补充 require_approval / ask_popup / timeout_skip_sec 字段
            cols = {
                str(r["name"])
                for r in conn.execute("PRAGMA table_info(workflow_slots);").fetchall()
            }
            if "bots" not in cols:
                conn.execute("ALTER TABLE workflow_slots ADD COLUMN bots TEXT NOT NULL DEFAULT '[]'")
            if "require_approval" not in cols:
                conn.execute(
                    "ALTER TABLE workflow_slots ADD COLUMN require_approval INTEGER NOT NULL DEFAULT 0;"
                )
            if "ask_popup" not in cols:
                conn.execute(
                    "ALTER TABLE workflow_slots ADD COLUMN ask_popup INTEGER NOT NULL DEFAULT 0;"
                )
                conn.execute(
                    "UPDATE workflow_slots SET ask_popup = require_approval WHERE require_approval = 1;"
                )
            if "timeout_skip_sec" not in cols:
                conn.execute(
                    "ALTER TABLE workflow_slots ADD COLUMN timeout_skip_sec INTEGER NOT NULL DEFAULT 180;"
                )
            if "enabled" not in cols:
                conn.execute(
                    "ALTER TABLE workflow_slots ADD COLUMN enabled INTEGER NOT NULL DEFAULT 1;"
                )
            # 平滑迁移旧版 agent_registry CHECK 约束，允许 web_playwright 网页端执行器
            tbl_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='agent_registry';"
            ).fetchone()
            tbl_sql = str(tbl_row["sql"]) if tbl_row and tbl_row["sql"] else ""
            if tbl_sql and "web_playwright" not in tbl_sql:
                conn.executescript(
                    """
                    ALTER TABLE agent_registry RENAME TO agent_registry_old;
                    CREATE TABLE agent_registry (
                        agent_id TEXT PRIMARY KEY,
                        display_name TEXT NOT NULL,
                        adapter_type TEXT NOT NULL CHECK (adapter_type IN ('official_api', 'local_http', 'cli_mcp', 'web_playwright')),
                        endpoint_config TEXT NOT NULL,
                        key_ref TEXT,
                        capabilities TEXT NOT NULL,
                        status TEXT NOT NULL DEFAULT 'idle' CHECK (status IN ('idle', 'busy', 'cooldown', 'disabled')),
                        last_test_ok INTEGER NOT NULL DEFAULT 0,
                        last_test_msg TEXT DEFAULT '尚未测试',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    );
                    INSERT INTO agent_registry SELECT * FROM agent_registry_old;
                    DROP TABLE agent_registry_old;
                    """
                )
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES ('view_mode', 'pipeline');"
            )
            conn.execute(
                "INSERT OR IGNORE INTO settings (key, value) VALUES ('ui_theme', 'comic');"
            )
            # 零硬编码安全原则：绝不写入任何固定默认 PIN；清理旧表残留，仅迁移用户曾自定义过的非弱口令至 user_settings
            legacy_pin_row = conn.execute(
                "SELECT value FROM settings WHERE key = 'remote_pin';"
            ).fetchone()
            if legacy_pin_row is not None:
                legacy_val = str(legacy_pin_row["value"] or "").strip()
                existing_user_pin = conn.execute(
                    "SELECT value FROM user_settings WHERE key = 'remote_pin';"
                ).fetchone()
                if existing_user_pin is None and legacy_val and legacy_val not in ("8848", "0000", "1111", "1234"):
                    conn.execute(
                        "INSERT INTO user_settings (key, value, updated_at) VALUES ('remote_pin', ?, ?);",
                        (legacy_val, _utc_now()),
                    )
                conn.execute("DELETE FROM settings WHERE key = 'remote_pin';")

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM settings WHERE key = ?;",
                (key,),
            ).fetchone()
            return str(row["value"]) if row else default

    def set_setting(self, key: str, value: str) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO settings (key, value) VALUES (?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value;
                """,
                (key, str(value)),
            )

    def get_user_setting(self, key: str, default: str | None = None) -> str | None:
        """从 user_settings 读取使用者自主设定的动态配置（如 remote_pin、防爆破状态等）。"""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT value FROM user_settings WHERE key = ?;",
                (key,),
            ).fetchone()
            return str(row["value"]) if row else default

    def set_user_setting(self, key: str, value: str) -> None:
        """写入或更新 user_settings 配置项。"""
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO user_settings (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at;
                """,
                (key, str(value), _utc_now()),
            )

    def increment_user_setting(self, key: str, delta: int = 1) -> int:
        """原子递增 user_settings 整型计数（单条 SQLite 事务防并发竞态丢失）。"""
        now = _utc_now()
        step = int(delta)
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO user_settings (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = CAST(COALESCE(CAST(value AS INTEGER), 0) + ? AS TEXT),
                    updated_at = excluded.updated_at;
                """,
                (key, str(step), now, step),
            )
            row = conn.execute(
                "SELECT value FROM user_settings WHERE key = ?;",
                (key,),
            ).fetchone()
            try:
                return int(row["value"]) if row else step
            except (TypeError, ValueError):
                return step

    def delete_user_setting(self, key: str) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM user_settings WHERE key = ?;", (key,))

    def claim_gate_decision(
        self,
        *,
        gate_id: str,
        task_id: str,
        decision: str,
        source: str,
    ) -> bool:
        """SQLite 原子并发卡点锁：防止手机按钮点击与后台超时自动跳过在同一瞬间重复流转。"""
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO gate_decisions (gate_id, task_id, decision, source, decided_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (gate_id, task_id, decision, source, _utc_now()),
            )
            return cur.rowcount == 1

    def get_gate_decision(self, gate_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM gate_decisions WHERE gate_id = ?;",
                (gate_id,),
            ).fetchone()
            return dict(row) if row is not None else None

    def get_all_settings(self) -> dict[str, str]:
        with self.connect() as conn:
            rows = conn.execute("SELECT key, value FROM settings ORDER BY key ASC;").fetchall()
            return {str(r["key"]): str(r["value"]) for r in rows}

    def get_journal_mode(self) -> str:
        with self.connect() as conn:
            row = conn.execute("PRAGMA journal_mode;").fetchone()
            return str(row[0]).lower() if row else ""

    def list_tables(self) -> list[str]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name;"
            ).fetchall()
            return [str(r["name"]) for r in rows]

    def create_agent(
        self,
        *,
        display_name: str,
        adapter_type: str,
        endpoint_config: dict[str, Any],
        capabilities: list[str],
        key_ref: str | None = None,
        status: str = "idle",
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        # 双重保险：写入数据库前强制剥离任何可能的明文密钥字段
        safe_cfg = {
            k: v
            for k, v in endpoint_config.items()
            if k.lower() not in {"api_key", "apikey", "secret", "password", "token"}
        }
        aid = agent_id or f"agent_{secrets.token_hex(4)}"
        now = _utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO agent_registry (
                    agent_id, display_name, adapter_type, endpoint_config,
                    key_ref, capabilities, status, last_test_ok, last_test_msg,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 0, '尚未测试', ?, ?)
                """,
                (
                    aid,
                    display_name.strip(),
                    adapter_type,
                    json.dumps(safe_cfg, ensure_ascii=False),
                    key_ref,
                    json.dumps(capabilities, ensure_ascii=False),
                    status,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM agent_registry WHERE agent_id = ?", (aid,)
            ).fetchone()
        return _row_to_agent_dict(row)

    def get_agent(self, agent_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM agent_registry WHERE agent_id = ?", (agent_id,)
            ).fetchone()
        return _row_to_agent_dict(row) if row else None

    def list_agents(
        self,
        *,
        capability: str | None = None,
        status: str | None = None,
        adapter_type: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if status:
            clauses.append("status = ?")
            params.append(status)
        if adapter_type:
            clauses.append("adapter_type = ?")
            params.append(adapter_type)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM agent_registry {where} ORDER BY created_at DESC;"
        with self.connect() as conn:
            rows = conn.execute(sql, params).fetchall()

        agents = [_row_to_agent_dict(r) for r in rows]
        if capability:
            cap = capability.strip().lower()
            agents = [a for a in agents if cap in [c.lower() for c in a["capabilities"]]]
        return agents

    def update_agent(
        self,
        agent_id: str,
        *,
        display_name: str | None = None,
        endpoint_config: dict[str, Any] | None = None,
        capabilities: list[str] | None = None,
        key_ref: str | None = None,
        status: str | None = None,
    ) -> dict[str, Any] | None:
        existing = self.get_agent(agent_id)
        if not existing:
            return None

        next_name = display_name.strip() if display_name is not None else existing["display_name"]
        next_cfg = existing["endpoint_config"]
        if endpoint_config is not None:
            next_cfg = {
                k: v
                for k, v in endpoint_config.items()
                if k.lower() not in {"api_key", "apikey", "secret", "password", "token"}
            }
        next_caps = capabilities if capabilities is not None else existing["capabilities"]
        next_key_ref = key_ref if key_ref is not None else existing["key_ref"]
        next_status = status if status is not None else existing["status"]
        now = _utc_now()

        with self.connect() as conn:
            conn.execute(
                """
                UPDATE agent_registry
                SET display_name = ?, endpoint_config = ?, key_ref = ?,
                    capabilities = ?, status = ?, updated_at = ?
                WHERE agent_id = ?
                """,
                (
                    next_name,
                    json.dumps(next_cfg, ensure_ascii=False),
                    next_key_ref,
                    json.dumps(next_caps, ensure_ascii=False),
                    next_status,
                    now,
                    agent_id,
                ),
            )
            row = conn.execute(
                "SELECT * FROM agent_registry WHERE agent_id = ?", (agent_id,)
            ).fetchone()
        return _row_to_agent_dict(row) if row else None

    def update_test_result(
        self, agent_id: str, *, ok: bool, message: str
    ) -> dict[str, Any] | None:
        now = _utc_now()
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE agent_registry
                SET last_test_ok = ?, last_test_msg = ?, updated_at = ?
                WHERE agent_id = ?
                """,
                (1 if ok else 0, message[:500], now, agent_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                "SELECT * FROM agent_registry WHERE agent_id = ?", (agent_id,)
            ).fetchone()
        return _row_to_agent_dict(row) if row else None

    def delete_agent(self, agent_id: str) -> dict[str, Any] | None:
        existing = self.get_agent(agent_id)
        if not existing:
            return None
        with self.connect() as conn:
            conn.execute("DELETE FROM agent_registry WHERE agent_id = ?", (agent_id,))
        return existing

    def get_registered_local_ports(self) -> set[int]:
        """收集已注册 local_http 服务占用的本机端口，供扫描器标记已注册状态。"""
        ports: set[int] = set()
        for agent in self.list_agents(adapter_type="local_http"):
            base_url = str(agent.get("endpoint_config", {}).get("base_url", ""))
            try:
                parsed = urlparse(base_url)
                if parsed.port:
                    ports.add(int(parsed.port))
            except Exception:
                continue
        return ports

    def ensure_builtin_tool_pool(self) -> list[dict[str, Any]]:
        """确保内置执行工具池（Antigravity + 5 大网页端 AI）存在于本地账本中（幂等，不覆盖用户修改）。"""
        now = _utc_now()
        with self.connect() as conn:
            for item in BUILTIN_TOOL_POOL:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO agent_registry (
                        agent_id, display_name, adapter_type, endpoint_config,
                        key_ref, capabilities, status, last_test_ok, last_test_msg,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, NULL, ?, 'idle', 0, '内置执行器（点击测试或首次执行登录）', ?, ?)
                    """,
                    (
                        item["agent_id"],
                        item["display_name"],
                        item["adapter_type"],
                        json.dumps(item["endpoint_config"], ensure_ascii=False),
                        json.dumps(item["capabilities"], ensure_ascii=False),
                        now,
                        now,
                    ),
                )
        return self.list_agents()

    # -------- workflow_slots 操作 --------
    def ensure_default_workflow_slots(
        self,
        flow_id: str = "default",
        *,
        upgrade_legacy: bool = False,
    ) -> list[dict[str, Any]]:
        """若工作流槽位为空（或生产启动检测到旧版默认 3 步模板），初始化 4 大标准业务岗位。"""
        existing = self.list_workflow_slots(flow_id)
        if existing:
            if upgrade_legacy and len(existing) == 3:
                legacy_names = {s["role_name"] for s in existing}
                if legacy_names == {"需求拆解与规划", "核心执行与生成", "质量审查与校对"}:
                    existing = []
            if existing:
                return existing

        # 检查是否已注册内置执行器，若存在则默认绑定对应工具
        known_ids = {a["agent_id"] for a in self.list_agents()}
        gemini_id = "builtin_web_gemini" if "builtin_web_gemini" in known_ids else None
        agy_id = "builtin_antigravity" if "builtin_antigravity" in known_ids else None

        defaults = [
            {
                "slot_id": "slot_step_1",
                "step_order": 1,
                "role_name": "需求分析员",
                "bound_agent_id": gemini_id,
                "required_capabilities": ["reasoning"],
                "skill_path": "skills_builtin/01_requirement_analyst.md",
                "require_approval": False,
                "ask_popup": False,
                "timeout_skip_sec": 180,
            },
            {
                "slot_id": "slot_step_2",
                "step_order": 2,
                "role_name": "工作实干家",
                "bound_agent_id": agy_id,
                "required_capabilities": ["reasoning", "coding"],
                "skill_path": "skills_builtin/02_worker.md",
                "require_approval": False,
                "ask_popup": False,
                "timeout_skip_sec": 180,
            },
            {
                "slot_id": "slot_step_3",
                "step_order": 3,
                "role_name": "文案编辑员",
                "bound_agent_id": None,
                "required_capabilities": ["text"],
                "skill_path": "skills_builtin/03_copy_editor.md",
                "require_approval": False,
                "ask_popup": False,
                "timeout_skip_sec": 180,
            },
            {
                "slot_id": "slot_step_4",
                "step_order": 4,
                "role_name": "审查员",
                "bound_agent_id": agy_id,
                "required_capabilities": ["reasoning", "coding"],
                "skill_path": "skills_builtin/04_reviewer_pro.md",
                "require_approval": True,
                "ask_popup": True,
                "timeout_skip_sec": 180,
            },
        ]
        return self.replace_workflow_slots(flow_id, defaults)

    def list_workflow_slots(self, flow_id: str = "default") -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM workflow_slots
                WHERE flow_id = ?
                ORDER BY step_order ASC, slot_id ASC
                """,
                (flow_id,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for r in rows:
            try:
                caps = json.loads(r["required_capabilities"]) if r["required_capabilities"] else []
            except json.JSONDecodeError:
                caps = []
            keys = r.keys()
            req_app = bool(r["require_approval"]) if "require_approval" in keys else False
            ask_pop = bool(r["ask_popup"]) if "ask_popup" in keys else req_app
            timeout_sec = int(r["timeout_skip_sec"]) if ("timeout_skip_sec" in keys and r["timeout_skip_sec"] is not None) else 180
            is_enabled = bool(r["enabled"]) if ("enabled" in keys and r["enabled"] is not None) else True
            result.append(
                {
                    "slot_id": r["slot_id"],
                    "flow_id": r["flow_id"],
                    "step_order": int(r["step_order"]),
                    "role_name": r["role_name"],
                    "bound_agent_id": r["bound_agent_id"],
                    "bots": json.loads(r["bots"]),
                    "required_capabilities": caps,
                    "skill_path": r["skill_path"],
                    "require_approval": req_app or ask_pop,
                    "ask_popup": ask_pop or req_app,
                    "timeout_skip_sec": max(0, min(3600, timeout_sec)),
                    "enabled": is_enabled,
                    "updated_at": r["updated_at"],
                }
            )
        return result

    def replace_workflow_slots(
        self,
        flow_id: str,
        slots: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """原子化替换指定工作流的全部岗位槽位（支持自由换位、增删、改绑、换技能、弹窗询问开关与超时自动跳过秒数）。"""
        now = _utc_now()
        ordered = sorted(slots, key=lambda s: int(s["step_order"]))
        with self.connect() as conn:
            conn.execute("DELETE FROM workflow_slots WHERE flow_id = ?", (flow_id,))
            for idx, item in enumerate(ordered, start=1):
                slot_id = str(item.get("slot_id") or "").strip() or f"slot_{secrets.token_hex(4)}"
                step_order = int(item.get("step_order") or idx)
                role_name = str(item["role_name"]).strip()
                bound_agent_id = str(item.get("bound_agent_id") or "").strip() or None
                req_caps = [str(c).strip() for c in (item.get("required_capabilities") or ["text"]) if str(c).strip()]
                if not req_caps:
                    req_caps = ["text"]
                skill_path = str(item.get("skill_path") or "").strip() or None
                raw_ask = item.get("ask_popup")
                raw_req = item.get("require_approval")
                if raw_ask is not None:
                    popup_flag = 1 if raw_ask else 0
                else:
                    popup_flag = 1 if raw_req else 0
                raw_timeout = item.get("timeout_skip_sec", 180)
                try:
                    timeout_skip_sec = max(0, min(3600, int(raw_timeout)))
                except (TypeError, ValueError):
                    timeout_skip_sec = 180
                enabled_flag = 1 if item.get("enabled", True) else 0
                conn.execute(
                    """
                    INSERT INTO workflow_slots (
                        slot_id, flow_id, step_order, role_name,
                        bound_agent_id, required_capabilities, skill_path,
                        require_approval, ask_popup, timeout_skip_sec, enabled, updated_at, bots
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        slot_id,
                        flow_id,
                        step_order,
                        role_name,
                        bound_agent_id,
                        json.dumps(req_caps, ensure_ascii=False),
                        skill_path,
                        popup_flag,
                        popup_flag,
                        timeout_skip_sec,
                        enabled_flag,
                        now,
                        json.dumps(item.get("bots", []), ensure_ascii=False),
                    ),
                )
        return self.list_workflow_slots(flow_id)

    # -------- task_envelopes 乐观锁账本操作 --------
    def create_task_envelope(
        self,
        *,
        task_id: str,
        flow_id: str,
        current_slot_id: str | None,
        author_agent: str | None,
        envelope_data: dict[str, Any],
        lock_state: str = "running",
    ) -> dict[str, Any]:
        now = _utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO task_envelopes (
                    task_id, flow_id, current_slot_id, author_agent,
                    envelope_json, lock_state, version, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    task_id,
                    flow_id,
                    current_slot_id,
                    author_agent,
                    json.dumps(envelope_data, ensure_ascii=False),
                    lock_state,
                    now,
                ),
            )
        created = self.get_task_envelope(task_id)
        assert created is not None
        return created

    def get_task_envelope(self, task_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM task_envelopes WHERE task_id = ?", (task_id,)
            ).fetchone()
        if not row:
            return None
        try:
            env = json.loads(row["envelope_json"]) if row["envelope_json"] else {}
        except json.JSONDecodeError:
            env = {}
        return {
            "task_id": row["task_id"],
            "flow_id": row["flow_id"],
            "current_slot_id": row["current_slot_id"],
            "author_agent": row["author_agent"],
            "envelope": env,
            "envelope_json": row["envelope_json"],
            "lock_state": row["lock_state"],
            "version": int(row["version"]),
            "updated_at": row["updated_at"],
        }

    def list_task_envelopes(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM task_envelopes
                ORDER BY updated_at DESC
                LIMIT ?
                """,
                (max(1, min(200, int(limit))),),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            try:
                env = json.loads(row["envelope_json"]) if row["envelope_json"] else {}
            except json.JSONDecodeError:
                env = {}
            out.append(
                {
                    "task_id": row["task_id"],
                    "flow_id": row["flow_id"],
                    "current_slot_id": row["current_slot_id"],
                    "author_agent": row["author_agent"],
                    "envelope": env,
                    "lock_state": row["lock_state"],
                    "version": int(row["version"]),
                    "updated_at": row["updated_at"],
                }
            )
        return out

    def update_envelope_cas_once(
        self,
        *,
        task_id: str,
        expected_version: int,
        envelope_data: dict[str, Any],
        current_slot_id: str | None,
        author_agent: str | None,
        lock_state: str | None = None,
    ) -> bool:
        """执行单次带版本号校验的乐观锁条件更新（CAS）。"""
        now = _utc_now()
        env_json = json.dumps(envelope_data, ensure_ascii=False)
        with self.connect() as conn:
            if lock_state is not None:
                cur = conn.execute(
                    """
                    UPDATE task_envelopes
                    SET envelope_json = ?, current_slot_id = ?, author_agent = ?,
                        lock_state = ?, version = version + 1, updated_at = ?
                    WHERE task_id = ? AND version = ?
                    """,
                    (
                        env_json,
                        current_slot_id,
                        author_agent,
                        lock_state,
                        now,
                        task_id,
                        int(expected_version),
                    ),
                )
            else:
                cur = conn.execute(
                    """
                    UPDATE task_envelopes
                    SET envelope_json = ?, current_slot_id = ?, author_agent = ?,
                        version = version + 1, updated_at = ?
                    WHERE task_id = ? AND version = ?
                    """,
                    (
                        env_json,
                        current_slot_id,
                        author_agent,
                        now,
                        task_id,
                        int(expected_version),
                    ),
                )
            return cur.rowcount == 1

    # -------- execution_logs 审计日志操作 --------
    def add_execution_log(
        self,
        *,
        task_id: str,
        slot_id: str | None,
        agent_id: str | None,
        status: str,
        summary: str,
        duration_ms: int = 0,
    ) -> dict[str, Any]:
        log_id = f"log_{secrets.token_hex(5)}"
        now = _utc_now()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO execution_logs (
                    log_id, task_id, slot_id, agent_id, status, summary, duration_ms, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (log_id, task_id, slot_id, agent_id, status, summary[:1000], int(duration_ms), now),
            )
        return {
            "log_id": log_id,
            "task_id": task_id,
            "slot_id": slot_id,
            "agent_id": agent_id,
            "status": status,
            "summary": summary[:1000],
            "duration_ms": int(duration_ms),
            "created_at": now,
        }

    def list_execution_logs(self, task_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM execution_logs
                WHERE task_id = ?
                ORDER BY rowid ASC
                """,
                (task_id,),
            ).fetchall()
        return [
            {
                "log_id": r["log_id"],
                "task_id": r["task_id"],
                "slot_id": r["slot_id"],
                "agent_id": r["agent_id"],
                "status": r["status"],
                "summary": r["summary"] or "",
                "duration_ms": int(r["duration_ms"] or 0),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    # -------- ntfy_cmd_history 手机遥控幂等记录 --------
    def delete_task_record(self, task_id: str) -> bool:
        """删除单条历史问题及其关联的执行日志与卡点决策记录。"""
        with self.connect() as conn:
            conn.execute("DELETE FROM execution_logs WHERE task_id = ?", (task_id,))
            conn.execute("DELETE FROM gate_decisions WHERE task_id = ?", (task_id,))
            cur = conn.execute("DELETE FROM task_envelopes WHERE task_id = ?", (task_id,))
            return cur.rowcount > 0

    def has_ntfy_cmd(self, cmd_id: str) -> bool:
        """只读检查手机指令 ID 是否已执行过（用于断网重连重传前置去重，避免误触 PIN 失败计数）。"""
        with self.connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM ntfy_cmd_history WHERE cmd_id = ? LIMIT 1;",
                (cmd_id.strip(),),
            ).fetchone()
            return row is not None

    def record_ntfy_cmd_if_new(self, cmd_id: str, action: str) -> bool:
        """原子记录手机指令 ID；若已存在返回 False（防重放），首次返回 True。"""
        now = _utc_now()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO ntfy_cmd_history (cmd_id, action, executed_at)
                VALUES (?, ?, ?)
                """,
                (cmd_id.strip(), action.strip(), now),
            )
            return cur.rowcount == 1

    def list_ntfy_cmd_history(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM ntfy_cmd_history
                ORDER BY executed_at DESC
                LIMIT ?
                """,
                (max(1, min(200, int(limit))),),
            ).fetchall()
        return [
            {
                "cmd_id": r["cmd_id"],
                "action": r["action"],
                "executed_at": r["executed_at"],
            }
            for r in rows
        ]
