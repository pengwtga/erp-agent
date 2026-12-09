from agent.skills import load_skills, select_skill, system_with_skill


def test_replenish_skill_loads():
    skills = load_skills()
    assert "replenish" in skills
    assert "补货流程" in skills["replenish"]["body"]


def test_skill_selection():
    assert select_skill("P1 库存不足，帮我补货") == "replenish"
    assert select_skill("今天天气怎么样") is None


def test_system_includes_skill():
    text = system_with_skill("BASE", "帮我补货")
    assert "BASE" in text and "Active skill: replenish" in text
