"""This PC's encrypted, user-requested draft snapshots (never API keys or chat logs)."""
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import os
import sqlite3
from uuid import uuid4

from .domain import Draft, KST, UserError
from .local_setup import dpapi


@dataclass(frozen=True)
class Snapshot:
    key: str
    version: int
    draft: Draft
    updated: str


def has_draft(draft):
    return bool(draft and (draft.title or draft.date or draft.due_date or
                           draft.tasks or draft.origin or draft.destination))


class DraftStore:
    def __init__(self, path=None, protect=dpapi):
        self.path = Path(path or os.getenv("SMA_DRAFT_DB") or
                         (Path.home() / "AppData" / "Local" / "SMA" / "drafts.sqlite3"))
        self.protect = protect

    def _open(self):
        return sqlite3.connect(self.path, timeout=3)

    def _snapshot(self, row):
        key, version, updated, payload = row
        return Snapshot(key, version, Draft.model_validate_json(self.protect(payload, False)), updated)

    def list(self):
        if not self.path.is_file():
            return []
        with closing(self._open()) as db:
            return [self._snapshot(row) for row in db.execute(
                "SELECT id, version, updated, payload FROM drafts ORDER BY updated DESC, id"
            )]

    def get(self, key):
        if not isinstance(key, str) or not key or not self.path.is_file():
            raise UserError("목록에서 보관한 초안을 골라주세요.")
        with closing(self._open()) as db:
            row = db.execute("SELECT id, version, updated, payload FROM drafts WHERE id=?", (key,)).fetchone()
        if row is None:
            raise UserError("이미 지워진 초안이에요. 보관함을 새로고침해 주세요.")
        return self._snapshot(row)

    def save(self, draft, existing=None):
        if not has_draft(draft):
            raise UserError("먼저 저장할 초안을 만들어 주세요.")
        updated = datetime.now(KST).isoformat()
        payload = self.protect(draft.model_dump_json().encode("utf-8"), True)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self._open()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS drafts (
                id TEXT PRIMARY KEY, version INTEGER NOT NULL, updated TEXT NOT NULL, payload BLOB NOT NULL
            )""")
            if existing is None:
                key, version = uuid4().hex, 1
                db.execute("INSERT INTO drafts VALUES (?, ?, ?, ?)", (key, version, updated, payload))
            else:
                key, old = existing
                version = old + 1
                if not db.execute(
                    "UPDATE drafts SET version=?, updated=?, payload=? WHERE id=? AND version=?",
                    (version, updated, payload, key, old)
                ).rowcount:
                    raise UserError("다른 창에서 수정하거나 지운 초안이에요. 다시 열거나 새 복사본으로 저장하세요.")
        return Snapshot(key, version, draft, updated)

    def delete(self, key, version):
        if not self.path.is_file():
            raise UserError("보관된 초안이 없어요.")
        with closing(self._open()) as db, db:
            db.execute("PRAGMA secure_delete=ON")
            if not db.execute("DELETE FROM drafts WHERE id=? AND version=?", (key, version)).rowcount:
                raise UserError("다른 창에서 수정하거나 지운 초안이에요. 다시 확인해 주세요.")
