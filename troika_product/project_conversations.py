"""Authenticated conversation bindings for the existing assistant project store."""

from dataclasses import dataclass
import json
import re
import time


SCHEMA = """
CREATE TABLE IF NOT EXISTS troika_project_aliases (
    project_id TEXT NOT NULL REFERENCES troika_projects(id) ON DELETE CASCADE,
    alias TEXT NOT NULL, PRIMARY KEY(project_id, alias)
);
CREATE TABLE IF NOT EXISTS troika_project_conversations (
    session_id TEXT PRIMARY KEY REFERENCES troika_sessions(session_id) ON DELETE CASCADE,
    project_id TEXT REFERENCES troika_projects(id) ON DELETE SET NULL,
    pending TEXT
);
"""

_REQUEST = re.compile(r"продолж|переключ|запомни|решили|правило|задач|проект|осталось|блокер|следующий шаг|что дальше|договорились|решено|результат|исправ|удали|создай|сделай|подготов|добав|сохрани|сверстай|подбери|составь|напиши|доработай|проверь|перенеси", re.I)
_GLOBAL = re.compile(r"\b(?:во всех проектах|для всех проектов|общее правило)\b", re.I)


def _words(text):
    # Match case endings of Russian project nouns while preserving word boundaries.
    words = re.findall(r"[^\W_]+", text.casefold().replace("ё", "е"))
    return tuple(re.sub(r"(?:ами|ями|ом|ем|ах|ях|[аеёиоуыэюя])$", "", w) if len(w) > 3 else w for w in words)


def _mentions(message, projects):
    words = _words(message)
    full, partial = set(), set()
    for project_id, names in projects.items():
        for name in names:
            term = _words(name)
            if term and any(words[i:i + len(term)] == term for i in range(len(words))):
                full.add(project_id)
            elif term and term[0] in words and len(term[0]) >= 3:
                partial.add(project_id)
    return full or partial


@dataclass(frozen=True)
class ProjectTurn:
    session_id: str
    project_id: str = ""
    message: str = ""
    reply: str = ""
    switched: bool = False

    def tool_scope(self):
        return {
            "TROIKA_PROJECT_CHANNEL": self.session_id,
            "TROIKA_PROJECT_ID": self.project_id,
            "TROIKA_PROJECT_EXPLICIT_SAVE": "1" if re.search(
                r"\b(?:запомни|запиши|сохрани|зафиксируй|добавь|подтверждаю|remember|save)\b", self.message, re.I
            ) else "0",
            "TROIKA_PROJECT_EXPLICIT_CHANGE": "1" if re.search(
                r"\b(?:исправь|измени|замени|удали|забудь|обнови|update|delete)\b", self.message, re.I
            ) else "0",
            "TROIKA_PROJECT_MOVE": "1" if re.search(r"перенес|перенос|перемести|move", self.message, re.I) else "0",
        }


