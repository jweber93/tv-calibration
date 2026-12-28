"""Tests for calibrator/utils.py helpers."""

import pytest

from calibrator.session import cms_patches, cv
from calibrator.utils import (
    decode_range_for,
    get_all_measurements,
    stimulus_pct_from_code_value,
)


class TestGetAllMeasurements:
    def test_empty_session(self):
        result = get_all_measurements({})
        assert result == []

    def test_all_buckets_empty(self):
        session = {
            "pre_measurements": [],
            "wb_measurements": [],
            "gamma_measurements": [],
            "cms_measurements": [],
            "post_measurements": [],
        }
        result = get_all_measurements(session)
        assert result == []

    def test_single_bucket_with_data(self):
        session = {
            "pre_measurements": [{"label": "R100"}],
            "wb_measurements": [],
            "gamma_measurements": [],
            "cms_measurements": [],
            "post_measurements": [],
        }
        result = get_all_measurements(session)
        assert len(result) == 1
        assert result[0]["label"] == "R100"

    def test_all_buckets_with_data(self):
        session = {
            "pre_measurements": [{"label": "p1"}, {"label": "p2"}],
            "wb_measurements": [{"label": "w1"}],
            "gamma_measurements": [{"label": "g1"}, {"label": "g2"}, {"label": "g3"}],
            "cms_measurements": [{"label": "c1"}],
            "post_measurements": [{"label": "s1"}],
        }
        result = get_all_measurements(session)
        assert len(result) == 8
        labels = [m["label"] for m in result]
        assert labels == ["p1", "p2", "w1", "g1", "g2", "g3", "c1", "s1"]

    def test_missing_keys_returns_empty(self):
        session = {"pre_measurements": [{"label": "x"}]}
        result = get_all_measurements(session)
        assert len(result) == 1
        assert result[0]["label"] == "x"

    def test_none_values_in_buckets(self):
        session = {
            "pre_measurements": None,
            "wb_measurements": [],
            "gamma_measurements": [],
            "cms_measurements": [],
            "post_measurements": [],
        }
        result = get_all_measurements(session)
        assert result == []


@pytest.mark.parametrize(
    "code,expected",
    [(0, 0.0), (64, 0.0), (65, 0.1), (502, 50.0), (939, 99.9), (940, 100.0), (1023, 100.0)],
)
def test_stimulus_pct_limited10(code, expected):
    assert stimulus_pct_from_code_value(code, "limited10") == expected


@pytest.mark.parametrize("pct", range(0, 101, 5))
def test_10bit_limited_code_round_trip(pct):
    code = cv(pct, "limited", "10bit")
    assert 64 <= code <= 940
    assert stimulus_pct_from_code_value(code, "limited10") == pytest.approx(pct, abs=0.1)


def test_10bit_limited_cms_patches_use_10bit_codes():
    assert cms_patches("limited", "10bit")["Red"] == (940, 64, 64)
    assert cms_patches("limited", "8bit")["Red"] == (235, 16, 16)


@pytest.mark.parametrize(
    "signal_range,code_scale,expected",
    [
        ("full", "8bit", "full"),
        ("full", "10bit", "full10"),
        ("limited", "8bit", "limited"),
        ("limited", "10bit", "limited10"),
        ("auto", "10bit", "auto"),
    ],
)
def test_decode_range_for(signal_range, code_scale, expected):
    assert decode_range_for(signal_range, code_scale) == expected
