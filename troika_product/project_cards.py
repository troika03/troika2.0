"""Read a project card from its existing tasks, decisions and delivery receipts."""

import time
from datetime import datetime, timezone


RESULT_SCHEMA = """
CREATE TABLE IF NOT EXISTS troika_project_results (
    delivery_id TEXT PRIMARY KEY,
    project_id TEXT NOT NULL REFERENCES troika_projects(id) ON DELETE CASCADE,
    device_id TEXT NOT NULL REFERENCES troika_devices(id) ON DELETE CASCADE,
    filename TEXT NOT NULL, review TEXT NOT NULL, execution TEXT NOT NULL,
    created_at REAL NOT NULL, expires_at REAL NOT NULL, received_at REAL
);
CREATE INDEX IF NOT EXISTS idx_troika_result_project ON troika_project_results(project_id,created_at);
CREATE TABLE IF NOT EXISTS troika_project_work (
    work_id TEXT PRIMARY KEY, project_id TEXT NOT NULL REFERENCES troika_projects(id) ON DELETE CASCADE
);
"""


class ProjectCards:
    def work_project(self, principal, work_id, *, project_id=None):
        with self._connect() as db:
            self._require_principal(db, principal)
            if project_id:
                self._resolve_project(db, principal.user_id, project_id)
                db.execute("INSERT INTO troika_project_work(work_id,project_id) VALUES (?,?) ON CONFLICT DO NOTHING",
                           (work_id, project_id))
            row = db.execute("SELECT p.id FROM troika_project_work w JOIN troika_projects p ON p.id=w.project_id "
                             "WHERE w.work_id=? AND p.user_id=?", (work_id, principal.user_id)).fetchone()
            return row[0] if row else ""

    def record_delivery(self, principal, artifact, *, review="", execution=""):
        project_id = artifact.get("project_id")
        if not project_id:
            return
        with self._connect() as db:
            self._require_principal(db, principal)
            self._resolve_project(db, principal.user_id, project_id)
            cursor = db.execute("INSERT OR IGNORE INTO troika_project_results(delivery_id,project_id,device_id,filename,"
                       "review,execution,created_at,expires_at) VALUES (?,?,?,?,?,?,?,?)",
                       (artifact["id"], project_id, principal.device_id, artifact["filename"], review, execution,
                        artifact["created_at"], artifact["expires_at"]))
            if cursor.rowcount:
                db.execute("UPDATE troika_projects SET updated_at=? WHERE id=? AND user_id=?",
                           (artifact["created_at"], project_id, principal.user_id))

    def receive_delivery(self, principal, delivery_id):
        with self._connect() as db:
            self._require_principal(db, principal)
            db.execute("UPDATE troika_project_results SET received_at=COALESCE(received_at,?) "
                       "WHERE delivery_id=? AND device_id=? AND project_id IN "
                       "(SELECT id FROM troika_projects WHERE user_id=?)",
                       (time.time(), delivery_id, principal.device_id, principal.user_id))

    def card(self, principal, project_id):
        if not project_id:
            raise ValueError("project required")
        with self._connect() as db:
            db.execute("BEGIN")
            self._require_principal(db, principal)
            p = self._resolve_project(db, principal.user_id, project_id)
            params = (principal.user_id, project_id)
            notes = [dict(row) for row in db.execute(
                "SELECT n.id,n.content,n.created_at,COALESCE(v.created_at,n.created_at) updated_at,v.source "
                "FROM troika_project_notes n LEFT JOIN troika_decision_versions v "
                "ON v.id=(SELECT MAX(id) FROM troika_decision_versions WHERE note_id=n.id) "
                "WHERE n.user_id=? AND n.project_id=? AND n.kind='decision' ORDER BY updated_at DESC LIMIT 100", params)]
            tasks = [self._task(row).to_dict() for row in db.execute(
                "SELECT * FROM troika_project_tasks WHERE user_id=? AND project_id=? AND status IN ('open','blocked','in_progress') "
                "ORDER BY CASE status WHEN 'in_progress' THEN 0 ELSE 1 END,due_at IS NULL,due_at,created_at LIMIT 200", params)]
            row = db.execute("SELECT r.*,d.name AS device,d.status AS device_status FROM troika_project_results r JOIN troika_devices d "
                             "ON r.device_id=d.id WHERE d.user_id=? AND r.project_id=? ORDER BY r.created_at DESC LIMIT 1",
                             params).fetchone()
            result = dict(row) if row else None
            last_task = db.execute("SELECT title,updated_at FROM troika_project_tasks WHERE user_id=? AND project_id=? "
                                   "AND status='completed' ORDER BY updated_at DESC LIMIT 1", params).fetchone()
        if result:
            result["availability"] = ("Устройство отключено" if result["device_status"] != "active" else
                                      "Сохранён на устройстве" if result["received_at"] else
                                      "Ожидает сохранения" if result["expires_at"] > time.time() else "Передача истекла")
        blockers = [t for t in tasks if t["status"] == "blocked"]
        next_step = next((t["title"] for t in tasks if t["status"] != "blocked"), "")
        if not next_step and blockers:
            next_step = "Разобрать блокер «" + blockers[0]["title"] + "»"
        return {**self._project(p).to_dict(), "decisions": notes, "open_tasks": tasks, "blockers": blockers,
                "last_result": result, "last_completed_task": dict(last_task) if last_task else None, "next_step": next_step}

    @staticmethod
    def describe_card(card, *, concise=False):
        lines = ["Цель: " + (card["summary"] or "не указана")]
        for n in card["decisions"][:5] if concise else card["decisions"]:
            source = " · из разговора " + datetime.fromtimestamp(n["updated_at"], timezone.utc).strftime("%d.%m.%Y") if n["source"] else ""
            lines.append("Решение: " + n["content"] + source)
        for t in card["open_tasks"][:5] if concise else card["open_tasks"]:
            lines.append(("Блокер: " if t["status"] == "blocked" else "Задача: ") + t["title"])
        r = card["last_result"]
        if r:
            lines.append(f"Результат: {r['filename']} · {r['device']} · {r['availability']}")
            if r["review"]:
                lines.append("Ревью модели: " + ("пройдено" if r["review"] == "passed" else "есть замечания"))
            if r["execution"]:
                lines.append("Проверки: " + {"passed": "выполнены успешно", "failed": "ошибка"}.get(r["execution"], "не запускались"))
        if not card["decisions"]:
            lines.append("Решений пока нет")
        if not card["open_tasks"]:
            lines.append("Открытых задач нет")
        if not card["blockers"]:
            lines.append("Блокеров нет")
        closed = card.get("last_completed_task")
        if closed:
            lines.append("Последняя завершённая задача: " + closed["title"])
        if not r and not closed:
            lines.append("Результатов пока нет")
        lines.append("Следующий шаг: " + (card["next_step"] or "ещё не задан"))
        return "\n".join(lines)
