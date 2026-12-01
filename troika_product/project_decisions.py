"""Project decision commands and version history for owner-scoped notes."""

from dataclasses import replace
import re
import time

from troika_product.automatic_memory import _NO_CAPTURE, _UNSAFE
from troika_product.project_conversations import _GLOBAL


DECISION_SCHEMA = """
CREATE TABLE IF NOT EXISTS troika_decision_versions (
    id INTEGER PRIMARY KEY,
    note_id TEXT NOT NULL REFERENCES troika_project_notes(id) ON DELETE CASCADE,
    content TEXT NOT NULL, source TEXT NOT NULL, created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_troika_versions_note ON troika_decision_versions(note_id,id);
"""
_REMEMBER = re.compile(r"^(?:тройка[, ]+)?запомни\b[, :—-]*(.*)$", re.I | re.S)
_DECIDED = re.compile(r"^(?:мы\s+)?(?:решили|договорились|решено)(?:\s*[,—:]\s*|\s+)(.+)", re.I | re.S)
_VAGUE = re.compile(r"(?:делаем так|так и делаем|именно так|это|так)[.!]?", re.I)


def handle_decision(store, memory, principal, turn, history):
    if turn.reply:
        return turn
    text = turn.message.strip()
    if turn.project_id:
        change = re.fullmatch(r"исправь решение(?: «([^»]+)»)? на (.+)", text, re.I)
        remove = re.fullmatch(r"удали решение(?: «([^»]+)»)?[.!]?", text, re.I)
        if change or remove:
            old = (change or remove).group(1)
            notes = [n for n in store.list_notes(principal, project_id=turn.project_id, limit=100)
                     if n["kind"] == "decision" and (not old or n["content"].casefold() == old.casefold())]
            if len(notes) != 1:
                return replace(turn, reply="Какое решение изменить? Укажите его текст в кавычках.")
            note = notes[0]
            content = change.group(2).strip(" «»") if change else None
            if change and not 2 <= len(content) <= 4000:
                return replace(turn, reply="Как сформулировать новое решение?")
            store.change_decision(principal, turn.project_id, note["id"], source=turn.session_id,
                                  content=content, delete=bool(remove))
            name = store.card(principal, turn.project_id)["name"]
            verb = "Исправила" if change else "Удалила"
            return replace(turn, reply=f"{verb} решение для проекта «{name}».")
    explicit = _REMEMBER.match(text)
    automatic = _DECIDED.match(text) if turn.project_id else None
    if not explicit and not automatic:
        return turn
    def reply(value):
        return replace(turn, reply=value)
    if automatic and not memory.preferences(principal)["automatic_enabled"]:
        return turn
    content = (explicit or automatic).group(1).strip()
    global_rule = bool(_GLOBAL.search(content))
    content = _GLOBAL.sub("", content).strip(" ,:—")
    if _VAGUE.fullmatch(content):
        previous = history[-1] if history and not turn.switched else {}
        proposal = previous.get("content", "") if previous.get("role") == "assistant" else ""
        if (not isinstance(proposal, str) or not 4 <= len(proposal) <= 360 or
                re.search(r"[?\n]|\b(?:или|возможно|вариант[а-я]*)\b", proposal, re.I)):
            return reply("Какое именно решение сохранить?")
        content = proposal.strip()
    if not content or len(content) > (4000 if turn.project_id and not global_rule else 1200):
        return reply("Как коротко сформулировать правило?")
    if (automatic and (_UNSAFE.search(content) or _NO_CAPTURE.search(content))) or re.search(
            r"парол|password|passcode|секретный ключ|api[ _-]?key|токен|\bcvv\b|\botp\b|пин[ -]?код", content, re.I):
        return reply("Уточните формулировку без чувствительных данных.")
    if automatic and re.search(r"\b(?:может|кажется|возможно|наверное|если)\b|\?", content, re.I):
        return reply("Сохранить это решение? Подтвердите словами «запомни» и формулировкой.")
    if turn.project_id and not global_rule:
        note = store.save_decision(principal, turn.project_id, content, source=turn.session_id, automatic=bool(automatic))
        if note is None:
            return turn
        return reply(f"Запомнила для проекта «{note['project']}». {note['content']}")
    if not global_rule and re.match(r"для\s+(?!меня\b)", content, re.I):
        return reply("Для какого проекта сохранить правило?")
    memory.create_memory(principal, title=content[:80], content=content, kind="instruction" if global_rule else "fact")
    return reply(("Запомнила для всех проектов. " if global_rule else "Запомнила в общей памяти. ") + content)