class ConversationProjects:
    def _channel(self, db, principal, session_id):
        self._require_principal(db, principal)
        if not db.execute("SELECT 1 FROM troika_sessions WHERE session_id=? AND user_id=?",
                          (session_id, principal.user_id)).fetchone():
            raise PermissionError("conversation unavailable")
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='troika_conversation_segments'").fetchone():
            row = db.execute("SELECT channel_id FROM troika_conversation_segments WHERE session_id=? AND user_id=?",
                             (session_id, principal.user_id)).fetchone()
            if row:
                return row[0]
        return session_id

    def selected_project(self, principal, session_id):
        """Pin the initial workspace selection for an older client's first visit."""
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            channel = self._channel(db, principal, session_id)
            row = db.execute("SELECT p.id FROM troika_project_conversations c JOIN troika_projects p ON p.id=c.project_id "
                             "WHERE c.session_id=? AND p.user_id=? AND p.status!='archived'",
                             (channel, principal.user_id)).fetchone()
            if row:
                return row[0]
            row = db.execute("SELECT id FROM troika_projects WHERE user_id=? AND is_active=1 AND status!='archived'",
                             (principal.user_id,)).fetchone()
            if row:
                db.execute("INSERT INTO troika_project_conversations VALUES (?,?,NULL) ON CONFLICT(session_id) "
                           "DO UPDATE SET project_id=excluded.project_id", (channel, row[0]))
            return row[0] if row else None

    def bind_project(self, principal, session_id, project_id):
        if not project_id:
            raise ValueError("project required")
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            channel = self._channel(db, principal, session_id)
            project = self._resolve_project(db, principal.user_id, project_id)
            db.execute("INSERT INTO troika_project_conversations VALUES (?,?,NULL) ON CONFLICT(session_id) "
                       "DO UPDATE SET project_id=excluded.project_id,pending=NULL", (channel, project["id"]))
            return self._project(project)

    def add_alias(self, principal, project_id, alias):
        if not isinstance(alias, str) or not 2 <= len(alias.strip()) <= 120:
            raise ValueError("invalid project alias")
        with self._connect() as db:
            self._require_principal(db, principal)
            project = self._resolve_project(db, principal.user_id, project_id)
            db.execute("INSERT OR IGNORE INTO troika_project_aliases VALUES (?,?)", (project["id"], alias.strip()))
        return {"alias": alias.strip(), "project_id": project["id"]}

    def project_turn(self, principal, session_id, message, *, work=False):
        from troika_product.conversation_sessions import conversation_only
        message = message.strip() if isinstance(message, str) else ""
        message = re.sub(r"^тройка[, ]+", "", message, count=1, flags=re.I)
        with self._connect() as db:
            db.execute("BEGIN IMMEDIATE")
            channel = self._channel(db, principal, session_id)
            state = db.execute("SELECT project_id,pending FROM troika_project_conversations WHERE session_id=?",
                               (channel,)).fetchone()
            projects = {}
            for row in db.execute("SELECT p.id,p.name,a.alias FROM troika_projects p LEFT JOIN troika_project_aliases a "
                                  "ON a.project_id=p.id WHERE p.user_id=? AND p.status!='archived' ORDER BY p.name",
                                  (principal.user_id,)):
                names = projects.setdefault(row["id"], [row["name"]])
                if row["alias"]:
                    names.append(row["alias"])
            bound = state["project_id"] if state and state["project_id"] in projects else ""
            original_binding = bound
            pending = json.loads(state["pending"]) if state and state["pending"] else None
            if pending and pending.get("expires_at", 0) <= time.time():
                db.execute("UPDATE troika_project_conversations SET pending=NULL WHERE session_id=?", (channel,))
                pending = None
            matches = _mentions(message, projects)
            need_choice = False
            if pending:
                if message.strip().lower() in {"отмена", "отмени", "не надо"}:
                    db.execute("UPDATE troika_project_conversations SET pending=NULL WHERE session_id=?", (channel,))
                    return ProjectTurn(channel, reply="Отменила выбор проекта.")
                choices = set(pending["ids"]) & projects.keys()
                matches &= choices
                if len(matches) == 1:
                    message = pending["message"]
                else:
                    matches, need_choice = choices, True
            elif _GLOBAL.search(message):
                return ProjectTurn(channel, message=message)
            elif not matches:
                explicit_target = re.match(
                    r"^(?:переключись на|перейди в|(?:тройка[, ]+)?запомни[, ]+для (?!меня\b)|"
                    r"продолж(?:им|ай|ить) (?!работу\s*$|дальше\s*$))", message.strip(), re.I)
                needs_project = re.fullmatch(r"(?:продолжай|продолжим|что дальше|что осталось)[?.!]*", message.strip(), re.I)
                if not bound and needs_project and len(projects) == 1:
                    matches = set(projects)
                elif explicit_target or (not bound and needs_project and projects):
                    matches, need_choice = set(projects), True
            if len(matches) > 1 or need_choice:
                if not matches:
                    db.execute("UPDATE troika_project_conversations SET pending=NULL WHERE session_id=?", (channel,))
                    return ProjectTurn(channel, reply="Создайте проект в «Делах» и назовите его.")
                labels = [projects[i][0] for i in projects if i in matches]
                db.execute("INSERT INTO troika_project_conversations VALUES (?,?,?) ON CONFLICT(session_id) "
                           "DO UPDATE SET pending=excluded.pending",
                           (channel, bound or None, json.dumps(pending or {"ids": sorted(matches), "message": message,
                                                                    "expires_at": time.time() + 600})))
                return ProjectTurn(channel, reply="Какой проект вы имеете в виду? " + ", ".join(labels) + ".")
            if not matches:
                if conversation_only(message):
                    bound = ""
                elif bound and not work and not _REQUEST.search(message):
                    terms = {w for w in _words(message) if len(w) > 2} - {
                        "как", "что", "для", "наш", "како", "какой", "когд", "моег", "этот", "мне"}
                    rows = db.execute("SELECT summary FROM troika_projects WHERE user_id=? AND id=? "
                                      "UNION ALL SELECT content FROM troika_project_notes WHERE user_id=? AND project_id=? "
                                      "UNION ALL SELECT title FROM troika_project_tasks WHERE user_id=? AND project_id=?",
                                      (principal.user_id, bound) * 3)
                    if not any(terms.intersection(_words(row[0])) for row in rows):
                        bound = ""
                return ProjectTurn(channel, bound, message)
            selected = matches.pop()
            db.execute("INSERT INTO troika_project_conversations VALUES (?,?,NULL) ON CONFLICT(session_id) "
                       "DO UPDATE SET project_id=excluded.project_id,pending=NULL", (channel, selected))
            return ProjectTurn(channel, selected, message, switched=selected != original_binding)
