import pytest
from huaji_port.huaji.public_roles import public_roles

ORGANIZATION = {
    "path": "about/organization.md",
    "content": """# 组织与沿革
## 历届领导

<div class="nb-people-table">

| 届 | 会长 | 副会长 | 维修 | 账号 |
| --- | --- | --- | --- | --- |
| 13–14 届 | 甲乙丁 | 待补 | 甲乙戊、甲乙己 | 甲乙庚 |
| 15 届后 | 甲乙辛 | 甲乙丁 | abc | 甲乙庚 |
| 16 届 | 甲乙丙 | 甲乙戊、甲乙己 | 甲乙丁 | 甲乙庚 |

</div>

### 更早的会长
| 届 | 会长 |
| --- | --- |
| 12 届 | 甲乙壬 |
拟任名单，尚未核实。
""",
}
LECTURE = {
    "path": "concepts/dev108.md",
    "content": """# DEV108

## 办过的一场

2021 年 7 月 8 日那场在 A123。主讲是甲乙丁、甲乙丙、甲乙戊三位成员，其余成员负责签到。

## 筹备
2022 年 3 月 4 日那场还在计划。主讲是甲乙庚。
""",
}


def test_reports_only_the_requested_name_in_the_dated_sources():
    assert public_roles([LECTURE, ORGANIZATION], "甲乙丙") == [
        ("据《组织与沿革》，甲乙丙是计协 16 届会长。", ORGANIZATION["path"]),
        (
            "2021 年 7 月 8 日的 DEV108 讲座中，甲乙丙是主讲人之一。",
            LECTURE["path"],
        ),
    ]


def test_preserves_term_ranges_and_department_labels_without_inventing_titles():
    facts = [text for text, _ in public_roles([ORGANIZATION], "甲乙丁")]
    assert len(facts) == 3
    assert any("13–14 届会长" in text for text in facts)
    assert any("15 届后" in text and "副会长" in text for text in facts)
    assert any("16 届" in text and "“维修”栏" in text for text in facts)
    assert not any("现任" in text or "部长" in text for text in facts)


@pytest.mark.parametrize("name", ["甲乙", "乙丙", "甲乙庚", "甲乙壬", "abc", "待补"])
def test_rejects_fragments_handles_placeholders_and_unconfirmed_roles(name):
    assert public_roles([LECTURE, ORGANIZATION], name) == []


def test_ignores_unrelated_mentions_and_plans():
    files = [
        {**ORGANIZATION, "path": "minutes/meeting.md"},
        {**LECTURE, "path": "archive/lecture.md"},
        {**LECTURE, "content": LECTURE["content"].replace("主讲是", "拟定主讲是")},
        {**LECTURE, "content": LECTURE["content"].replace("那场在", "那场计划在")},
        {
            **ORGANIZATION,
            "content": ORGANIZATION["content"].replace(
                "历届领导", "历届领导\n拟任名单"
            ),
        },
        {"path": "about/organization.md", "content": "甲乙丙参加了会议。"},
    ]
    assert public_roles(files, "甲乙丙") == []


def test_skips_commented_out_tables_and_lecture_examples():
    files = [
        {**ORGANIZATION, "content": f"<!--\n{ORGANIZATION['content']}\n-->"},
        {**LECTURE, "content": f"```md\n{LECTURE['content']}\n```"},
    ]
    assert public_roles(files, "甲乙丙") == []


def test_matches_the_last_speaker_but_not_the_count_or_a_partial_name():
    assert "主讲人之一" in public_roles([LECTURE], "甲乙戊")[0][0]
    assert public_roles([LECTURE], "乙戊") == []
    assert public_roles([LECTURE], "三位成员") == []