class ProjectDecisions:
    def save_decision(self, principal, project_id, content, *, source="", automatic=False, move_memory_id=None):
        if not project_id:
            raise ValueError("project required")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_principal(db, principal)
            project = self._resolve_project(db, principal.user_id, project_id)
            if source:
                self._channel(db, principal, source)
            if automatic:
                pref = db.execute("SELECT automatic_enabled FROM troika_memory_preferences WHERE user_id=?",
                                  (principal.user_id,)).fetchone()
                if not pref or not pref[0]:
                    return None
            if move_memory_id:
                entry = db.execute("SELECT content FROM troika_memories WHERE id=? AND user_id=?",
                                   (move_memory_id, principal.user_id)).fetchone()
                if not entry:
                    raise LookupError("memory not found")
                content = entry[0]
            if not isinstance(content, str) or not 2 <= len(content.strip()) <= 4000:
                raise ValueError("invalid decision content")
            content = content.strip()
            existing = db.execute("SELECT id FROM troika_project_notes WHERE project_id=? AND user_id=? "
                                  "AND kind='decision' AND content=? ORDER BY created_at DESC LIMIT 1",
                                  (project_id, principal.user_id, content)).fetchone()
            note_id = existing[0] if existing else self._id("nte")
            if not existing:
                now = time.time()
                db.execute("INSERT INTO troika_project_notes "
                           "(id,user_id,project_id,kind,content,idempotency_key,created_at) VALUES (?,?,?,'decision',?,?,?)",
                           (note_id, principal.user_id, project_id, content, note_id, now))
                db.execute("INSERT INTO troika_decision_versions(note_id,content,source,created_at) VALUES (?,?,?,?)",
                           (note_id, content, source, now))
                db.execute("UPDATE troika_projects SET updated_at=? WHERE user_id=? AND id=?", (now, principal.user_id, project_id))
            if move_memory_id:
                db.execute("UPDATE troika_memory_automatic SET memory_id=NULL,suppressed=1 WHERE user_id=? AND memory_id=?",
                           (principal.user_id, move_memory_id))
                db.execute("DELETE FROM troika_memories WHERE user_id=? AND id=?", (principal.user_id, move_memory_id))
            return {"id": note_id, "project_id": project_id, "project": project["name"], "content": content}

    def change_decision(self, principal, project_id, note_id, *, source="", content=None, delete=False):
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            self._require_principal(db, principal)
            if not project_id:
                raise ValueError("project required")
            self._resolve_project(db, principal.user_id, project_id)
            if source:
                self._channel(db, principal, source)
            row = db.execute("SELECT * FROM troika_project_notes WHERE user_id=? AND project_id=? AND id=? "
                             "AND kind='decision'", (principal.user_id, project_id, note_id)).fetchone()
            if not row:
                raise LookupError("decision not found")
            if delete:
                db.execute("DELETE FROM troika_project_notes WHERE id=? AND user_id=?", (note_id, principal.user_id))
            else:
                if not isinstance(content, str) or not 2 <= len(content.strip()) <= 4000:
                    raise ValueError("invalid decision content")
                content = content.strip()
                if row["content"] != content:
                    if not db.execute("SELECT 1 FROM troika_decision_versions WHERE note_id=?", (note_id,)).fetchone():
                        db.execute("INSERT INTO troika_decision_versions(note_id,content,source,created_at) VALUES (?,?,'',?)",
                                   (note_id, row["content"], row["created_at"]))
                    db.execute("INSERT INTO troika_decision_versions(note_id,content,source,created_at) VALUES (?,?,?,?)",
                               (note_id, content, source, time.time()))
                    db.execute("UPDATE troika_project_notes SET content=? WHERE user_id=? AND id=?", (content, principal.user_id, note_id))
            db.execute("UPDATE troika_projects SET updated_at=? WHERE user_id=? AND id=?",
                       (time.time(), principal.user_id, project_id))
            return {"id": note_id, "project_id": project_id, "deleted": delete}
