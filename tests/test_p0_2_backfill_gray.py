# -*- coding: utf-8 -*-
"""灰层补采脚本的空值口径与风控停批守卫。"""
from scripts import p0_2_backfill_gray as bg


def test_numeric_zero_strings_are_empty_sentinels():
    for value in (None, '', 0, 0.0, '0', '0.0', ' 0.00 ', '{}', '[]', {}, []):
        assert bg.is_empty_value(value) is True


def test_real_values_are_not_empty():
    for value in ('服饰', '120000', 120000, 0.5, '0.5'):
        assert bg.is_empty_value(value) is False


def test_platform_risk_and_exception_stop_batch():
    for text in ('验证码', '拖动滑块', '频控', '当前环境存在风险',
                 '浏览器连接异常', 'SquareRiskBlocked'):
        assert bg.RISK_RE.search(text)


def test_not_found_is_not_misclassified_as_platform_risk():
    assert not bg.RISK_RE.search('搜索结果中未找到达人')
