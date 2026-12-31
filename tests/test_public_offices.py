import pytest
from huaji_port.huaji.public_roles import is_office_question, office_answer

ORGANIZATION = {
    "path": "about/organization.md",
    "content": """# 组织与沿革
## 历届领导

<div class="nb-people-table">

| 届 | 会长 | 副会长 | 维修 | 账号 |
| --- | --- | --- | --- | --- |
| 18–19 届 | 甲乙甲 | 待补 | 甲乙乙 | 甲乙零 |
| 19 届后 | 甲乙乙 | 待补 | 甲乙丙 | 甲乙零 |
| 24 届 | 甲乙丙 | 甲乙丁、甲乙戊 | 甲乙己 | 甲乙零 |
| 25 届 | 甲乙丁 | 待补 | 甲乙己 | 甲乙零 |
| 26 届 | 甲乙庚 | some-handle | 待补 | 甲乙零 |

</div>

### 更早的会长
| 届 | 会长 |
| --- | --- |
| 12 届 | 甲乙辛 |
拟任名单，尚未核实。

## 本届组织
本届（26 届，2026）各岗位的详细职责分配见职能分配。
""",
}


@pytest.mark.parametrize(
    "question",
    [
        "第 25 届会长是谁？",
        "谁是计协第二十五届会长",
        "请问，NBTCA 的２５届的会长是哪位？",
    ],
)
def test_lookup_names_only_the_requested_office(question):
    assert is_office_question(question)
    answer = office_answer([ORGANIZATION], question)
    assert "25 届" in answer and "会长" in answer and "甲乙丁" in answer
    assert "甲乙零" not in answer and "甲乙庚" not in answer


def test_multiple_names_and_missing_information_in_the_same_column():
    assert "甲乙丁、甲乙戊" in office_answer([ORGANIZATION], "24届副会长是谁")
    assert "待补" in office_answer([ORGANIZATION], "25届副会长")
    current = office_answer([ORGANIZATION], "本届副会长是谁")
    assert "账号" in current and "some-handle" not in current


@pytest.mark.parametrize("question", ["现任会长是谁", "这届会长叫什么名字", "会长是谁"])
def test_labeled_current_term_takes_precedence_over_row_order(question):
    changed = {
        **ORGANIZATION,
        "content": ORGANIZATION["content"].replace("26 届，2026", "25 届，2025"),
    }
    answer = office_answer([changed], question)
    assert "25 届" in answer and "2025" in answer and "甲乙丁" in answer
    assert "甲乙庚" not in answer


def test_current_term_must_be_explicit_and_unambiguous():
    missing = ORGANIZATION["content"].split("## 本届组织")[0]
    assert "无法确认" in office_answer(
        [{**ORGANIZATION, "content": missing}], "现任会长是谁"
    )
    conflicting = ORGANIZATION["content"] + "本届（25 届，2025）"
    assert "无法确认" in office_answer(
        [{**ORGANIZATION, "content": conflicting}], "本届会长是谁"
    )


def test_current_term_alone_needs_no_names_and_ignores_proposed_labels():
    answer = office_answer([ORGANIZATION], "计协现在是第几届了？")
    assert "26 届" in answer and "2026" in answer and "甲乙庚" not in answer
    draft = {
        **ORGANIZATION,
        "content": ORGANIZATION["content"].replace("本届（", "拟改为本届（"),
    }
    assert "无法确认" in office_answer([draft], "现任会长是谁")


def test_cohort_year_and_tentative_announcements_are_not_terms():
    assert "甲乙丁" not in office_answer([ORGANIZATION], "25级会长是谁")
    assert "甲乙丁" not in office_answer([ORGANIZATION], "2025年会长是谁")
    assert "甲乙辛" not in office_answer([ORGANIZATION], "第十二届会长是谁")
    assert "甲乙庚" in office_answer([ORGANIZATION], "2026年会长是谁")


def test_combined_and_open_ended_terms_keep_the_original_labels():
    combined = office_answer([ORGANIZATION], "19届会长是谁")
    assert "18–19 届" in combined and "甲乙甲" in combined and "甲乙乙" not in combined
    assert "18–19 届" in office_answer([ORGANIZATION], "18-19届会长是谁")
    later = office_answer([ORGANIZATION], "19届后会长是谁")
    assert "19 届后" in later and "甲乙乙" in later
    assert "甲乙乙" not in office_answer([ORGANIZATION], "20届会长是谁")


def test_named_lookup_only_uses_records_for_the_requested_office():
    answer = office_answer([ORGANIZATION], "甲乙丁是计协第几届会长？")
    assert "25 届" in answer and "24 届" not in answer
    assert "24 届" in office_answer([ORGANIZATION], "甲乙丁当过哪一届副会长？")
    assert "甲乙丁" not in office_answer([ORGANIZATION], "乙丁是第几届会长")
    assert "甲乙零" not in office_answer([ORGANIZATION], "甲乙零是哪届的")


@pytest.mark.parametrize(
    "question",
    ["25届会长是甲乙丁吗？", "甲乙丁是不是第25届会长？", "第25届是谁担任会长？"],
)
def test_members_can_check_a_specific_claim(question):
    assert "25 届会长是甲乙丁" in office_answer([ORGANIZATION], question)
    unknown = office_answer([ORGANIZATION], "甲乙癸是第25届会长吗")
    assert "甲乙癸" not in unknown and "甲乙丁" not in unknown


def test_recognizes_casual_questions_about_this_and_last_term():
    assert "26 届" in office_answer([ORGANIZATION], "请问一下，现任会长是哪一届？")
    assert "甲乙丁" in office_answer([ORGANIZATION], "上任会长是谁")
    assert "甲乙己" in office_answer([ORGANIZATION], "上一届维修队的负责人是谁")
    assert "甲乙丁、甲乙戊" in office_answer([ORGANIZATION], "24届副会长都有谁")


def test_department_entries_do_not_prove_a_title_or_a_single_identity():
    role = office_answer([ORGANIZATION], "第24届维修部长是谁")
    assert "维修" in role and "甲乙己" in role and "部长" not in role
    namesake = office_answer([ORGANIZATION], "甲乙己是哪一届的？")
    assert "24 届" in namesake and "25 届" in namesake and "同名" in namesake


def test_ignores_wrong_pages_and_concealed_or_inconsistent_records():
    text = ORGANIZATION["content"]
    answer = office_answer(
        [
            {**ORGANIZATION, "path": "archived/2025/organization.md"},
            {**ORGANIZATION, "content": "<!--" + text + "-->"},
        ],
        "25届会长是谁",
    )
    assert "甲乙丁" not in answer
    contradictory = text.replace("26 届 | 甲乙庚", "25 届 | 甲乙庚")
    assert "无法确认" in office_answer(
        [{**ORGANIZATION, "content": contradictory}], "25届会长是谁"
    )


@pytest.mark.parametrize(
    "text",
    [
        "甲乙丙是谁",
        "计协会长有什么职责",
        "会长的学号是多少",
        "第25届会长的联系方式",
        "帮我给副会长写一封信",
        "谁是学生会主席",
        "怎么参加维修日",
    ],
)
def test_unrelated_questions_do_not_trigger_an_office_lookup(text):
    assert not is_office_question(text)
    assert office_answer([], text) is None
