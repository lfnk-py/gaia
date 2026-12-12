import pandas as pd
import pytest

from vektor_alloc import synth

STATS = pd.DataFrame([
    {"drg_code": "B70F", "cases": 900.0, "mean_los": 6.0, "sd_los": 3.0},
    {"drg_code": "B70I", "cases": 100.0, "mean_los": 2.0, "sd_los": 1.0},
])
STROKE_SITE = [synth.SiteProfile("990000101", "Test", {"LG054": 6000})]


def test_national_figures_set_the_drg_mix_and_the_length_of_stay():
    _, _, truth = synth.group_cases(synth.FIXTURE_CATALOG, STROKE_SITE, seed=1, inject_invalid=False,
                                    drg_stats=STATS)
    inpatient = truth[truth["billing_area"] == "DRG"]
    assert (inpatient["drg_code"] == "B70F").mean() == pytest.approx(0.9, abs=0.02)
    assert inpatient.loc[inpatient["drg_code"] == "B70F", "los"].mean() == pytest.approx(6.0, abs=0.25)
    profile = synth.stay_profile(truth, synth.FIXTURE_CATALOG, STATS)
    assert profile["national_mean_los_same_mix"] == pytest.approx(0.9 * 6.0 + 0.1 * 2.0, abs=0.1)
    assert profile["cases_with_national_figures"] == pytest.approx(1.0)


def test_stay_profile_classifies_short_and_long_stays():
    # Fixture F62C: first day with deduction 2, first day with supplement 16.
    truth = pd.DataFrame({"billing_area": ["DRG"] * 4, "drg_code": ["F62C"] * 4, "los": [1, 2, 3, 16]})
    profile = synth.stay_profile(truth, synth.FIXTURE_CATALOG)
    assert (profile["Kurzlieger"], profile["Normallieger"], profile["Langlieger"]) == pytest.approx((0.5, 0.25, 0.25))
