# -*- coding: utf-8 -*-
"""昵称相似度软提示（老大 12-12 A2）：低于阈值标黄「疑似录错人」，只提示不阻断。

背景：同号改名放行分不清「请求方写错名」和「达人真改名」（§241 副产品）。
纯函数测试，不碰浏览器 / DB / HTTP。
"""
import buyin_worker as bw


def test_identical_names_no_flag():
    assert bw._name_suspect_decision('白雪莹雪辰夫妇', '白雪莹雪辰夫妇') is None


def test_wrong_name_flagged():
    """12-12 A 测试现场复刻：测错人甲 vs 白雪莹雪辰夫妇 → 标黄。"""
    d = bw._name_suspect_decision('测错人甲', '白雪莹雪辰夫妇')
    assert d is not None and d['ratio'] < bw.NAME_SUSPECT_THRESHOLD
    assert d['requested'] == '测错人甲' and d['actual'] == '白雪莹雪辰夫妇'


def test_minor_typo_not_flagged():
    """小 typo（相似度高）不误伤：软提示宁可漏不可错标。"""
    assert bw._name_suspect_decision('白雪莹雪晨夫妇', '白雪莹雪辰夫妇') is None


def test_rename_real_case_not_flagged_when_similar():
    """真改名但相似度高（加后缀）不误标。"""
    assert bw._name_suspect_decision('吉他妈妈', '吉他妈妈20号早上9:00童装大上新') is None


def test_empty_inputs_no_flag():
    assert bw._name_suspect_decision('', '白雪莹雪辰夫妇') is None
    assert bw._name_suspect_decision('测错人甲', '') is None


def test_similarity_bounds():
    assert 0.0 <= bw._name_similarity('abc', 'xyz') < 0.3
    assert bw._name_similarity('SameName', ' samename ') == 1.0  # 大小写+首尾空白归一
    assert bw._name_similarity('a b c', 'abc') == 1.0   # 空白归一
    assert bw._name_similarity('', 'x') == 0.0
