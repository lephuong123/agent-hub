"""A2 + A3 plan-reply-ux qua dispatcher thật: task gốc ghi mức kết quả tất định (`result_json.outcome_level`) + câu kết quả không viết
cứng "đã xong cả"; `result_summary` của task con bị rút gọn theo `manager.report.summary_max_chars` (bản đầy đủ trỏ về run).
Không gọi claude: `ScriptedRuntime`."""

from cfharness import task_report
from m3_fake import kind_of
from test_team_task import PLAN, make_hub, mk_team, settle  # noqa: F401 — fixture make_hub

RESEARCH = "Mới tìm được một phần nguồn.\n\n**Đã làm**\n- 2 nguồn\n\n**Còn mở**\n- Chưa kiểm nguồn thứ 3\n\n**Cần bạn**\n- Không cần gì"


async def test_root_outcome_level_and_capped_subtask_summary(make_hub):
    long_report = "Đã viết báo cáo.\n\n**Đã làm**\n" + "".join(f"- mục {i} " + "w" * 90 + "\n" for i in range(80)) + \
        "\n**Còn mở**\n- Không có\n\n**Cần bạn**\n- Không cần gì"

    def script(spec):
        if kind_of(spec) == "lead":
            return {"structured": PLAN, "text": "plan"}
        if "## Task: Research topic" in spec.prompt:
            return {"text": RESEARCH}
        return {"text": long_report}

    hub, _ = make_hub(script, **{"manager.report.summary_max_chars": 1500})
    mk_team(hub)
    root = hub.tasks.create({"team": "docs", "title": "Research then write", "body": "about water"})
    await settle(lambda: hub.tasks.row(root["id"])["status"] == "done")
    r = hub.tasks.row(root["id"])
    assert r["result_json"]["outcome_level"] == task_report.PARTIAL
    assert task_report.parse(r["result_summary"])["outcome"] == "Xong 2/2 phần, 1 phần còn việc dở: Research topic."
    card, _ = task_report.owner_report(r)
    assert card.startswith("⚠️ Xong 2/2 phần, 1 phần còn việc dở: Research topic — Research then write")
    w = next(s for s in hub.tasks.subtasks(root["id"]) if s["title"] == "Write report")
    assert len(w["result_summary"]) < 1500 + 200 and "Đã rút gọn từ" in w["result_summary"]
    assert w["result_summary"].rstrip().endswith(")_") and "run r_" in w["result_summary"]
    assert task_report.parse(w["result_summary"])["outcome"] == "Đã viết báo cáo."
    assert len(long_report) > 1500
